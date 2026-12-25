from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import scrape  # noqa: E402


class ScrapePureUnitTests(unittest.TestCase):
    def test_to_int_bool_returns_default(self):
        self.assertEqual(scrape._to_int(True, 5), 5)
        self.assertEqual(scrape._to_int(False, 0), 0)

    def test_to_int_valid_int_and_string(self):
        self.assertEqual(scrape._to_int(7, 1), 7)
        self.assertEqual(scrape._to_int("9", 1), 9)
        self.assertEqual(scrape._to_int(3.7, 1), 3)

    def test_to_int_invalid_returns_default(self):
        self.assertEqual(scrape._to_int(None, 10), 10)
        self.assertEqual(scrape._to_int([], 2), 2)
        self.assertEqual(scrape._to_int("abc", 42), 42)

    def test_norm_name_strips_accents_punct_and_spaces(self):
        self.assertEqual(scrape.norm_name("  La Casa   "), "la casa")
        n = scrape.norm_name("Café & Té, ¡Ya!")
        self.assertIn("cafe", n)
        self.assertIn("te", n)
        self.assertIn("ya", n)

    def test_title_norm_removes_embedded_date_suffix(self):
        self.assertEqual(scrape.title_norm("Obra - 28 de noviembre"), "obra")
        t = scrape.title_norm("Concierto – 29 de noviembre")
        self.assertTrue(t.startswith("concierto"))
        self.assertEqual(scrape.title_norm(None), "")

    def test_norm_session_builds_dict(self):
        sess = {"id": "s1", "startAt": "2026-10-20T18:00:00Z"}
        out = scrape.norm_session(sess)
        self.assertIsInstance(out, dict)

    def test_norm_event_basic(self):
        ev = {
            "id": "e1",
            "name": "Obra",
            "venue": {"name": "Teatro"},
            "price": {"min": 25},
        }
        out = scrape.norm_event(ev)
        self.assertIsInstance(out, dict)
        self.assertIn("event_id", out)
        self.assertIn("name", out)

    def test_link_event_exact_only(self):
        by_name = {scrape.title_norm("Obra"): {"event_id": "e1", "name": "Obra"}}
        ev, m = scrape.link_event("Obra", by_name)
        self.assertIsNotNone(ev)
        self.assertEqual(m, "exact")
        ev2, m2 = scrape.link_event("ObrA - 28 de noviembre", by_name)
        self.assertIsNotNone(ev2)
        self.assertEqual(m2, "exact")
        ev3, m3 = scrape.link_event("Otra Obra", by_name)
        self.assertIsNone(ev3)
        self.assertEqual(m3, "")
        ev4, m4 = scrape.link_event("", by_name)
        self.assertIsNone(ev4)
        self.assertEqual(m4, "")

    def test_md_v2_passthrough(self):
        self.assertEqual(scrape.mdv2("hola"), "hola")
        self.assertEqual(scrape.mdv2(""), "")

    def test_s(self):
        self.assertIsInstance(scrape._s(None), str)
        self.assertEqual(scrape._s(123), "123")


class NoCallAPI:
    """Fake que falla si se hace cualquier llamada de red."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def api_get(self, path: str):
        self.calls.append(path)
        raise AssertionError(f"llamada inesperada: {path}")

    def search(self, *args, **kwargs):
        self.calls.append("search")
        raise AssertionError("búsqueda inesperada")


class CallOptimizationTests(unittest.TestCase):
    def test_daily_enrichment_skips_past_dates(self):
        api = NoCallAPI()
        sessions = [
            {
                "event_id": None,
                "session_id": "s1",
                "title": "Obra vieja",
                "date": "2020-01-01",
                "start": "2020-01-01T18:00:00Z",
            }
        ]
        linked = scrape._resolve_unlinked_by_day(
            api, sessions, {}, {}, {}, "2026-10-15", False
        )
        self.assertEqual(linked, 0)
        self.assertEqual(api.calls, [])

    def test_search_link_skips_already_linked_sessions(self):
        api = NoCallAPI()
        sessions = [
            {
                "event_id": "e1",
                "session_id": "s1",
                "title": "Obra ya enlazada",
                "date": "2026-10-20",
                "start": "2026-10-20T18:00:00Z",
            }
        ]
        linked, none = scrape.search_link_titles(
            api, {}, {}, sessions, {}, False, set()
        )
        self.assertEqual((linked, none), (0, 0))
        self.assertEqual(api.calls, [])

    def test_search_link_skips_past_only_sessions(self):
        api = NoCallAPI()
        sessions = [
            {
                "event_id": None,
                "session_id": "s1",
                "title": "Obra pasada",
                "date": "2020-01-01",
                "start": "2020-01-01T18:00:00Z",
            }
        ]
        linked, none = scrape.search_link_titles(
            api, {}, {}, sessions, {}, False, set()
        )
        self.assertEqual((linked, none), (0, 0))
        self.assertEqual(api.calls, [])
