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


class DailyResponse:
    status_code = 200

    def __init__(self, payload: dict) -> None:
        self._payload = payload

    def json(self) -> dict:
        return self._payload


class DailyPassBudgetTests(unittest.TestCase):
    @staticmethod
    def _today() -> str:
        return scrape._today_madrid().isoformat()

    @staticmethod
    def _days() -> list[str]:
        base = scrape._today_madrid()
        return [(base + timedelta(days=i)).isoformat() for i in (1, 2, 3)]

    @staticmethod
    def _session(day: str, sid: str = "s1") -> dict:
        return {
            "title": "Obra",
            "session_id": sid,
            "date": day,
            "start": f"{day}T18:00:00Z",
        }

    def _payload(self, day: str) -> dict:
        return {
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

    def test_tope_por_pase_no_hace_mas_de_n_requests(self):
        days = self._days()
        today = self._today()
        state = {"daily_cache": {}}

        class DailyAPI:
            def __init__(self) -> None:
                self.calls = []

            def api_get(self, path: str) -> DailyResponse:
                self.calls.append(path)
                for day in days:
                    y, m, d = day.split("-")
                    if path == f"web/events_sessions_individuals/calendar/{y}/{m}/{d}":
                        return DailyResponse(self._payload(day) if False else None)
                return None

        # Simpler: use fixed payload per day by building inside api_get.
        class DailyAPI2:
            def __init__(self) -> None:
                self.calls = []

            def api_get(self, path: str) -> DailyResponse:
                self.calls.append(path)
                for day in days:
                    y, m, d = day.split("-")
                    if path == f"web/events_sessions_individuals/calendar/{y}/{m}/{d}":
                        return DailyResponse(
                            {
                                "items": [
                                    {
                                        "id": "s1",
                                        "eventId": "e1",
                                        "eventName": "Obra",
                                        "enclosureName": "Sala",
                                        "priceMaxTicket": 10,
                                        "photos": [],
                                        "startAt": f"{day}T18:00:00Z",
                                    }
                                ]
                            }
                        )
                raise AssertionError(f"request inesperada: {path}")

        api = DailyAPI2()
        sessions = []
        for i, d in enumerate(days):
            sess = self._session(d)
            sess["title"] = f"Obra distinta {i}"
            sessions.append(sess)
        dates_by_event: dict = {}
        catalog = {}
        err = io.StringIO()
        with (
            patch.object(scrape, "DAILY_ENRICH_BUDGET_DAY", 100),
            patch.object(scrape, "DAILY_ENRICH_BUDGET_PASS", 1),
            patch.object(scrape, "save_state"),
            contextlib.redirect_stderr(err),
        ):
            scrape._resolve_unlinked_by_day(
                api,
                sessions,
                dates_by_event,
                catalog,
                state,
                today,
                False,
            )
        self.assertEqual(len(api.calls), 1)
        self.assertEqual(state["daily_used"][today], 1)
        self.assertIn("tope por pase de enriquecimiento", err.getvalue())
        self.assertIn("2 fecha(s) sin resolver", err.getvalue())

    def test_pase_siguiente_reanuda_backlog(self):
        days = self._days()
        today = self._today()
        # Cache solo la primera fecha -> debe pedir la segunda (pase 2).
        state = {
            "daily_cache": {
                days[0]: {
                    "s1": {
                        "eventId": "e1",
                        "eventName": "Obra",
                        "enclosureName": "Sala",
                        "priceMaxTicket": 10,
                        "photos": [],
                        "startAt": f"{days[0]}T18:00:00Z",
                    }
                }
            },
            "daily_used": {today: 1},
        }
        catalog = {
            "e1": {
                "event_id": "e1",
                "name": "Obra",
                "venue": "Sala",
                "price_max": 10,
            }
        }

        class DailyAPI:
            def __init__(self) -> None:
                self.calls = []

            def api_get(self, path: str) -> DailyResponse:
                self.calls.append(path)
                y, m, d = days[1].split("-")
                if path == f"web/events_sessions_individuals/calendar/{y}/{m}/{d}":
                    return DailyResponse(
                        {
                            "items": [
                                {
                                    "id": "s1",
                                    "eventId": "e1",
                                    "eventName": "Obra",
                                    "enclosureName": "Sala",
                                    "priceMaxTicket": 10,
                                    "photos": [],
                                    "startAt": f"{days[1]}T18:00:00Z",
                                }
                            ]
                        }
                    )
                raise AssertionError(f"request inesperada: {path}")

        api = DailyAPI()
        sessions = [self._session(days[1], "s1")]
        # Primera fecha ya enlazada via cache antes del pase (simulada):
        sessions0 = self._session(days[0], "s1")
        sessions0["event_id"] = "e1"
        all_sessions = [sessions0] + sessions
        dates_by_event: dict = {}
        with (
            patch.object(scrape, "DAILY_ENRICH_BUDGET_DAY", 100),
            patch.object(scrape, "DAILY_ENRICH_BUDGET_PASS", 20),
            patch.object(scrape, "save_state"),
        ):
            scrape._resolve_unlinked_by_day(
                api,
                all_sessions,
                dates_by_event,
                catalog,
                state,
                today,
                False,
            )
        self.assertEqual(len(api.calls), 1)
        self.assertEqual(state["daily_used"][today], 2)


if __name__ == "__main__":
    unittest.main()
