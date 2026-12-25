from __future__ import annotations

import contextlib
import io
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import scrape  # noqa: E402

TODAY = "2026-10-15"
NOW_HM = "2026-10-15 00:00"


class NoDetailAPI:
    """Falla si el presupuesto 0 deja pasar una petición de detalle."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def api_get(self, path: str):
        self.calls.append(path)
        raise AssertionError(f"no debía pedir detalle: {path}")


class DetailResponse:
    status_code = 200

    @staticmethod
    def json() -> dict:
        return {
            "eventSessionsIndividuals": [
                {"id": "s1", "startAt": "2026-10-20T18:00:00Z"},
            ],
        }


class DetailAPI:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def api_get(self, path: str) -> DetailResponse:
        self.calls.append(path)
        return DetailResponse()


class CollisionBudgetTests(unittest.TestCase):
    @staticmethod
    def _inputs() -> tuple[dict, list[dict]]:
        catalog = {
            "e1": {"event_id": "e1", "name": "Obra"},
            "e2": {"event_id": "e2", "name": "Obra"},
        }
        sessions = [
            {
                "title": "Obra",
                "session_id": "s1",
                "date": "2026-10-20",
                "start": "2026-10-20T18:00:00Z",
            },
        ]
        return catalog, sessions

    def test_default_zero_does_not_request_event_details(self):
        catalog, sessions = self._inputs()
        state: dict = {}
        api = NoDetailAPI()
        err = io.StringIO()
        with (
            patch.object(scrape, "COLLIDE_BUDGET_DAY", 0),
            patch.object(scrape, "_now_madrid_hm", return_value=NOW_HM),
            contextlib.redirect_stderr(err),
        ):
            fixed = scrape._fix_collided_names(
                api,
                catalog,
                sessions,
                {},
                set(),
                state,
                TODAY,
                False,
            )
        self.assertEqual(fixed, [])
        self.assertEqual(api.calls, [])
        self.assertEqual(state.get("collide_used", {}), {})
        self.assertIn("presupuesto de desambiguación agotado", err.getvalue())

    def test_budget_one_still_fetches_details(self):
        catalog, sessions = self._inputs()
        state: dict = {}
        dates_by_event: dict = {}
        api = DetailAPI()
        err = io.StringIO()
        with (
            patch.object(scrape, "COLLIDE_BUDGET_DAY", 1),
            patch.object(scrape, "_now_madrid_hm", return_value=NOW_HM),
            contextlib.redirect_stderr(err),
        ):
            fixed = scrape._fix_collided_names(
                api,
                catalog,
                sessions,
                dates_by_event,
                set(),
                state,
                TODAY,
                False,
            )
        self.assertEqual(
            api.calls,
            ["web/events/e1/event_sessions_individuals"],
        )
        self.assertEqual(state["collide_used"][TODAY], 1)
        self.assertEqual(fixed, ["e1"])
        self.assertTrue(dates_by_event["e1"])
