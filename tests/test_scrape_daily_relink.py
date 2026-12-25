from __future__ import annotations

import sys
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import scrape  # noqa: E402


class DailyResponse:
    status_code = 200

    def __init__(self, payload: dict) -> None:
        self._payload = payload

    def json(self) -> dict:
        return self._payload


class DailyAPI:
    """API falsa: devuelve el payload del día pedido y registra las rutas."""

    def __init__(self, payloads: dict[str, dict], before_response=None) -> None:
        self.payloads = payloads
        self.before_response = before_response
        self.calls: list[str] = []

    def api_get(self, path: str) -> DailyResponse:
        self.calls.append(path)
        for day, payload in self.payloads.items():
            y, m, d = day.split("-")
            if path == f"web/events_sessions_individuals/calendar/{y}/{m}/{d}":
                if self.before_response is not None:
                    self.before_response(day)
                return DailyResponse(payload)
        raise AssertionError(f"request inesperada: {path}")


class DailyRelinkTests(unittest.TestCase):
    @staticmethod
    def _day(offset: int) -> str:
        return (scrape._today_madrid() + timedelta(days=offset)).isoformat()

    @staticmethod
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

    @staticmethod
    def _item(sid: str, eid: str, name: str, day: str) -> dict:
        return {
            "id": sid,
            "eventId": eid,
            "eventName": name,
            "enclosureName": "Sala",
            "priceMaxTicket": 10,
            "photos": [],
            "startAt": f"{day}T18:00:00Z",
        }

    def _run(
        self,
        api,
        sessions,
        dates_by_event,
        catalog,
        state,
        today,
        excluded=None,
        by_name=None,
    ):
        with (
            patch.object(scrape, "DAILY_ENRICH_BUDGET_DAY", 5),
            patch.object(scrape, "save_state"),
        ):
            return scrape._resolve_unlinked_by_day(
                api,
                sessions,
                dates_by_event,
                catalog,
                state,
                today,
                False,
                excluded=excluded,
                by_name=by_name,
            )

    def test_mismo_titulo_en_dos_fechas_solo_pide_un_dia(self):
        day1 = self._day(1)
        day2 = self._day(2)
        today = scrape._today_madrid().isoformat()
        sessions = [
            self._session("s1", "Obra", day1),
            self._session("s2", "Obra", day2),
        ]
        api = DailyAPI(
            {
                day1: {
                    "items": [self._item("s1", "e1", "Obra", day1)],
                },
                day2: {
                    "items": [self._item("s2", "e1", "Obra", day2)],
                },
            }
        )
        state = {"daily_cache": {}}
        dates_by_event: dict = {}
        catalog: dict = {}
        linked = self._run(api, sessions, dates_by_event, catalog, state, today)

        y, m, d = day1.split("-")
        self.assertEqual(
            api.calls,
            [f"web/events_sessions_individuals/calendar/{y}/{m}/{d}"],
        )
        self.assertEqual(linked, 2)
        self.assertEqual([s.get("event_id") for s in sessions], ["e1", "e1"])
        self.assertEqual(
            {fs[:10] for fs in dates_by_event["e1"]}, {day1, day2}
        )
        self.assertEqual(state["daily_used"][today], 1)

    def test_titulo_ambiguo_no_se_propaga_a_otra_fecha(self):
        day1 = self._day(1)
        day2 = self._day(2)
        day3 = self._day(3)
        today = scrape._today_madrid().isoformat()
        sessions = [
            self._session("s1", "Obra", day1),
            self._session("s2", "Obra", day1),
            self._session("s3", "Obra", day2),
            self._session("s4", "Obra", day3),
        ]
        api = DailyAPI(
            {
                day1: {
                    "items": [
                        self._item("s1", "e1", "Obra", day1),
                        self._item("s2", "e2", "Obra", day1),
                    ],
                },
                day2: {
                    "items": [self._item("s3", "e3", "Obra", day2)],
                },
                day3: {"items": []},
            }
        )
        state = {"daily_cache": {}}
        dates_by_event: dict = {}
        catalog: dict = {}
        linked = self._run(api, sessions, dates_by_event, catalog, state, today)

        self.assertEqual(len(api.calls), 3)
        self.assertEqual(linked, 3)
        self.assertEqual(sessions[0]["event_id"], "e1")
        self.assertEqual(sessions[1]["event_id"], "e2")
        self.assertEqual(sessions[2]["event_id"], "e3")
        self.assertIsNone(sessions[3].get("event_id"))
        self.assertNotIn(day2, dates_by_event.get("e1", []))
        self.assertNotIn(day2, dates_by_event.get("e2", []))
        self.assertNotIn(day3, dates_by_event.get("e3", []))

    def test_fecha_ya_enlazada_por_propagacion_no_pide_calendario(self):
        day1 = self._day(1)
        day2 = self._day(2)
        today = scrape._today_madrid().isoformat()
        sessions = [
            self._session("s1", "Obra", day1),
            self._session("s2", "Obra", day2),
        ]
        state = {
            "daily_cache": {
                day1: {
                    "s1": self._item("s1", "e1", "Obra", day1),
                },
            },
        }
        api = DailyAPI({})
        dates_by_event: dict = {}
        catalog: dict = {}
        linked = self._run(api, sessions, dates_by_event, catalog, state, today)

        self.assertEqual(api.calls, [])
        self.assertEqual(linked, 2)
        self.assertEqual([s.get("event_id") for s in sessions], ["e1", "e1"])
        self.assertEqual(state["daily_used"], {})
        self.assertNotIn(day2, state["daily_cache"])

    def test_no_sobrescribe_event_id_existente(self):
        day1 = self._day(1)
        day2 = self._day(2)
        today = scrape._today_madrid().isoformat()
        sessions = [
            self._session("s1", "Obra", day1),
            self._session("s2", "Obra", day2, event_id="e9"),
        ]
        sessions[1]["venue"] = "Sala 9"
        sessions[1]["price_max"] = 99
        api = DailyAPI(
            {
                day1: {
                    "items": [self._item("s1", "e1", "Obra", day1)],
                },
            }
        )
        state = {"daily_cache": {}}
        dates_by_event: dict = {}
        catalog: dict = {}
        linked = self._run(api, sessions, dates_by_event, catalog, state, today)

        self.assertEqual(len(api.calls), 1)
        self.assertEqual(linked, 1)
        self.assertEqual(sessions[0]["event_id"], "e1")
        self.assertEqual(sessions[1]["event_id"], "e9")
        self.assertEqual(sessions[1]["venue"], "Sala 9")
        self.assertEqual(sessions[1]["price_max"], 99)


    def test_titulo_excluido_no_se_propaga(self):
        day1 = self._day(1)
        day2 = self._day(2)
        today = scrape._today_madrid().isoformat()
        sessions = [
            self._session("s1", "Obra", day1),
            self._session("s2", "Obra", day2),
        ]
        api = DailyAPI(
            {
                day1: {
                    "items": [self._item("s1", "e1", "Obra", day1)],
                },
                day2: {"items": []},
            }
        )
        state = {"daily_cache": {}}
        dates_by_event: dict = {}
        catalog: dict = {}
        linked = self._run(
            api,
            sessions,
            dates_by_event,
            catalog,
            state,
            today,
            excluded={"obra"},
        )

        self.assertEqual(len(api.calls), 2)
        self.assertEqual(linked, 1)
        self.assertEqual(sessions[0]["event_id"], "e1")
        self.assertIsNone(sessions[1].get("event_id"))
        self.assertNotIn(day2, dates_by_event.get("e1", []))

    def test_homonimo_posterior_revierte_propagacion(self):
        day1 = self._day(1)
        day2 = self._day(2)
        day3 = self._day(3)
        today = scrape._today_madrid().isoformat()
        sessions = [
            self._session("s1", "Obra", day1),
            self._session("s2", "Obra", day2),
            self._session("s3", "Obra", day3),
        ]
        api = DailyAPI(
            {
                day1: {
                    "items": [self._item("s1", "e1", "Obra", day1)],
                },
                day3: {"items": []},
            }
        )
        state = {
            "daily_cache": {
                # El día 2 ya sabe que su función es e2: no se debe pisar
                # con la propagación de e1 y debe descubrir la ambigüedad.
                day2: {
                    "s2": self._item("s2", "e2", "Obra", day2),
                },
            },
        }
        dates_by_event: dict = {}
        catalog: dict = {}
        linked = self._run(api, sessions, dates_by_event, catalog, state, today)

        self.assertEqual(len(api.calls), 2)
        self.assertEqual(linked, 2)
        self.assertEqual(sessions[0]["event_id"], "e1")
        self.assertEqual(sessions[1]["event_id"], "e2")
        self.assertIsNone(sessions[2].get("event_id"))
        self.assertEqual(
            {fs[:10] for fs in dates_by_event.get("e1", [])}, {day1}
        )
        self.assertEqual(
            {fs[:10] for fs in dates_by_event.get("e2", [])}, {day2}
        )
        self.assertNotIn(day3, dates_by_event.get("e1", []))
        self.assertNotIn(day3, dates_by_event.get("e2", []))

    def test_by_name_distinto_bloquea_y_revierte(self):
        day1 = self._day(1)
        day2 = self._day(2)
        day3 = self._day(3)
        today = scrape._today_madrid().isoformat()
        sessions = [
            self._session("s1", "Obra", day1),
            # Título de sesión distinto para que el día 2 se procese; el
            # eventName diario sí coincide con la clave "obra".
            self._session("s2", "Obra especial", day2),
            self._session("s3", "Obra", day3),
        ]
        by_name = {"obra": {"event_id": "e1", "name": "Obra"}}

        def _switch_by_name(day: str) -> None:
            if day == day2:
                by_name["obra"] = {"event_id": "e2", "name": "Obra"}

        api = DailyAPI(
            {
                day1: {
                    "items": [self._item("s1", "e1", "Obra", day1)],
                },
                day2: {
                    "items": [self._item("s2", "e1", "Obra", day2)],
                },
                day3: {"items": []},
            },
            before_response=_switch_by_name,
        )
        state = {"daily_cache": {}}
        dates_by_event: dict = {}
        catalog: dict = {}
        linked = self._run(
            api,
            sessions,
            dates_by_event,
            catalog,
            state,
            today,
            by_name=by_name,
        )

        self.assertEqual(len(api.calls), 3)
        self.assertEqual(linked, 2)
        self.assertEqual(sessions[0]["event_id"], "e1")
        self.assertEqual(sessions[1]["event_id"], "e1")
        self.assertIsNone(sessions[2].get("event_id"))
        self.assertEqual(
            {fs[:10] for fs in dates_by_event.get("e1", [])}, {day1, day2}
        )
        self.assertNotIn(day3, dates_by_event.get("e1", []))
        self.assertEqual(dates_by_event.get("e2", []), [])


if __name__ == "__main__":
    unittest.main()
