"""Erzeugt eine Demo-Datenbank, damit der Server ohne Fremdsystem läuft.

Alle Daten sind erfunden. Der Betrieb ist ein Gebäudedienstleister mit drei
Monteuren — klein genug, um den Terminplan im Kopf zu behalten, groß genug,
damit Konflikte und freie Fenster überhaupt auftreten.
"""

from __future__ import annotations

from pathlib import Path

from .core import verbinde

KUNDEN = [
    ("K-1001", "Hausverwaltung Keller GmbH", "Hausverwaltung", "Pforzheim",
     "07231 445566", "office@hv-keller.example"),
    ("K-1002", "Bäckerei Ostermann", "Gewerbe", "Neustadt",
     "07041 998877", "info@ostermann.example"),
    ("K-1003", "Praxis Dr. Wendel", "Praxis", "Vaihingen an der Enz",
     "07042 223344", "empfang@praxis-wendel.example"),
    ("K-1004", "Autohaus Reichert", "Gewerbe", "Pforzheim",
     "07231 776655", "service@autohaus-reichert.example"),
    ("K-1005", "WEG Lindenstraße 14", "Wohneigentum", "Neustadt",
     None, "verwaltung@weg-linden.example"),
]

TERMINE = [
    ("TER-2001", "K-1001", "2026-09-01", "08:00", "11:00", "Kaya",
     "Treppenhausreinigung, 3 Aufgänge"),
    ("TER-2002", "K-1002", "2026-09-01", "13:00", "15:30", "Kaya",
     "Grundreinigung Verkaufsraum"),
    ("TER-2003", "K-1003", "2026-09-01", "09:00", "12:00", "Berger",
     "Fensterreinigung, 24 Elemente"),
    ("TER-2004", "K-1004", "2026-09-02", "08:00", "16:00", "Berger",
     "Grundreinigung Werkstatt"),
    ("TER-2005", "K-1005", "2026-09-02", "10:00", "11:30", "Kaya",
     "Unterhaltsreinigung Gemeinschaftsflächen"),
]

ANGEBOTE = [
    ("ANG-2026-4711", "K-1001", "2026-08-20",
     '[{"leistung": "unterhaltsreinigung_qm", "menge": "420", "einheit": "m\\u00b2", '
     '"einzelpreis": "1.10", "summe": "462.00"}]',
     "462.00", "549.78", "versendet"),
]


def befuellen(db_pfad: Path) -> None:
    """Legt die Demo-Datenbank an. Vorhandene Datei wird ersetzt."""
    if db_pfad.exists():
        db_pfad.unlink()

    conn = verbinde(db_pfad)
    conn.executemany("INSERT INTO kunden VALUES (?, ?, ?, ?, ?, ?)", KUNDEN)
    conn.executemany("INSERT INTO termine VALUES (?, ?, ?, ?, ?, ?, ?)", TERMINE)
    conn.executemany("INSERT INTO angebote VALUES (?, ?, ?, ?, ?, ?, ?)", ANGEBOTE)
    conn.commit()
    conn.close()


if __name__ == "__main__":
    ziel = Path(__file__).resolve().parents[2] / "betrieb.db"
    befuellen(ziel)
    print(f"Demo-Datenbank angelegt: {ziel}")
