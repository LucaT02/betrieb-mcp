"""Fachlogik des Betriebs-MCP-Servers.

Dieses Modul ist bewusst frei von MCP-Abhängigkeiten: Es kennt weder Tools noch
Protokoll. Damit ist die Fachlogik ohne laufenden Server testbar, und der Server
in ``server.py`` bleibt eine dünne Schicht, die nur Schemas und Freigaben regelt.

Datenhaltung ist SQLite — bewusst ohne ORM, damit das Repository ohne
Fremdabhängigkeiten läuft und in jeder Umgebung sofort startet.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# --------------------------------------------------------------------------- #
# Konstanten
# --------------------------------------------------------------------------- #

MWST_SATZ = Decimal("0.19")

#: Gültigkeitsdauer eines Freigabe-Tokens. Kurz genug, dass ein Token nicht
#: versehentlich aus einem alten Kontext heraus eingelöst wird.
TOKEN_TTL_SEKUNDEN = 300

ARBEITSBEGINN = 8  # Uhr
ARBEITSENDE = 17  # Uhr

#: Leistungskatalog des Betriebs. In einer echten Installation käme das aus dem
#: Warenwirtschaftssystem; für den Server ist nur die Struktur relevant.
PREISLISTE: Dict[str, Tuple[str, Decimal]] = {
    "anfahrt": ("pauschal", Decimal("45.00")),
    "monteurstunde": ("Stunde", Decimal("78.50")),
    "notdienst_zuschlag": ("pauschal", Decimal("120.00")),
    "grundreinigung_qm": ("m²", Decimal("2.40")),
    "unterhaltsreinigung_qm": ("m²", Decimal("1.10")),
    "fensterreinigung_element": ("Element", Decimal("6.90")),
    "material_pauschal": ("pauschal", Decimal("35.00")),
}


class FachlicherFehler(Exception):
    """Fehler, der dem aufrufenden Agenten erklärt werden soll.

    Abgegrenzt von technischen Fehlern: Diese Klasse trägt Meldungen, die eine
    konkrete nächste Handlung nahelegen, statt einen Stacktrace zu erzeugen.
    """


# --------------------------------------------------------------------------- #
# Datenzugriff
# --------------------------------------------------------------------------- #

SCHEMA = """
CREATE TABLE IF NOT EXISTS kunden (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    typ         TEXT NOT NULL,
    ort         TEXT NOT NULL,
    telefon     TEXT,
    email       TEXT
);

CREATE TABLE IF NOT EXISTS termine (
    id           TEXT PRIMARY KEY,
    kunde_id     TEXT NOT NULL REFERENCES kunden(id),
    datum        TEXT NOT NULL,
    von          TEXT NOT NULL,
    bis          TEXT NOT NULL,
    monteur      TEXT NOT NULL,
    beschreibung TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS angebote (
    id         TEXT PRIMARY KEY,
    kunde_id   TEXT NOT NULL REFERENCES kunden(id),
    erstellt   TEXT NOT NULL,
    positionen TEXT NOT NULL,
    netto      TEXT NOT NULL,
    brutto     TEXT NOT NULL,
    status     TEXT NOT NULL
);
"""


def verbinde(db_pfad: Path) -> sqlite3.Connection:
    """Öffnet die Datenbank und legt das Schema an, falls es fehlt."""
    conn = sqlite3.connect(str(db_pfad))
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


# --------------------------------------------------------------------------- #
# Freigabe-Schranke
# --------------------------------------------------------------------------- #


@dataclass
class Freigabe:
    """Ein vorbereiteter, aber noch nicht ausgeführter Schreibvorgang."""

    token: str
    aktion: str
    nutzlast: Dict[str, Any]
    vorschau: str
    erstellt_um: float = field(default_factory=time.time)

    def abgelaufen(self) -> bool:
        return (time.time() - self.erstellt_um) > TOKEN_TTL_SEKUNDEN


class Freigabespeicher:
    """Hält vorbereitete Schreibvorgänge bis zur Bestätigung.

    Der Sinn der Konstruktion: Ein Agent kann nichts schreiben, ohne vorher eine
    Vorschau erzeugt zu haben. Die Vorschau ist der Text, den ein Mensch liest,
    bevor er bestätigt — und das Token bindet die Bestätigung an genau diese
    eine, unveränderte Nutzlast.
    """

    def __init__(self) -> None:
        self._offen: Dict[str, Freigabe] = {}

    def vormerken(self, aktion: str, nutzlast: Dict[str, Any], vorschau: str) -> Freigabe:
        self._aufraeumen()
        freigabe = Freigabe(
            token=f"frg_{secrets.token_urlsafe(12)}",
            aktion=aktion,
            nutzlast=nutzlast,
            vorschau=vorschau,
        )
        self._offen[freigabe.token] = freigabe
        return freigabe

    def einloesen(self, token: str, erwartete_aktion: str) -> Freigabe:
        freigabe = self._offen.get(token)
        if freigabe is None:
            raise FachlicherFehler(
                "Unbekanntes oder bereits eingelöstes Freigabe-Token. "
                f"Rufe zuerst die passende prepare-Funktion für '{erwartete_aktion}' auf "
                "und lasse die Vorschau bestätigen."
            )
        if freigabe.abgelaufen():
            del self._offen[token]
            raise FachlicherFehler(
                f"Das Freigabe-Token ist abgelaufen (Gültigkeit {TOKEN_TTL_SEKUNDEN} s). "
                "Erzeuge eine neue Vorschau — der zugrunde liegende Terminplan kann sich "
                "inzwischen geändert haben."
            )
        if freigabe.aktion != erwartete_aktion:
            raise FachlicherFehler(
                f"Das Token gehört zur Aktion '{freigabe.aktion}', nicht zu "
                f"'{erwartete_aktion}'. Tokens sind nicht übertragbar."
            )
        del self._offen[token]
        return freigabe

    def _aufraeumen(self) -> None:
        for token in [t for t, f in self._offen.items() if f.abgelaufen()]:
            del self._offen[token]


# --------------------------------------------------------------------------- #
# Lesende Fachlogik
# --------------------------------------------------------------------------- #


def suche_kunden(
    conn: sqlite3.Connection, query: str, limit: int = 20, offset: int = 0
) -> Dict[str, Any]:
    """Sucht Kunden über Name, Ort oder Kundennummer."""
    muster = f"%{query.lower()}%"
    gesamt = conn.execute(
        "SELECT COUNT(*) FROM kunden "
        "WHERE lower(name) LIKE ? OR lower(ort) LIKE ? OR lower(id) LIKE ?",
        (muster, muster, muster),
    ).fetchone()[0]

    zeilen = conn.execute(
        "SELECT * FROM kunden "
        "WHERE lower(name) LIKE ? OR lower(ort) LIKE ? OR lower(id) LIKE ? "
        "ORDER BY name LIMIT ? OFFSET ?",
        (muster, muster, muster, limit, offset),
    ).fetchall()

    return {
        "gesamt": gesamt,
        "anzahl": len(zeilen),
        "offset": offset,
        "weitere_vorhanden": gesamt > offset + len(zeilen),
        "kunden": [dict(z) for z in zeilen],
    }


def hole_kunde(conn: sqlite3.Connection, kunde_id: str) -> Dict[str, Any]:
    """Liefert einen Kunden samt seiner nächsten Termine und offenen Angebote."""
    zeile = conn.execute("SELECT * FROM kunden WHERE id = ?", (kunde_id,)).fetchone()
    if zeile is None:
        raise FachlicherFehler(
            f"Kein Kunde mit der Nummer '{kunde_id}'. "
            "Nutze die Kundensuche, um die korrekte Nummer zu ermitteln."
        )

    termine = conn.execute(
        "SELECT * FROM termine WHERE kunde_id = ? ORDER BY datum, von", (kunde_id,)
    ).fetchall()
    angebote = conn.execute(
        "SELECT id, erstellt, netto, brutto, status FROM angebote "
        "WHERE kunde_id = ? ORDER BY erstellt DESC",
        (kunde_id,),
    ).fetchall()

    return {
        "kunde": dict(zeile),
        "termine": [dict(t) for t in termine],
        "angebote": [dict(a) for a in angebote],
    }


def liste_termine(
    conn: sqlite3.Connection,
    von_datum: str,
    bis_datum: str,
    monteur: Optional[str] = None,
) -> Dict[str, Any]:
    """Listet Termine in einem Zeitraum, wahlweise für einen Monteur."""
    _pruefe_datum(von_datum)
    _pruefe_datum(bis_datum)
    if bis_datum < von_datum:
        raise FachlicherFehler(
            "Das Enddatum liegt vor dem Startdatum. Prüfe die Reihenfolge der Parameter."
        )

    sql = (
        "SELECT t.*, k.name AS kunde_name FROM termine t "
        "JOIN kunden k ON k.id = t.kunde_id "
        "WHERE t.datum BETWEEN ? AND ?"
    )
    args: List[Any] = [von_datum, bis_datum]
    if monteur:
        sql += " AND lower(t.monteur) = ?"
        args.append(monteur.lower())
    sql += " ORDER BY t.datum, t.von"

    zeilen = conn.execute(sql, args).fetchall()
    return {"zeitraum": [von_datum, bis_datum], "anzahl": len(zeilen),
            "termine": [dict(z) for z in zeilen]}


def freie_slots(
    conn: sqlite3.Connection, datum: str, dauer_minuten: int, monteur: str
) -> Dict[str, Any]:
    """Ermittelt freie Zeitfenster eines Monteurs an einem Tag.

    Bewusst als eigenes Werkzeug statt als Nebenprodukt der Terminliste: Ein
    Agent, der einen Termin buchen soll, braucht die Lücken, nicht die Belegung.
    """
    _pruefe_datum(datum)
    if dauer_minuten <= 0 or dauer_minuten > 480:
        raise FachlicherFehler("Die Dauer muss zwischen 1 und 480 Minuten liegen.")

    belegt = conn.execute(
        "SELECT von, bis FROM termine WHERE datum = ? AND lower(monteur) = ? ORDER BY von",
        (datum, monteur.lower()),
    ).fetchall()

    tag = datetime.strptime(datum, "%Y-%m-%d")
    zeiger = tag.replace(hour=ARBEITSBEGINN, minute=0)
    feierabend = tag.replace(hour=ARBEITSENDE, minute=0)
    dauer = timedelta(minutes=dauer_minuten)

    slots: List[Dict[str, str]] = []
    for zeile in belegt:
        beginn = datetime.strptime(f"{datum} {zeile['von']}", "%Y-%m-%d %H:%M")
        if beginn - zeiger >= dauer:
            slots.append({"von": zeiger.strftime("%H:%M"), "bis": beginn.strftime("%H:%M")})
        ende = datetime.strptime(f"{datum} {zeile['bis']}", "%Y-%m-%d %H:%M")
        zeiger = max(zeiger, ende)

    if feierabend - zeiger >= dauer:
        slots.append({"von": zeiger.strftime("%H:%M"), "bis": feierabend.strftime("%H:%M")})

    return {"datum": datum, "monteur": monteur, "dauer_minuten": dauer_minuten,
            "freie_fenster": slots}


# --------------------------------------------------------------------------- #
# Kalkulation
# --------------------------------------------------------------------------- #


def kalkuliere(positionen: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Rechnet Angebotspositionen gegen den Leistungskatalog durch.

    Geldbeträge laufen durchgehend über ``Decimal``. Fließkomma wäre hier ein
    Fehler mit Ansage: 0.1 + 0.2 ist im Angebot kein akademisches Problem.
    """
    if not positionen:
        raise FachlicherFehler("Ein Angebot braucht mindestens eine Position.")

    zeilen: List[Dict[str, Any]] = []
    netto = Decimal("0.00")

    for pos in positionen:
        leistung = str(pos.get("leistung", "")).strip().lower()
        if leistung not in PREISLISTE:
            bekannt = ", ".join(sorted(PREISLISTE))
            raise FachlicherFehler(
                f"Unbekannte Leistung '{leistung}'. Verfügbar sind: {bekannt}."
            )
        try:
            menge = Decimal(str(pos.get("menge", 1)))
        except Exception:  # noqa: BLE001 - Eingabe kommt von außen
            raise FachlicherFehler(
                f"Die Menge für '{leistung}' ist keine Zahl: {pos.get('menge')!r}"
            )
        if menge <= 0:
            raise FachlicherFehler(f"Die Menge für '{leistung}' muss größer als 0 sein.")

        einheit, einzelpreis = PREISLISTE[leistung]
        summe = _runde(einzelpreis * menge)
        netto += summe
        zeilen.append({
            "leistung": leistung,
            "menge": str(menge),
            "einheit": einheit,
            "einzelpreis": str(einzelpreis),
            "summe": str(summe),
        })

    netto = _runde(netto)
    mwst = _runde(netto * MWST_SATZ)
    return {
        "positionen": zeilen,
        "netto": str(netto),
        "mwst": str(mwst),
        "mwst_satz": str(MWST_SATZ),
        "brutto": str(netto + mwst),
    }


# --------------------------------------------------------------------------- #
# Schreibende Fachlogik — immer zweistufig
# --------------------------------------------------------------------------- #


def bereite_angebot_vor(
    conn: sqlite3.Connection,
    speicher: Freigabespeicher,
    kunde_id: str,
    positionen: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Kalkuliert ein Angebot und merkt es zur Freigabe vor. Schreibt nichts."""
    kunde = hole_kunde(conn, kunde_id)["kunde"]
    kalkulation = kalkuliere(positionen)

    vorschau_zeilen = [
        f"Angebot für {kunde['name']} ({kunde['id']}), {kunde['ort']}",
        "",
    ]
    for z in kalkulation["positionen"]:
        menge_einheit = f"{z['menge']} {z['einheit']}"
        vorschau_zeilen.append(
            f"  {menge_einheit:<16} {z['leistung']:<26} {z['summe']:>10} EUR"
        )
    vorschau_zeilen += [
        "",
        f"  {'Netto':<40} {kalkulation['netto']:>10} EUR",
        f"  {'zzgl. 19 % MwSt.':<40} {kalkulation['mwst']:>10} EUR",
        f"  {'Brutto':<40} {kalkulation['brutto']:>10} EUR",
    ]
    vorschau = "\n".join(vorschau_zeilen)

    freigabe = speicher.vormerken(
        aktion="angebot_anlegen",
        nutzlast={"kunde_id": kunde_id, "kalkulation": kalkulation},
        vorschau=vorschau,
    )
    return {
        "vorschau": vorschau,
        "kalkulation": kalkulation,
        "freigabe_token": freigabe.token,
        "hinweis": (
            "Es wurde nichts gespeichert. Lege die Vorschau dem Menschen vor und "
            "rufe erst nach ausdrücklicher Bestätigung 'betrieb_commit_angebot' auf."
        ),
    }


def schreibe_angebot(
    conn: sqlite3.Connection, speicher: Freigabespeicher, token: str
) -> Dict[str, Any]:
    """Löst ein Freigabe-Token ein und legt das Angebot an."""
    freigabe = speicher.einloesen(token, "angebot_anlegen")
    nutzlast = freigabe.nutzlast
    kalkulation = nutzlast["kalkulation"]

    angebot_id = f"ANG-{date.today().year}-{secrets.randbelow(9000) + 1000}"
    conn.execute(
        "INSERT INTO angebote (id, kunde_id, erstellt, positionen, netto, brutto, status) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            angebot_id,
            nutzlast["kunde_id"],
            date.today().isoformat(),
            json.dumps(kalkulation["positionen"], ensure_ascii=False),
            kalkulation["netto"],
            kalkulation["brutto"],
            "entwurf",
        ),
    )
    conn.commit()
    return {"angebot_id": angebot_id, "status": "entwurf", "brutto": kalkulation["brutto"]}


def bereite_termin_vor(
    conn: sqlite3.Connection,
    speicher: Freigabespeicher,
    kunde_id: str,
    datum: str,
    von: str,
    dauer_minuten: int,
    monteur: str,
    beschreibung: str,
) -> Dict[str, Any]:
    """Prüft einen Terminwunsch auf Konflikte und merkt ihn zur Freigabe vor."""
    kunde = hole_kunde(conn, kunde_id)["kunde"]
    _pruefe_datum(datum)
    _pruefe_uhrzeit(von)

    beginn = datetime.strptime(f"{datum} {von}", "%Y-%m-%d %H:%M")
    ende = beginn + timedelta(minutes=dauer_minuten)
    if ende.hour > ARBEITSENDE or (ende.hour == ARBEITSENDE and ende.minute > 0):
        raise FachlicherFehler(
            f"Der Termin endet um {ende.strftime('%H:%M')} und damit nach Feierabend "
            f"({ARBEITSENDE}:00 Uhr). Wähle einen früheren Beginn oder eine kürzere Dauer."
        )

    konflikt = _finde_konflikt(conn, datum, monteur, beginn, ende)
    if konflikt:
        raise FachlicherFehler(
            f"{monteur} ist am {datum} von {konflikt['von']} bis {konflikt['bis']} "
            f"bereits gebunden ({konflikt['beschreibung']}). "
            "Nutze 'betrieb_freie_slots', um ein passendes Fenster zu finden."
        )

    vorschau = (
        f"Termin für {kunde['name']} ({kunde['id']}), {kunde['ort']}\n"
        f"  {datum}, {von}–{ende.strftime('%H:%M')} Uhr\n"
        f"  Monteur: {monteur}\n"
        f"  Leistung: {beschreibung}"
    )
    freigabe = speicher.vormerken(
        aktion="termin_buchen",
        nutzlast={
            "kunde_id": kunde_id,
            "datum": datum,
            "von": von,
            "bis": ende.strftime("%H:%M"),
            "monteur": monteur,
            "beschreibung": beschreibung,
        },
        vorschau=vorschau,
    )
    return {
        "vorschau": vorschau,
        "freigabe_token": freigabe.token,
        "hinweis": "Es wurde nichts gebucht. Bestätigung durch einen Menschen erforderlich.",
    }


def schreibe_termin(
    conn: sqlite3.Connection, speicher: Freigabespeicher, token: str
) -> Dict[str, Any]:
    """Löst ein Freigabe-Token ein und bucht den Termin.

    Der Konflikt wird hier erneut geprüft: Zwischen Vorschau und Bestätigung
    können Minuten liegen, in denen jemand anders denselben Slot belegt hat.
    """
    freigabe = speicher.einloesen(token, "termin_buchen")
    n = freigabe.nutzlast

    beginn = datetime.strptime(f"{n['datum']} {n['von']}", "%Y-%m-%d %H:%M")
    ende = datetime.strptime(f"{n['datum']} {n['bis']}", "%Y-%m-%d %H:%M")
    konflikt = _finde_konflikt(conn, n["datum"], n["monteur"], beginn, ende)
    if konflikt:
        raise FachlicherFehler(
            "Der Slot wurde zwischen Vorschau und Bestätigung belegt "
            f"({konflikt['von']}–{konflikt['bis']}). Bitte neu planen."
        )

    termin_id = f"TER-{secrets.randbelow(9000) + 1000}"
    conn.execute(
        "INSERT INTO termine (id, kunde_id, datum, von, bis, monteur, beschreibung) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (termin_id, n["kunde_id"], n["datum"], n["von"], n["bis"], n["monteur"],
         n["beschreibung"]),
    )
    conn.commit()
    return {"termin_id": termin_id, "datum": n["datum"], "von": n["von"], "bis": n["bis"]}


# --------------------------------------------------------------------------- #
# Helfer
# --------------------------------------------------------------------------- #


def _runde(betrag: Decimal) -> Decimal:
    return betrag.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _pruefe_datum(wert: str) -> None:
    try:
        datetime.strptime(wert, "%Y-%m-%d")
    except ValueError:
        raise FachlicherFehler(
            f"'{wert}' ist kein gültiges Datum. Erwartet wird das Format JJJJ-MM-TT, "
            "zum Beispiel 2026-09-01."
        )


def _pruefe_uhrzeit(wert: str) -> None:
    try:
        datetime.strptime(wert, "%H:%M")
    except ValueError:
        raise FachlicherFehler(
            f"'{wert}' ist keine gültige Uhrzeit. Erwartet wird HH:MM, zum Beispiel 09:30."
        )


def _finde_konflikt(
    conn: sqlite3.Connection,
    datum: str,
    monteur: str,
    beginn: datetime,
    ende: datetime,
) -> Optional[Dict[str, Any]]:
    """Sucht einen überlappenden Termin desselben Monteurs."""
    zeilen = conn.execute(
        "SELECT von, bis, beschreibung FROM termine WHERE datum = ? AND lower(monteur) = ?",
        (datum, monteur.lower()),
    ).fetchall()
    for z in zeilen:
        z_beginn = datetime.strptime(f"{datum} {z['von']}", "%Y-%m-%d %H:%M")
        z_ende = datetime.strptime(f"{datum} {z['bis']}", "%Y-%m-%d %H:%M")
        if beginn < z_ende and z_beginn < ende:
            return dict(z)
    return None
