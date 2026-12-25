from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import scrape  # noqa: E402

TODAY = date(2026, 10, 15)
NOW_HM = "2026-10-15 00:00"


def event_json(eid: str, name: str, venue: str, start: str, price=25) -> dict:
    return {
        "id": eid,
        "name": name,
        "enclosure": {"name": venue, "address": "Calle Falsa 1"},
        "types": [{"name": "Teatro"}],
        "startAt": start,
        "priceMaxTicket": price,
        "photos": [],
    }


def session_json(sid: str, name: str, start: str) -> dict:
    return {
        "id": sid,
        "eventName": name,
        "startAt": start,
        "eventFormat": "standard",
    }


class FakeAPI:
    def __init__(self, listing: list[dict], calendars: dict):
        self.listing = listing
        self.calendars = calendars
        self.calendar_calls: list[tuple[int, int]] = []
        self.search_calls: list[tuple] = []

    def events_page(self, page=1, per_page=500):
        return {"items": self.listing if page == 1 else []}

    def month_calendar(self, year, month):
        self.calendar_calls.append((year, month))
        return {"items": self.calendars.get((year, month), [])}

    def search(self, *args, **kwargs):
        self.search_calls.append((args, kwargs))
        raise AssertionError("search-link no debe usarse en un pase sin novedades")


class DateDiffTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name) / "data"
        self.data.mkdir()
        self.state_file = self.data / "state.json"
        self.queue_file = self.data / "novelty_queue.json"
        p = patch.multiple(
            scrape,
            DATA=self.data,
            STATE_FILE=self.state_file,
            QUEUE_FILE=self.queue_file,
            FILTERS=(),
        )
        p.start()
        self.addCleanup(p.stop)

    def _write_state(self, seen: dict, sweep_day: str = "2026-10-15") -> None:
        state = {
            "seen": seen,
            "search_events": {},
            "title_search_tried": {},
            "search_used": {},
            "catalog_full_seen": True,
            "last_catalog_sweep": sweep_day,
        }
        self.state_file.write_text(json.dumps(state), encoding="utf-8")

    def _read_state(self) -> dict:
        return json.loads(self.state_file.read_text(encoding="utf-8"))

    def _run(self, api: FakeAPI) -> tuple[int, str]:
        err = io.StringIO()
        with (
            patch.object(scrape, "_today_madrid", return_value=TODAY),
            patch.object(scrape, "_now_madrid_hm", return_value=NOW_HM),
            contextlib.redirect_stderr(err),
        ):
            rc = scrape.cmd_pass(api, dry_run=False)
        return rc, err.getvalue()

    @staticmethod
    def _seen_record(title: str, dates, venue: str = "Sala X") -> dict:
        return {
            "title": title,
            "price": 25,
            "venue": venue,
            "address": "Calle Falsa 1",
            "types": ["Teatro"],
            "start": "2026-10-20T18:00:00Z",
            "photos": [],
            "first_seen": "2026-10-01",
            "last_seen": "2026-10-14",
            "dates": dates,
        }

    def test_detects_new_date_without_any_novelty(self):
        old_start = "2026-10-20T18:00:00Z"
        new_start = "2026-11-05T19:30:00Z"
        old_fmt = scrape._fmt_session(old_start[:10], old_start)
        new_fmt = scrape._fmt_session(new_start[:10], new_start)
        self._write_state({"e1": self._seen_record("Obra", [old_fmt])})
        api = FakeAPI(
            [event_json("e1", "Obra", "Sala X", old_start)],
            {
                (2026, 10): [session_json("s1", "Obra", old_start)],
                (2026, 11): [session_json("s2", "Obra", new_start)],
            },
        )

        rc, err = self._run(api)
        self.assertEqual(rc, 0)
        self.assertIn("1 eventos ya vistos con fechas nuevas", err)
        self.assertEqual(api.calendar_calls, [(2026, 10), (2026, 11)])
        self.assertEqual(api.search_calls, [])
        queue = json.loads(self.queue_file.read_text(encoding="utf-8"))
        self.assertEqual(len(queue), 1)
        self.assertEqual(queue[0]["title"], "Obra")
        self.assertEqual(queue[0]["new_dates"], [new_fmt])
        self.assertEqual(queue[0]["dates"], [old_fmt, new_fmt])
        self.assertEqual(self._read_state()["seen"]["e1"]["dates"], [old_fmt, new_fmt])

        # Segundo pase con el mismo calendario: la fecha ya está en la
        # baseline y no se vuelve a avisar.
        self.queue_file.unlink()
        rc, err = self._run(api)
        self.assertEqual(rc, 0)
        self.assertNotIn("eventos ya vistos con fechas nuevas", err)
        self.assertEqual(json.loads(self.queue_file.read_text(encoding="utf-8")), [])

    def test_first_pass_seeds_baseline_without_flooding(self):
        old_start = "2026-10-20T18:00:00Z"
        new_start = "2026-11-05T19:30:00Z"
        old_fmt = scrape._fmt_session(old_start[:10], old_start)
        new_fmt = scrape._fmt_session(new_start[:10], new_start)
        self._write_state({"e1": self._seen_record("Obra", None)})
        api = FakeAPI(
            [event_json("e1", "Obra", "Sala X", old_start)],
            {
                (2026, 10): [session_json("s1", "Obra", old_start)],
                (2026, 11): [session_json("s2", "Obra", new_start)],
            },
        )

        rc, err = self._run(api)
        self.assertEqual(rc, 0)
        self.assertNotIn("eventos ya vistos con fechas nuevas", err)
        self.assertEqual(json.loads(self.queue_file.read_text(encoding="utf-8")), [])
        self.assertEqual(self._read_state()["seen"]["e1"]["dates"], [old_fmt, new_fmt])

    def test_runs_even_when_all_novelties_are_filtered(self):
        old_start = "2026-10-20T18:00:00Z"
        new_start = "2026-11-05T19:30:00Z"
        new_fmt = scrape._fmt_session(new_start[:10], new_start)
        old_fmt = scrape._fmt_session(old_start[:10], old_start)
        self._write_state(
            {"e1": self._seen_record("Obra", [old_fmt])}, sweep_day="2026-10-14"
        )
        api = FakeAPI(
            [
                event_json("e1", "Obra", "Sala X", old_start),
                event_json("e2", "Nueva filtrada", "Otra Sala", new_start),
            ],
            {
                (2026, 10): [session_json("s1", "Obra", old_start)],
                (2026, 11): [session_json("s2", "Obra", new_start)],
            },
        )

        with patch.object(scrape, "FILTERS", ({"venues": ["Sala X"]},)):
            rc, err = self._run(api)
        self.assertEqual(rc, 0)
        self.assertIn("novedades fuera del filtro", err)
        self.assertEqual(api.calendar_calls, [(2026, 10), (2026, 11)])
        self.assertEqual(api.search_calls, [])
        queue = json.loads(self.queue_file.read_text(encoding="utf-8"))
        self.assertEqual(len(queue), 1)
        self.assertEqual(queue[0]["title"], "Obra")
        self.assertEqual(queue[0]["new_dates"], [new_fmt])

    def test_exclude_filters_block_novelty(self):
        start = "2026-11-05T19:30:00Z"
        self._write_state(
            {"e0": self._seen_record("Otra", [], venue="Otra Sala")},
            sweep_day="2026-10-14",
        )
        api = FakeAPI(
            [event_json("e1", "Obra", "Teatro Muñoz Seca", start)],
            {(2026, 10): [], (2026, 11): [session_json("s1", "Obra", start)]},
        )
        with (
            patch.object(scrape, "FILTERS", ({"venues": ["Teatro Muñoz Seca"]},)),
            patch.object(
                scrape, "EXCLUDE_FILTERS", ({"venues": ["Teatro Muñoz Seca"]},)
            ),
        ):
            rc, err = self._run(api)
        self.assertEqual(rc, 0)
        queue = json.loads(self.queue_file.read_text(encoding="utf-8"))
        self.assertEqual(queue, [])

    def test_exclude_filters_take_precedence_over_filters(self):
        start = "2026-11-05T19:30:00Z"
        self._write_state(
            {"e0": self._seen_record("Otra", [], venue="Otra Sala")},
            sweep_day="2026-10-14",
        )
        api = FakeAPI(
            [event_json("e1", "Cuentacuentos", "Otra Sala", start, price=10)],
            {(2026, 10): [], (2026, 11): [session_json("s1", "Cuentacuentos", start)]},
        )
        # Sin filtros positivos (avisa todo) pero excluido por tipo
        with (
            patch.object(scrape, "FILTERS", ()),
            patch.object(scrape, "EXCLUDE_FILTERS", ({"types": ["Teatro"]},)),
        ):
            rc, err = self._run(api)
        self.assertEqual(rc, 0)
        queue = json.loads(self.queue_file.read_text(encoding="utf-8"))
        self.assertEqual(queue, [])

    def test_novelty_months_are_added_to_months(self):
        new_start = "2027-01-10T19:00:00Z"
        new_fmt = scrape._fmt_session(new_start[:10], new_start)
        self._write_state(
            {"e1": self._seen_record("Obra vista", ["2026-10-20 20:00"])},
            sweep_day="2026-10-14",
        )
        api = FakeAPI(
            [
                event_json("e1", "Obra vista", "Sala X", "2026-10-20T18:00:00Z"),
                event_json("e2", "Obra futura", "Sala Y", new_start),
            ],
            {
                (2026, 10): [],
                (2026, 11): [],
                (2027, 1): [session_json("s1", "Obra futura", new_start)],
            },
        )

        rc, _ = self._run(api)
        self.assertEqual(rc, 0)
        self.assertEqual(api.calendar_calls, [(2026, 10), (2026, 11), (2027, 1)])
        queue = json.loads(self.queue_file.read_text(encoding="utf-8"))
        self.assertEqual(len(queue), 1)
        self.assertEqual(queue[0]["title"], "Obra futura")
        self.assertEqual(queue[0]["dates"], [new_fmt])


if __name__ == "__main__":
    unittest.main(verbosity=2)
