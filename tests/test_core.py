"""Tests der Fachlogik.

Bewusst ohne MCP-Abhängigkeit: Die Regeln, auf die es ankommt — Kalkulation,
Konfliktprüfung, Freigabe-Schranke — gehören in ``core`` und müssen dort ohne
laufenden Server prüfbar sein.
"""

from __future__ import annotations

import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from betrieb_mcp.core import (  # noqa: E402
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
from betrieb_mcp.seed import befuellen  # noqa: E402


class Basis(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        pfad = Path(self._tmp.name) / "test.db"
        befuellen(pfad)
        self.conn = verbinde(pfad)
        self.freigaben = Freigabespeicher()

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()


class TestLesen(Basis):
    def test_suche_findet_ueber_ort(self):
        ergebnis = suche_kunden(self.conn, "Neustadt")
        namen = [k["name"] for k in ergebnis["kunden"]]
        self.assertIn("Bäckerei Ostermann", namen)
        self.assertEqual(ergebnis["gesamt"], len(namen))

    def test_suche_blaettert(self):
        seite = suche_kunden(self.conn, "", limit=2, offset=0)
        self.assertEqual(seite["anzahl"], 2)
        self.assertTrue(seite["weitere_vorhanden"])

    def test_unbekannter_kunde_erklaert_sich(self):
        with self.assertRaises(FachlicherFehler) as ctx:
            hole_kunde(self.conn, "K-9999")
        self.assertIn("Kundensuche", str(ctx.exception))

    def test_termine_lassen_sich_auf_monteur_filtern(self):
        alle = liste_termine(self.conn, "2026-09-01", "2026-09-02")
        nur_kaya = liste_termine(self.conn, "2026-09-01", "2026-09-02", monteur="kaya")
        self.assertGreater(alle["anzahl"], nur_kaya["anzahl"])
        self.assertTrue(all(t["monteur"] == "Kaya" for t in nur_kaya["termine"]))

    def test_verdrehter_zeitraum_wird_abgefangen(self):
        with self.assertRaises(FachlicherFehler):
            liste_termine(self.conn, "2026-09-05", "2026-09-01")


class TestSlots(Basis):
    def test_luecke_zwischen_zwei_terminen(self):
        # Kaya: 08:00–11:00 und 13:00–15:30 → frei 11:00–13:00 und 15:30–17:00
        ergebnis = freie_slots(self.conn, "2026-09-01", 90, "Kaya")
        fenster = [(f["von"], f["bis"]) for f in ergebnis["freie_fenster"]]
        self.assertIn(("11:00", "13:00"), fenster)
        self.assertIn(("15:30", "17:00"), fenster)

    def test_zu_lange_dauer_findet_nichts(self):
        ergebnis = freie_slots(self.conn, "2026-09-01", 240, "Kaya")
        self.assertEqual(ergebnis["freie_fenster"], [])

    def test_randfenster_nach_langem_auftrag(self):
        # Berger ist am 02.09. von 08:00–16:00 gebunden. Eine Stunde passt danach
        # noch, anderthalb nicht mehr — die Grenze zum Feierabend muss halten.
        eine_stunde = freie_slots(self.conn, "2026-09-02", 60, "Berger")
        self.assertEqual([(f["von"], f["bis"]) for f in eine_stunde["freie_fenster"]],
                         [("16:00", "17:00")])

        neunzig_minuten = freie_slots(self.conn, "2026-09-02", 90, "Berger")
        self.assertEqual(neunzig_minuten["freie_fenster"], [])


class TestKalkulation(Basis):
    def test_summen_und_mwst(self):
        ergebnis = kalkuliere([
            {"leistung": "monteurstunde", "menge": 3},
            {"leistung": "anfahrt", "menge": 1},
        ])
        self.assertEqual(ergebnis["netto"], "280.50")   # 3 × 78,50 + 45,00
        self.assertEqual(ergebnis["mwst"], "53.30")     # 19 %
        self.assertEqual(ergebnis["brutto"], "333.80")

    def test_rundung_bleibt_exakt(self):
        # 7 × 2,40 = 16,80 → MwSt 3,192 muss auf 3,19 kaufmännisch runden
        ergebnis = kalkuliere([{"leistung": "grundreinigung_qm", "menge": 7}])
        self.assertEqual(ergebnis["netto"], "16.80")
        self.assertEqual(ergebnis["mwst"], "3.19")

    def test_unbekannte_leistung_nennt_alternativen(self):
        with self.assertRaises(FachlicherFehler) as ctx:
            kalkuliere([{"leistung": "raketenstart", "menge": 1}])
        self.assertIn("monteurstunde", str(ctx.exception))

    def test_menge_null_wird_abgelehnt(self):
        with self.assertRaises(FachlicherFehler):
            kalkuliere([{"leistung": "anfahrt", "menge": 0}])

    def test_leeres_angebot_wird_abgelehnt(self):
        with self.assertRaises(FachlicherFehler):
            kalkuliere([])


class TestFreigabeSchranke(Basis):
    def test_vorschau_schreibt_nichts(self):
        vorher = len(hole_kunde(self.conn, "K-1002")["angebote"])
        bereite_angebot_vor(self.conn, self.freigaben, "K-1002",
                            [{"leistung": "anfahrt", "menge": 1}])
        nachher = len(hole_kunde(self.conn, "K-1002")["angebote"])
        self.assertEqual(vorher, nachher)

    def test_token_schreibt_genau_einmal(self):
        vorbereitet = bereite_angebot_vor(self.conn, self.freigaben, "K-1002",
                                          [{"leistung": "anfahrt", "menge": 1}])
        token = vorbereitet["freigabe_token"]

        ergebnis = schreibe_angebot(self.conn, self.freigaben, token)
        self.assertTrue(ergebnis["angebot_id"].startswith("ANG-"))

        # Wiedereinlösung desselben Tokens darf kein zweites Angebot erzeugen
        with self.assertRaises(FachlicherFehler):
            schreibe_angebot(self.conn, self.freigaben, token)

    def test_token_ist_nicht_zwischen_aktionen_uebertragbar(self):
        vorbereitet = bereite_angebot_vor(self.conn, self.freigaben, "K-1002",
                                          [{"leistung": "anfahrt", "menge": 1}])
        with self.assertRaises(FachlicherFehler) as ctx:
            schreibe_termin(self.conn, self.freigaben, vorbereitet["freigabe_token"])
        self.assertIn("nicht übertragbar", str(ctx.exception))

    def test_erfundenes_token_wird_abgewiesen(self):
        with self.assertRaises(FachlicherFehler):
            schreibe_angebot(self.conn, self.freigaben, "frg_ausgedacht")

    def test_abgelaufenes_token_wird_abgewiesen(self):
        vorbereitet = bereite_angebot_vor(self.conn, self.freigaben, "K-1002",
                                          [{"leistung": "anfahrt", "menge": 1}])
        freigabe = self.freigaben._offen[vorbereitet["freigabe_token"]]
        freigabe.erstellt_um -= 10_000  # künstlich altern lassen
        with self.assertRaises(FachlicherFehler) as ctx:
            schreibe_angebot(self.conn, self.freigaben, vorbereitet["freigabe_token"])
        self.assertIn("abgelaufen", str(ctx.exception))


class TestTerminbuchung(Basis):
    def test_konflikt_wird_erkannt_und_erklaert(self):
        with self.assertRaises(FachlicherFehler) as ctx:
            bereite_termin_vor(self.conn, self.freigaben, "K-1002", "2026-09-01",
                               "09:00", 60, "Kaya", "Nachkontrolle")
        meldung = str(ctx.exception)
        self.assertIn("bereits gebunden", meldung)
        self.assertIn("betrieb_freie_slots", meldung)

    def test_termin_nach_feierabend_wird_abgelehnt(self):
        with self.assertRaises(FachlicherFehler) as ctx:
            bereite_termin_vor(self.conn, self.freigaben, "K-1002", "2026-09-03",
                               "16:30", 120, "Kaya", "Spätschicht")
        self.assertIn("Feierabend", str(ctx.exception))

    def test_freier_slot_laesst_sich_buchen(self):
        vorbereitet = bereite_termin_vor(self.conn, self.freigaben, "K-1002",
                                         "2026-09-01", "11:00", 90, "Kaya",
                                         "Fensterreinigung")
        ergebnis = schreibe_termin(self.conn, self.freigaben, vorbereitet["freigabe_token"])
        self.assertEqual(ergebnis["von"], "11:00")
        self.assertEqual(ergebnis["bis"], "12:30")

        danach = freie_slots(self.conn, "2026-09-01", 60, "Kaya")
        self.assertNotIn(("11:00", "13:00"),
                         [(f["von"], f["bis"]) for f in danach["freie_fenster"]])

    def test_slot_der_zwischenzeitlich_belegt_wurde(self):
        """Der eigentliche Grund für die zweite Prüfung vor dem Schreiben."""
        erste = bereite_termin_vor(self.conn, self.freigaben, "K-1002", "2026-09-01",
                                   "11:00", 90, "Kaya", "Variante A")
        zweite = bereite_termin_vor(self.conn, self.freigaben, "K-1003", "2026-09-01",
                                    "11:30", 60, "Kaya", "Variante B")

        schreibe_termin(self.conn, self.freigaben, erste["freigabe_token"])
        with self.assertRaises(FachlicherFehler) as ctx:
            schreibe_termin(self.conn, self.freigaben, zweite["freigabe_token"])
        self.assertIn("zwischen Vorschau und Bestätigung", str(ctx.exception))


if __name__ == "__main__":
    unittest.main(verbosity=2)
