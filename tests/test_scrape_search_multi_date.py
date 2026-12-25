from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import scrape  # noqa: E402

TODAY = date(2026, 10, 15)
NOW_HM = "2026-10-15 00:00"


def _day(offset: int) -> str:
    return (scrape._today_madrid() + timedelta(days=offset)).isoformat()


def _session(
    sid: str,
    title: str,
    day: str,
    event_id: str | None = None,
) -> dict:
    s = {
        "session_id": sid,
        "title": title,
        "date": day,
        "start": f"{day}T18:00:00Z",
    }
    if event_id is not None:
        s["event_id"] = event_id
    return s


def _event(eid: str, name: str, venue: str = "Sala X", price: int = 20) -> dict:
    return {
        "id": eid,
        "name": name,
        "enclosure": {"name": venue, "address": "Calle Falsa 1"},
        "startAt": "2026-11-01T18:00:00Z",
        "priceMaxTicket": price,
        "photos": [],
    }


class SearchResponse:
    status_code = 200

    def __init__(self, payload: dict) -> None:
        self._payload = payload

    def json(self) -> dict:
        return self._payload


class SearchAPI:
    """API falsa: búsquedas controladas y calendario diario opcional."""

    def __init__(
        self,
        results: dict[str, list[dict]] | None = None,
        daily: dict[str, dict] | None = None,
    ) -> None:
        self.results = results or {}
        self.daily = daily or {}
        self.search_texts: list[str] = []
        self.api_calls: list[str] = []

    def search(self, text: str = "", per_page: int = 50) -> list[dict]:
        self.search_texts.append(text)
        return self.results.get(text, [])

    def api_get(self, path: str):
        self.api_calls.append(path)
        if path in self.daily:
            return SearchResponse(self.daily[path])
        raise AssertionError(f"calendario diario inesperado: {path}")


def _calendar_path(day: str) -> str:
    y, m, d = day.split("-")
    return f"web/events_sessions_individuals/calendar/{y}/{m}/{d}"


def _daily_item(sid: str, eid, name: str, day: str) -> dict:
    return {
        "id": sid,
        "eventId": eid,
        "eventName": name,
        "enclosureName": "Sala X",
        "priceMaxTicket": 20,
        "photos": [],
        "startAt": f"{day}T18:00:00Z",
    }


class MultiDateSearchTests(unittest.TestCase):
    def _run_search(self, api, sessions, state, min_dates):
        catalog: dict = {}
        by_name: dict = {}
        err = io.StringIO()
        with (
            patch.object(scrape, "save_state"),
            contextlib.redirect_stderr(err),
        ):
            result = scrape.search_link_titles(
                api,
                catalog,
                by_name,
                sessions,
                state,
                False,
                set(),
                min_dates=min_dates,
            )
        return result, catalog, by_name, err.getvalue()

    def test_multi_fecha_busca_solo_titulos_repetidos_y_enlaza_sus_sesiones(self):
        today = scrape._today_madrid().isoformat()
        days = [_day(1), _day(2), _day(3)]
        sessions = [
            _session("s1", "Obra X", days[0]),
            _session("s2", "Obra X", days[1]),
            _session("s3", "Obra X", days[2]),
            _session("s4", "Obra Y", _day(4)),
        ]
        state: dict = {}
        api = SearchAPI({"Obra X": [_event("e1", "Obra X")]})

        result, catalog, by_name, _err = self._run_search(
            api, sessions, state, min_dates=2
        )

        self.assertEqual(result, (1, 0))
        self.assertEqual(api.search_texts, ["Obra X"])
        self.assertIn("obra x", by_name)
        self.assertNotIn("obra y", by_name)
        self.assertIn("e1", catalog)
        self.assertEqual(state["search_used"][today], 1)
        self.assertEqual(state["title_search_tried"], {"obra x": "e1"})

        dates_by_event: dict = {}
        linked = scrape._link_sessions_by_name(
            sessions,
            dates_by_event,
            by_name,
            state.get("daily_cache"),
            today,
        )

        self.assertEqual(linked, 3)
        self.assertEqual([s.get("event_id") for s in sessions], ["e1"] * 3 + [None])
        self.assertEqual(sessions[0]["venue"], "Sala X")
        self.assertEqual(sessions[0]["price_max"], 20)
        self.assertEqual(
            {fs[:10] for fs in dates_by_event["e1"]},
            set(days),
        )

    def test_flujo_optimizado_no_pide_calendario_diario(self):
        today = scrape._today_madrid().isoformat()
        days = [_day(1), _day(2), _day(3)]
        sessions = [
            _session("s1", "Obra X", days[0]),
            _session("s2", "Obra X", days[1]),
            _session("s3", "Obra X", days[2]),
        ]
        state: dict = {}
        api = SearchAPI({"Obra X": [_event("e1", "Obra X")]})

        result, catalog, by_name, _err = self._run_search(
            api, sessions, state, min_dates=2
        )
        self.assertEqual(result, (1, 0))
        dates_by_event: dict = {}
        linked = scrape._link_sessions_by_name(
            sessions,
            dates_by_event,
            by_name,
            state.get("daily_cache"),
            today,
        )
        self.assertEqual(linked, 3)

        daily_linked = scrape._resolve_unlinked_by_day(
            api,
            sessions,
            dates_by_event,
            catalog,
            state,
            today,
            False,
            excluded=set(),
            by_name=by_name,
        )

        self.assertEqual(daily_linked, 0)
        self.assertEqual(api.api_calls, [])

    def test_daily_cache_resuelta_no_cuenta_para_busqueda_ni_pide_calendario(self):
        today = scrape._today_madrid().isoformat()
        days = [_day(1), _day(2)]
        sessions = [
            _session("s1", "Obra X", days[0]),
            _session("s2", "Obra X", days[1]),
        ]
        state = {
            "daily_cache": {
                days[0]: {"s1": _daily_item("s1", "e1", "Obra X", days[0])},
                days[1]: {"s2": _daily_item("s2", "e1", "Obra X", days[1])},
            }
        }
        api = SearchAPI({"Obra X": [_event("e1", "Obra X")]})

        result, catalog, by_name, _err = self._run_search(
            api, sessions, state, min_dates=2
        )

        self.assertEqual(result, (0, 0))
        self.assertEqual(api.search_texts, [])
        dates_by_event: dict = {}
        linked = scrape._resolve_unlinked_by_day(
            api,
            sessions,
            dates_by_event,
            catalog,
            state,
            today,
            False,
            excluded=set(),
            by_name=by_name,
        )

        self.assertEqual(linked, 2)
        self.assertEqual(api.api_calls, [])
        self.assertEqual([s.get("event_id") for s in sessions], ["e1", "e1"])
        self.assertEqual(
            {fs[:10] for fs in dates_by_event["e1"]},
            set(days),
        )

    def test_solo_una_fecha_pendiente_no_busca_y_pide_solo_ese_dia(self):
        today = scrape._today_madrid().isoformat()
        cached_day, missing_day = _day(1), _day(2)
        # La fecha sin caché va primero: si la cacheada se procesara antes,
        # la propagación exacta del título enlazaría la otra sin pedir nada.
        sessions = [
            _session("s2", "Obra X", missing_day),
            _session("s1", "Obra X", cached_day),
        ]
        state = {
            "daily_cache": {
                cached_day: {
                    "s1": _daily_item("s1", "e1", "Obra X", cached_day),
                },
            }
        }
        api = SearchAPI(
            {"Obra X": [_event("e1", "Obra X")]},
            {
                _calendar_path(missing_day): {
                    "items": [
                        _daily_item("s2", "e1", "Obra X", missing_day),
                    ],
                },
            },
        )

        result, catalog, by_name, _err = self._run_search(
            api, sessions, state, min_dates=2
        )

        self.assertEqual(result, (0, 0))
        self.assertEqual(api.search_texts, [])
        dates_by_event: dict = {}
        linked = scrape._resolve_unlinked_by_day(
            api,
            sessions,
            dates_by_event,
            catalog,
            state,
            today,
            False,
            excluded=set(),
            by_name=by_name,
        )

        self.assertEqual(linked, 2)
        self.assertEqual(api.api_calls, [_calendar_path(missing_day)])
        self.assertEqual([s.get("event_id") for s in sessions], ["e1", "e1"])
        self.assertEqual(
            {fs[:10] for fs in dates_by_event["e1"]},
            {cached_day, missing_day},
        )

    def test_mismo_titulo_en_la_misma_fecha_no_cuenta_dos_veces(self):
        day = _day(1)
        sessions = [
            _session("s1", "Obra X", day),
            _session("s2", "Obra X", day),
        ]
        state: dict = {}
        api = SearchAPI({"Obra X": [_event("e1", "Obra X")]})

        result, _catalog, by_name, _err = self._run_search(
            api, sessions, state, min_dates=2
        )

        self.assertEqual(result, (0, 0))
        self.assertEqual(api.search_texts, [])
        self.assertEqual(by_name, {})
        self.assertEqual(state["title_search_tried"], {})

    def test_una_fecha_futura_y_otra_pasada_no_cuenta(self):
        sessions = [
            _session("s1", "Obra X", _day(1)),
            _session("s2", "Obra X", _day(-1)),
        ]
        state: dict = {}
        api = SearchAPI({"Obra X": [_event("e1", "Obra X")]})

        result, _catalog, by_name, _err = self._run_search(
            api, sessions, state, min_dates=2
        )

        self.assertEqual(result, (0, 0))
        self.assertEqual(api.search_texts, [])
        self.assertEqual(by_name, {})
        self.assertEqual(state["title_search_tried"], {})

    def test_min_dates_uno_conserva_busqueda_de_una_sola_fecha(self):
        day = _day(1)
        sessions = [_session("s1", "Obra Sola", day)]
        state: dict = {}
        api = SearchAPI({"Obra Sola": [_event("e1", "Obra Sola")]})

        result, _catalog, by_name, _err = self._run_search(
            api, sessions, state, min_dates=1
        )

        self.assertEqual(result, (1, 0))
        self.assertEqual(api.search_texts, ["Obra Sola"])
        self.assertIn("obra sola", by_name)
        self.assertEqual(state["title_search_tried"], {"obra sola": "e1"})

    def test_presupuesto_uno_solo_permite_una_busqueda_multi_fecha(self):
        today = scrape._today_madrid().isoformat()
        sessions = [
            _session("s1", "Obra X", _day(1)),
            _session("s2", "Obra X", _day(2)),
            _session("s3", "Obra X", _day(3)),
            _session("s4", "Obra Y", _day(1)),
            _session("s5", "Obra Y", _day(2)),
        ]
        state: dict = {}
        api = SearchAPI({"Obra X": [_event("e1", "Obra X")]})

        with patch.object(scrape, "SEARCH_BUDGET_DAY", 1):
            result, _catalog, by_name, _err = self._run_search(
                api, sessions, state, min_dates=2
            )

        self.assertEqual(result, (1, 0))
        self.assertEqual(api.search_texts, ["Obra X"])
        self.assertEqual(state["search_used"][today], 1)
        self.assertIn("obra x", by_name)
        self.assertNotIn("obra y", by_name)
        self.assertEqual(state["title_search_tried"], {"obra x": "e1"})


class LinkSessionsByNameTests(unittest.TestCase):
    def test_no_pisa_event_id_y_normaliza_conflictos_de_daily_cache(self):
        today = scrape._today_madrid().isoformat()
        day1, day2, day3, day4, day5 = (
            _day(1),
            _day(2),
            _day(3),
            _day(4),
            _day(5),
        )
        sessions = [
            _session("s1", "Obra", day1, event_id="e9"),
            _session("s2", "Obra", day2),
            _session("s3", "Obra", day3),
            _session("s4", "Otra", day4),
            _session("s5", "Otra", day5),
        ]
        sessions[0]["venue"] = "Sala 9"
        sessions[0]["price_max"] = 99
        by_name = {
            "obra": {"event_id": "e1", "name": "Obra", "venue": "Sala X"},
            "otra": {"event_id": "456", "name": "Otra", "venue": "Sala Y"},
        }
        daily_cache = {
            day2: {"s2": {"eventId": "e2"}},
            day4: {"s4": {"eventId": 123}},
            day5: {"s5": {"eventId": 456}},
        }
        dates_by_event: dict = {}

        linked = scrape._link_sessions_by_name(
            sessions, dates_by_event, by_name, daily_cache, today
        )

        self.assertEqual(linked, 2)
        self.assertEqual(sessions[0]["event_id"], "e9")
        self.assertEqual(sessions[0]["venue"], "Sala 9")
        self.assertEqual(sessions[0]["price_max"], 99)
        self.assertNotIn("event_id", sessions[1])
        self.assertEqual(sessions[2]["event_id"], "e1")
        self.assertNotIn("event_id", sessions[3])
        self.assertEqual(sessions[4]["event_id"], "456")
        self.assertEqual(
            {fs[:10] for fs in dates_by_event.get("e1", [])},
            {day3},
        )
        self.assertEqual(
            {fs[:10] for fs in dates_by_event.get("456", [])},
            {day5},
        )
        self.assertNotIn("e9", dates_by_event)


class DailyFlowAPI:
    """API falsa para cmd_pass: catálogo, calendario y búsqueda."""

    def __init__(self, listing: list[dict], calendars: dict, results: dict) -> None:
        self.listing = listing
        self.calendars = calendars
        self.results = results
        self.search_texts: list[str] = []

    def events_page(self, page: int = 1, per_page: int = 500) -> dict:
        return {"items": self.listing if page == 1 else [], "total": 1}

    def month_calendar(self, year: int, month: int) -> dict:
        return {"items": self.calendars.get((year, month), [])}

    def search(self, text: str = "", per_page: int = 50) -> list[dict]:
        self.search_texts.append(text)
        return self.results.get(text, [])

    def api_get(self, path: str):
        raise AssertionError(f"calendario diario inesperado: {path}")


class DailyDirectedSearchTests(unittest.TestCase):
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

    def _write_state(self) -> None:
        state = {
            "seen": {
                "e0": {
                    "title": "Obra vista",
                    "price": 10,
                    "first_seen": "2026-10-01",
                    "last_seen": "2026-10-14",
                    "dates": [],
                }
            },
            "search_events": {},
            "title_search_tried": {},
            "search_used": {},
            "catalog_full_seen": True,
        }
        self.state_file.write_text(json.dumps(state), encoding="utf-8")

    def test_cmd_pass_anade_a_novedad_el_evento_de_la_busqueda_dirigida(self):
        self._write_state()
        start = "2026-10-20T18:00:00Z"
        sessions = [
            {"id": "s1", "eventName": "Obra X", "startAt": start},
            {
                "id": "s2",
                "eventName": "Obra X",
                "startAt": "2026-10-21T18:00:00Z",
            },
            {
                "id": "s3",
                "eventName": "Obra X",
                "startAt": "2026-10-22T18:00:00Z",
            },
        ]
        api = DailyFlowAPI(
            [_event("e0", "Obra vista")],
            {(2026, 10): sessions, (2026, 11): []},
            {"Obra X": [_event("e1", "Obra X")]},
        )

        err = io.StringIO()
        with (
            patch.object(scrape, "_today_madrid", return_value=TODAY),
            patch.object(scrape, "_now_madrid_hm", return_value=NOW_HM),
            contextlib.redirect_stderr(err),
        ):
            rc = scrape.cmd_pass(api, dry_run=False)

        self.assertEqual(rc, 0)
        self.assertEqual(api.search_texts, ["Obra X"])
        queue = json.loads(self.queue_file.read_text(encoding="utf-8"))
        self.assertEqual(len(queue), 1)
        self.assertEqual(queue[0]["title"], "Obra X")
        self.assertEqual(queue[0]["url"], "https://www.abonoteatro.com/evento/e1")
        self.assertEqual(len(queue[0]["dates"]), 3)
        self.assertIn("búsqueda dirigida multi-fecha: 3 funciones enlazadas", err.getvalue())


if __name__ == "__main__":
    unittest.main()
