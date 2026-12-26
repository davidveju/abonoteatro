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
TODAY_S = TODAY.isoformat()
NOW_HM = "2026-10-15 00:00"
YESTERDAY_S = "2026-10-14"


def event_json(
    eid: str,
    name: str,
    venue: str = "Sala X",
    start: str = "2026-10-20T18:00:00Z",
    price=25,
    types=("Teatro",),
) -> dict:
    return {
        "id": eid,
        "name": name,
        "enclosure": {"name": venue, "address": "Calle Falsa 1"},
        "types": [{"name": t} for t in types],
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
    def __init__(self, listing: list[dict], calendars: dict, search_hits=None):
        self.listing = listing
        self.calendars = calendars
        self.search_hits = search_hits or {}
        self.events_calls: list[int] = []
        self.calendar_calls: list[tuple[int, int]] = []
        self.search_calls: list[tuple] = []
        self.api_calls: list[str] = []

    def events_page(self, page=1, per_page=1000):
        self.events_calls.append(page)
        return {"items": self.listing if page == 1 else []}

    def month_calendar(self, year, month):
        self.calendar_calls.append((year, month))
        return {"items": self.calendars.get((year, month), [])}

    def search(self, text="", day="", page=1, per_page=10):
        self.search_calls.append((text, day, page, per_page))
        return list(self.search_hits.get(text, []))

    def api_get(self, path, **kw):
        self.api_calls.append(path)
        raise AssertionError(f"api_get inesperado: {path}")


class ScrapePassTests(unittest.TestCase):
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
            EXCLUDE_FILTERS=(),
        )
        p.start()
        self.addCleanup(p.stop)

    def _seen_record(
        self,
        title: str = "Obra",
        dates=None,
        price=25,
        venue: str = "Sala X",
        types=("Teatro",),
    ) -> dict:
        return {
            "title": title,
            "price": price,
            "venue": venue,
            "address": "Calle Falsa 1",
            "types": list(types),
            "start": "2026-10-20T18:00:00Z",
            "photos": [],
            "first_seen": "2026-10-01",
            "last_seen": "2026-10-14",
            "dates": dates,
        }

    def _write_state(self, seen: dict, **extra) -> None:
        state = {
            "seen": seen,
            "search_events": {},
            "title_search_tried": {},
            "search_used": {},
            "catalog_full_seen": True,
            "last_catalog_sweep": TODAY_S,
        }
        state.update(extra)
        self.state_file.write_text(json.dumps(state), encoding="utf-8")

    def _read_state(self) -> dict:
        return json.loads(self.state_file.read_text(encoding="utf-8"))

    def _queue(self) -> list:
        if not self.queue_file.exists():
            return []
        return json.loads(self.queue_file.read_text(encoding="utf-8"))

    def _run(self, api: FakeAPI, dry_run: bool = False) -> tuple[int, str]:
        err = io.StringIO()
        with (
            patch.object(scrape, "_today_madrid", return_value=TODAY),
            patch.object(scrape, "_now_madrid_hm", return_value=NOW_HM),
            contextlib.redirect_stderr(err),
        ):
            rc = scrape.cmd_pass(api, dry_run=dry_run)
        return rc, err.getvalue()

    # ── pase estable: 2 requests, sin catálogo ──────────────────────────
    def test_stable_pass_requests_only_two_calendars(self):
        old = "2026-10-20T18:00:00Z"
        old_fmt = scrape._fmt_session(old[:10], old)
        self._write_state({"e1": self._seen_record(dates=[old_fmt])})
        api = FakeAPI(
            [event_json("e1", "Obra", start=old)],
            {
                (2026, 10): [session_json("s1", "Obra", old)],
                (2026, 11): [],
            },
        )
        rc, _err = self._run(api)
        self.assertEqual(rc, 0)
        self.assertEqual(api.events_calls, [])
        self.assertEqual(api.calendar_calls, [(2026, 10), (2026, 11)])
        self.assertEqual(api.search_calls, [])
        self.assertEqual(self._queue(), [])

    # ── fechas nuevas sin catálogo, con metadata cacheada ───────────────
    def test_new_date_for_known_event_alerts_with_cached_metadata(self):
        old = "2026-10-20T18:00:00Z"
        new = "2026-11-05T19:30:00Z"
        old_fmt = scrape._fmt_session(old[:10], old)
        new_fmt = scrape._fmt_session(new[:10], new)
        self._write_state({"e1": self._seen_record(dates=[old_fmt])})
        api = FakeAPI(
            [event_json("e1", "Obra", start=old)],
            {
                (2026, 10): [session_json("s1", "Obra", old)],
                (2026, 11): [session_json("s2", "Obra", new)],
            },
        )
        rc, _err = self._run(api)
        self.assertEqual(rc, 0)
        self.assertEqual(api.events_calls, [])
        queue = self._queue()
        self.assertEqual(len(queue), 1)
        item = queue[0]
        self.assertEqual(item["title"], "Obra")
        self.assertEqual(item["venue"], "Sala X")
        self.assertEqual(item["types"], ["Teatro"])
        self.assertEqual(item["price"], 25)
        self.assertEqual(item["new_dates"], [new_fmt])

    # ── título desconocido: pide catálogo en ese mismo pase ────────────
    def test_unknown_title_triggers_one_catalog_fetch_and_alerts(self):
        old = "2026-10-20T18:00:00Z"
        old_fmt = scrape._fmt_session(old[:10], old)
        new = "2026-11-05T19:30:00Z"
        new_fmt = scrape._fmt_session(new[:10], new)
        self._write_state({"e1": self._seen_record(dates=[old_fmt])})
        listing = [
            event_json("e1", "Obra", start=old),
            event_json("e2", "Nueva Obra", venue="Teatro Nuevo", start=new),
        ]
        api = FakeAPI(
            listing,
            {
                (2026, 10): [session_json("s1", "Obra", old)],
                (2026, 11): [session_json("s2", "Nueva Obra", new)],
            },
        )
        rc, err = self._run(api)
        self.assertEqual(rc, 0)
        self.assertEqual(api.events_calls, [1])
        self.assertIn("título(s) desconocido(s)", err)
        queue = self._queue()
        self.assertEqual(len(queue), 1)
        self.assertEqual(queue[0]["title"], "Nueva Obra")
        self.assertEqual(queue[0]["venue"], "Teatro Nuevo")
        self.assertIn(new_fmt, queue[0]["dates"])
        state = self._read_state()
        self.assertEqual(state["seen"]["e2"]["venue"], "Teatro Nuevo")
        self.assertEqual(state["last_catalog_sweep"], TODAY_S)
        self.assertNotIn("e2", state.get("events_meta", {}))

        # Segundo pase con el mismo calendario: ya conoce el título → 0 catálogo.
        self.queue_file.unlink()
        rc2, _ = self._run(api)
        self.assertEqual(rc2, 0)
        self.assertEqual(api.events_calls, [1])
        self.assertEqual(self._queue(), [])

    # ── barrido diario descubre evento lejano (sin sesiones en ventana) ──
    def test_daily_sweep_detects_far_future_new_event(self):
        far = "2027-03-01T19:00:00Z"
        self._write_state(
            {"e1": self._seen_record(dates=[])},
            last_catalog_sweep=YESTERDAY_S,
        )
        api = FakeAPI(
            [
                event_json("e1", "Obra", start="2026-10-20T18:00:00Z"),
                event_json("e2", "Evento Lejano", venue="Gran Sala", start=far),
            ],
            {(2026, 10): [], (2026, 11): []},
        )
        rc, _err = self._run(api)
        self.assertEqual(rc, 0)
        self.assertEqual(api.events_calls, [1])
        queue = self._queue()
        self.assertEqual(len(queue), 1)
        self.assertEqual(queue[0]["title"], "Evento Lejano")
        self.assertEqual(queue[0]["dates"], [])
        self.assertTrue(queue[0]["start_display"])
        state = self._read_state()
        self.assertEqual(state["last_catalog_sweep"], TODAY_S)
        self.assertIn("e2", state["seen"])

        # Mismo día, siguiente pase: no repite el barrido.
        self.queue_file.unlink()
        calls = len(api.events_calls)
        rc2, _ = self._run(api)
        self.assertEqual(rc2, 0)
        self.assertEqual(len(api.events_calls), calls)

    # ── primer pase: siembra silenciosa ─────────────────────────────────
    def test_first_pass_seeds_silently(self):
        start = "2026-11-05T19:30:00Z"
        start_fmt = scrape._fmt_session(start[:10], start)
        api = FakeAPI(
            [event_json("e1", "Obra", start=start)],
            {
                (2026, 10): [],
                (2026, 11): [session_json("s1", "Obra", start)],
            },
        )
        rc, _err = self._run(api)
        self.assertEqual(rc, 0)
        self.assertEqual(api.events_calls, [1])
        self.assertEqual(self._queue(), [])
        state = self._read_state()
        self.assertTrue(state["catalog_full_seen"])
        self.assertEqual(state["last_catalog_sweep"], TODAY_S)
        self.assertEqual(state["seen"]["e1"]["venue"], "Sala X")
        self.assertIn(start_fmt, state["seen"]["e1"]["dates"])

    # ── evento filtrado: no se siembra en seen pero no repite catálogo ──
    def test_filtered_new_event_does_not_trigger_catalog_every_pass(self):
        new = "2026-11-05T19:30:00Z"
        self._write_state({"e1": self._seen_record(dates=[])})
        api = FakeAPI(
            [
                event_json("e1", "Obra", venue="Sala X"),
                event_json("e2", "Obra Filtrada", venue="Otra Sala", start=new),
            ],
            {
                (2026, 10): [],
                (2026, 11): [session_json("s2", "Obra Filtrada", new)],
            },
        )
        with patch.object(scrape, "FILTERS", ({"venues": ["Sala X"]},)):
            rc, _err = self._run(api)
        self.assertEqual(rc, 0)
        self.assertEqual(api.events_calls, [1])
        self.assertEqual(self._queue(), [])
        state = self._read_state()
        self.assertNotIn("e2", state["seen"])
        self.assertIn("e2", state.get("events_meta", {}))

        rc2, _ = self._run(api)
        self.assertEqual(rc2, 0)
        self.assertEqual(api.events_calls, [1])  # no re-pide catálogo

    # ── título fuera del listado: fallback a búsqueda y aviso ──────────
    def test_unknown_title_outside_listing_resolves_via_search(self):
        new = "2026-11-05T19:30:00Z"
        new_fmt = scrape._fmt_session(new[:10], new)
        # e1 no tiene sesiones en este pase: evita ruido de fechas nuevas.
        self._write_state({"e1": self._seen_record(dates=[])})
        api = FakeAPI(
            [event_json("e1", "Obra")],
            {(2026, 10): [], (2026, 11): [session_json("s2", "Misteriosa", new)]},
            search_hits={"Misteriosa": [event_json("e9", "Misteriosa", start=new)]},
        )
        with patch.object(scrape, "DAILY_ENRICH_BUDGET_DAY", 0):
            rc, _err = self._run(api)
        self.assertEqual(rc, 0)
        self.assertEqual(api.events_calls, [1])
        self.assertTrue(api.search_calls)
        queue = self._queue()
        self.assertEqual(len(queue), 1)
        self.assertEqual(queue[0]["title"], "Misteriosa")
        self.assertIn(new_fmt, queue[0]["dates"])
        state = self._read_state()
        self.assertIn("e9", state["seen"])


class FailureAlertTests(unittest.TestCase):
    def test_failure_alert_goes_to_telegram_with_dedupe(self):
        import notify_alerts as na

        with tempfile.TemporaryDirectory() as td:
            last_fail = Path(td) / "last_fail_notify"
            calls = []
            old_send = na._send_telegram
            na._send_telegram = lambda text, photo, token, chat, parse_mode="": (
                calls.append((text, photo, token, chat)) or (True, "")
            )
            try:
                with (
                    patch.multiple(scrape, LAST_FAIL=last_fail),
                    contextlib.redirect_stdout(io.StringIO()),
                ):
                    scrape._notify_failure(
                        1,
                        "STOP: algo falló",
                        "",
                        False,
                    )
                    scrape._notify_failure(
                        1,
                        "STOP: algo falló otra vez",
                        "",
                        False,
                    )
            finally:
                na._send_telegram = old_send
            self.assertEqual(len(calls), 1)
            self.assertIn("pase con fallo", calls[0][0])
            self.assertIn("STOP: algo falló", calls[0][0])
            self.assertEqual(calls[0][1], "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
