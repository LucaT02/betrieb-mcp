#!/usr/bin/env python3
"""MCP-Server für einen Gebäudedienstleister-Betrieb.

Stellt einem Agenten Kundendaten, Terminplanung und Angebotskalkulation zur
Verfügung. Lesende Werkzeuge sind frei aufrufbar; jeder schreibende Vorgang ist
zweistufig und braucht ein Freigabe-Token aus einer vorherigen Vorschau.

Start:  python -m betrieb_mcp.server
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, ConfigDict, Field

from .core import (
    FachlicherFehler,
    Freigabespeicher,
    bereite_angebot_vor,
    bereite_termin_vor,
    freie_slots,
    hole_kunde,
    kalkuliere,
    liste_termine,
    schreibe_angebot,
    schreibe_termin,
    suche_kunden,
    verbinde,
)

mcp = FastMCP("betrieb_mcp")

DB_PFAD = Path(os.environ.get("BETRIEB_DB", Path(__file__).resolve().parents[2] / "betrieb.db"))

_conn = verbinde(DB_PFAD)
_freigaben = Freigabespeicher()


def _antwort(nutzlast: Dict[str, Any]) -> str:
    """Einheitliche JSON-Ausgabe für alle Werkzeuge."""
    return json.dumps(nutzlast, indent=2, ensure_ascii=False)


def _fehler(e: FachlicherFehler) -> str:
    """Fehler als verwertbare Antwort statt als Exception.

    Ein Agent kann mit ``{"fehler": "..."}`` weiterarbeiten; ein Stacktrace
    beendet den Lauf ohne Erkenntnisgewinn.
    """
    return _antwort({"fehler": str(e)})


# --------------------------------------------------------------------------- #
# Eingabemodelle
# --------------------------------------------------------------------------- #


class Basis(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")


class KundensucheEingabe(Basis):
    query: str = Field(..., description="Suchbegriff für Name, Ort oder Kundennummer "
                                        "(z. B. 'Keller', 'Neustadt', 'K-1001')",
                       min_length=1, max_length=100)
    limit: int = Field(default=20, description="Maximale Trefferzahl", ge=1, le=100)
    offset: int = Field(default=0, description="Zu überspringende Treffer für Blättern", ge=0)


class KundeEingabe(Basis):
    kunde_id: str = Field(..., description="Kundennummer, z. B. 'K-1001'",
                          min_length=1, max_length=20)


class TerminlisteEingabe(Basis):
    von_datum: str = Field(..., description="Beginn des Zeitraums, Format JJJJ-MM-TT")
    bis_datum: str = Field(..., description="Ende des Zeitraums, Format JJJJ-MM-TT")
    monteur: Optional[str] = Field(default=None, description="Optionaler Filter auf einen "
                                                            "Monteur, z. B. 'Kaya'")


class SlotEingabe(Basis):
    datum: str = Field(..., description="Tag, für den freie Fenster gesucht werden (JJJJ-MM-TT)")
    dauer_minuten: int = Field(..., description="Benötigte Dauer in Minuten", ge=15, le=480)
    monteur: str = Field(..., description="Monteur, z. B. 'Kaya' oder 'Berger'")


class KalkulationEingabe(Basis):
    positionen: List[Dict[str, Any]] = Field(
        ...,
        description="Liste von Positionen, je {'leistung': str, 'menge': Zahl}. "
                    "Gültige Leistungen liefert 'betrieb_preisliste'.",
        min_items=1, max_items=50,
    )


class AngebotVorbereitenEingabe(KalkulationEingabe):
    kunde_id: str = Field(..., description="Kundennummer, für die das Angebot gilt")


class TerminVorbereitenEingabe(Basis):
    kunde_id: str = Field(..., description="Kundennummer")
    datum: str = Field(..., description="Termindatum, Format JJJJ-MM-TT")
    von: str = Field(..., description="Beginn, Format HH:MM")
    dauer_minuten: int = Field(..., description="Dauer in Minuten", ge=15, le=480)
    monteur: str = Field(..., description="Ausführender Monteur")
    beschreibung: str = Field(..., description="Kurzbeschreibung der Leistung",
                              min_length=3, max_length=200)


class FreigabeEingabe(Basis):
    freigabe_token: str = Field(..., description="Token aus dem zugehörigen prepare-Aufruf",
                                min_length=8, max_length=64)


# --------------------------------------------------------------------------- #
# Lesende Werkzeuge
# --------------------------------------------------------------------------- #

NUR_LESEN = {"readOnlyHint": True, "destructiveHint": False,
             "idempotentHint": True, "openWorldHint": False}


@mcp.tool(name="betrieb_suche_kunden",
          annotations=dict(title="Kunden suchen", **NUR_LESEN))
async def betrieb_suche_kunden(params: KundensucheEingabe) -> str:
    """Sucht Kunden über Name, Ort oder Kundennummer.

    Args:
        params: query (str), limit (int, 1–100), offset (int)

    Returns:
        JSON mit {gesamt, anzahl, offset, weitere_vorhanden, kunden[]},
        wobei jeder Kunde {id, name, typ, ort, telefon, email} enthält.

    Beispiel: „Welche Kunden haben wir in Neustadt?" → query='Neustadt'.
    Nicht verwenden, wenn die Kundennummer bereits bekannt ist — dann
    'betrieb_hole_kunde' nutzen, das auch Termine und Angebote liefert.
    """
    try:
        return _antwort(suche_kunden(_conn, params.query, params.limit, params.offset))
    except FachlicherFehler as e:
        return _fehler(e)


@mcp.tool(name="betrieb_hole_kunde",
          annotations=dict(title="Kundenakte lesen", **NUR_LESEN))
async def betrieb_hole_kunde(params: KundeEingabe) -> str:
    """Liefert Stammdaten, Termine und Angebote eines Kunden.

    Args:
        params: kunde_id (str), z. B. 'K-1001'

    Returns:
        JSON mit {kunde{...}, termine[], angebote[]} oder {fehler} bei
        unbekannter Kundennummer.
    """
    try:
        return _antwort(hole_kunde(_conn, params.kunde_id))
    except FachlicherFehler as e:
        return _fehler(e)


@mcp.tool(name="betrieb_liste_termine",
          annotations=dict(title="Termine im Zeitraum", **NUR_LESEN))
async def betrieb_liste_termine(params: TerminlisteEingabe) -> str:
    """Listet alle Termine eines Zeitraums, optional gefiltert nach Monteur.

    Args:
        params: von_datum (JJJJ-MM-TT), bis_datum (JJJJ-MM-TT), monteur (optional)

    Returns:
        JSON mit {zeitraum, anzahl, termine[]} inklusive Kundenname je Termin.
    """
    try:
        return _antwort(liste_termine(_conn, params.von_datum, params.bis_datum,
                                      params.monteur))
    except FachlicherFehler as e:
        return _fehler(e)


@mcp.tool(name="betrieb_freie_slots",
          annotations=dict(title="Freie Zeitfenster finden", **NUR_LESEN))
async def betrieb_freie_slots(params: SlotEingabe) -> str:
    """Findet freie Zeitfenster eines Monteurs an einem Tag.

    Args:
        params: datum (JJJJ-MM-TT), dauer_minuten (15–480), monteur (str)

    Returns:
        JSON mit {datum, monteur, dauer_minuten, freie_fenster[{von, bis}]}.
        Eine leere Liste bedeutet: an diesem Tag passt die Dauer nirgends hinein.
    """
    try:
        return _antwort(freie_slots(_conn, params.datum, params.dauer_minuten,
                                    params.monteur))
    except FachlicherFehler as e:
        return _fehler(e)


@mcp.tool(name="betrieb_preisliste",
          annotations=dict(title="Leistungskatalog lesen", **NUR_LESEN))
async def betrieb_preisliste() -> str:
    """Gibt alle abrechenbaren Leistungen mit Einheit und Nettopreis aus.

    Returns:
        JSON mit {leistungen[{leistung, einheit, einzelpreis_netto}], mwst_satz}.
        Vor jeder Kalkulation aufrufen — nur diese Bezeichner werden akzeptiert.
    """
    from .core import MWST_SATZ, PREISLISTE
    return _antwort({
        "leistungen": [
            {"leistung": name, "einheit": einheit, "einzelpreis_netto": str(preis)}
            for name, (einheit, preis) in sorted(PREISLISTE.items())
        ],
        "mwst_satz": str(MWST_SATZ),
    })


@mcp.tool(name="betrieb_kalkuliere",
          annotations=dict(title="Positionen durchrechnen", **NUR_LESEN))
async def betrieb_kalkuliere(params: KalkulationEingabe) -> str:
    """Rechnet Positionen durch, ohne ein Angebot anzulegen.

    Args:
        params: positionen[{leistung, menge}]

    Returns:
        JSON mit {positionen[], netto, mwst, mwst_satz, brutto}.
        Nützlich für Rückfragen wie „Was würde das ungefähr kosten?", bei denen
        noch kein Angebot entstehen soll.
    """
    try:
        return _antwort(kalkuliere(params.positionen))
    except FachlicherFehler as e:
        return _fehler(e)


# --------------------------------------------------------------------------- #
# Schreibende Werkzeuge — Stufe 1: Vorschau
# --------------------------------------------------------------------------- #


@mcp.tool(name="betrieb_prepare_angebot",
          annotations={"title": "Angebot vorbereiten (schreibt nicht)",
                       "readOnlyHint": True, "destructiveHint": False,
                       "idempotentHint": False, "openWorldHint": False})
async def betrieb_prepare_angebot(params: AngebotVorbereitenEingabe) -> str:
    """Kalkuliert ein Angebot und erzeugt ein Freigabe-Token. Speichert nichts.

    Args:
        params: kunde_id (str), positionen[{leistung, menge}]

    Returns:
        JSON mit {vorschau, kalkulation, freigabe_token, hinweis}.
        Die Vorschau ist der Text, der einem Menschen vorgelegt werden soll.
        Das Token ist 5 Minuten gültig und nur für diese eine Kalkulation.
    """
    try:
        return _antwort(bereite_angebot_vor(_conn, _freigaben, params.kunde_id,
                                            params.positionen))
    except FachlicherFehler as e:
        return _fehler(e)


@mcp.tool(name="betrieb_prepare_termin",
          annotations={"title": "Termin vorbereiten (bucht nicht)",
                       "readOnlyHint": True, "destructiveHint": False,
                       "idempotentHint": False, "openWorldHint": False})
async def betrieb_prepare_termin(params: TerminVorbereitenEingabe) -> str:
    """Prüft einen Terminwunsch auf Konflikte und erzeugt ein Freigabe-Token.

    Args:
        params: kunde_id, datum (JJJJ-MM-TT), von (HH:MM), dauer_minuten,
                monteur, beschreibung

    Returns:
        JSON mit {vorschau, freigabe_token, hinweis} — oder {fehler} mit dem
        konkreten Konflikt, wenn der Monteur zu der Zeit gebunden ist.
    """
    try:
        return _antwort(bereite_termin_vor(
            _conn, _freigaben, params.kunde_id, params.datum, params.von,
            params.dauer_minuten, params.monteur, params.beschreibung))
    except FachlicherFehler as e:
        return _fehler(e)


# --------------------------------------------------------------------------- #
# Schreibende Werkzeuge — Stufe 2: Ausführung
# --------------------------------------------------------------------------- #


@mcp.tool(name="betrieb_commit_angebot",
          annotations={"title": "Angebot anlegen (schreibt)",
                       "readOnlyHint": False, "destructiveHint": False,
                       "idempotentHint": False, "openWorldHint": False})
async def betrieb_commit_angebot(params: FreigabeEingabe) -> str:
    """Legt das vorbereitete Angebot an. Verlangt ein gültiges Freigabe-Token.

    Args:
        params: freigabe_token (str) aus 'betrieb_prepare_angebot'

    Returns:
        JSON mit {angebot_id, status, brutto} oder {fehler}, wenn das Token
        unbekannt, abgelaufen oder für eine andere Aktion ausgestellt ist.

    Nur aufrufen, nachdem ein Mensch die Vorschau ausdrücklich bestätigt hat.
    """
    try:
        return _antwort(schreibe_angebot(_conn, _freigaben, params.freigabe_token))
    except FachlicherFehler as e:
        return _fehler(e)


@mcp.tool(name="betrieb_commit_termin",
          annotations={"title": "Termin buchen (schreibt)",
                       "readOnlyHint": False, "destructiveHint": False,
                       "idempotentHint": False, "openWorldHint": False})
async def betrieb_commit_termin(params: FreigabeEingabe) -> str:
    """Bucht den vorbereiteten Termin. Verlangt ein gültiges Freigabe-Token.

    Args:
        params: freigabe_token (str) aus 'betrieb_prepare_termin'

    Returns:
        JSON mit {termin_id, datum, von, bis} oder {fehler}. Der Zeitkonflikt
        wird unmittelbar vor dem Schreiben erneut geprüft.
    """
    try:
        return _antwort(schreibe_termin(_conn, _freigaben, params.freigabe_token))
    except FachlicherFehler as e:
        return _fehler(e)


if __name__ == "__main__":
    mcp.run()
