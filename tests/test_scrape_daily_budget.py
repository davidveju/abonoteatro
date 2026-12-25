from __future__ import annotations

import contextlib
import io
import sys
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import scrape  # noqa: E402


class NoRequestAPI:
    """Falla si el presupuesto/caché deja pasar una request inesperada."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def api_get(self, path: str):
        self.calls.append(path)
        raise AssertionError(f"no debía pedir el calendario diario: {path}")


class DailyResponse:
    status_code = 200

    def __init__(self, payload: dict) -> None:
        self._payload = payload

    def json(self) -> dict:
        return self._payload


class DailyBudgetPersistenceTests(unittest.TestCase):
    @staticmethod
    def _today() -> str:
        return scrape._today_madrid().isoformat()

    @staticmethod
    def _day() -> str:
        return (scrape._today_madrid() + timedelta(days=1)).isoformat()

    @staticmethod
    def _session(day: str) -> dict:
        return {
            "title": "Obra",
            "session_id": "s1",
            "date": day,
            "start": f"{day}T18:00:00Z",
        }

    def test_presupuesto_agotado_no_hace_requests(self):
        day = self._day()
        today = self._today()
        state = {
            "daily_used": {today: 2},
            "daily_cache": {},
        }
        api = NoRequestAPI()
        err = io.StringIO()
        with (
            patch.object(scrape, "DAILY_ENRICH_BUDGET_DAY", 2),
            contextlib.redirect_stderr(err),
        ):
            linked = scrape._resolve_unlinked_by_day(
                api,
                [self._session(day)],
                {},
                {},
                state,
                today,
                False,
            )
        self.assertEqual(linked, 0)
        self.assertEqual(api.calls, [])
        self.assertEqual(state["daily_used"][today], 2)
        self.assertIn("presupuesto diario de enriquecimiento agotado", err.getvalue())
        self.assertIn("1 fecha(s) sin resolver", err.getvalue())
        self.assertIn("mañana", err.getvalue())

    def test_cache_se_aplica_aunque_el_presupuesto_este_agotado(self):
        day = self._day()
        today = self._today()
        state = {
            "daily_used": {today: 5},
            "daily_cache": {
                day: {
                    "s1": {
                        "eventId": "e1",
                        "eventName": "Obra",
                        "enclosureName": "Sala",
                        "priceMaxTicket": 10,
                        "photos": [],
                        "startAt": f"{day}T18:00:00Z",
                    },
                },
            },
        }
        catalog = {
            "e1": {
                "event_id": "e1",
                "name": "Obra",
                "venue": "Sala",
                "price_max": 10,
            },
        }
        sessions = [self._session(day)]
        dates_by_event: dict = {}
        api = NoRequestAPI()
        with patch.object(scrape, "DAILY_ENRICH_BUDGET_DAY", 5):
            linked = scrape._resolve_unlinked_by_day(
                api,
                sessions,
                dates_by_event,
                catalog,
                state,
                today,
                False,
            )
        self.assertEqual(api.calls, [])
        self.assertEqual(linked, 1)
        self.assertEqual(sessions[0]["event_id"], "e1")
        self.assertTrue(dates_by_event["e1"])
        self.assertEqual(state["daily_used"][today], 5)

    def test_contador_se_persiste_tras_la_request(self):
        day = self._day()
        today = self._today()
        state = {"daily_cache": {}}
        payload = {
            "items": [
                {
                    "id": "s1",
                    "eventId": "e1",
                    "eventName": "Obra",
                    "enclosureName": "Sala",
                    "priceMaxTicket": 10,
                    "photos": [],
                    "startAt": f"{day}T18:00:00Z",
                },
            ],
        }

        class DailyAPI:
            def __init__(self) -> None:
                self.calls: list[str] = []

            def api_get(self, path: str) -> DailyResponse:
                self.calls.append(path)
                return DailyResponse(payload)

        api = DailyAPI()
        with (
            patch.object(scrape, "DAILY_ENRICH_BUDGET_DAY", 5),
            patch.object(scrape, "save_state") as save_state,
        ):
            linked = scrape._resolve_unlinked_by_day(
                api,
                [self._session(day)],
                {},
                {},
                state,
                today,
                False,
            )
        y, m, d = day.split("-")
        self.assertEqual(
            api.calls,
            [f"web/events_sessions_individuals/calendar/{y}/{m}/{d}"],
        )
        self.assertEqual(linked, 1)
        self.assertEqual(state["daily_used"][today], 1)
        save_state.assert_called_once_with(state, False)


if __name__ == "__main__":
    unittest.main()
