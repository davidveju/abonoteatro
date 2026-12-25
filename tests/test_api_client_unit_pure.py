from __future__ import annotations

import base64
import json
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import api_client  # noqa: E402


class ApiClientPureUnitTests(unittest.TestCase):
    def test_token_expired_rejects_non_jwt(self):
        self.assertFalse(api_client.token_expired("not-a-jwt"))
        self.assertFalse(api_client.token_expired(""))
        self.assertFalse(api_client.token_expired("a.b"))  # only 2 parts

    def test_token_expired_handles_bad_payload(self):
        self.assertFalse(api_client.token_expired("a.bad!!!.c"))
        self.assertFalse(api_client.token_expired("a.{}.c"))

    def test_token_expired_no_exp_or_bad_exp(self):
        payload = (
            base64.urlsafe_b64encode(json.dumps({"x": 1}).encode()).decode().rstrip("=")
        )
        token = f"a.{payload}.c"
        self.assertFalse(api_client.token_expired(token))
        payload2 = (
            base64.urlsafe_b64encode(json.dumps({"exp": True}).encode())
            .decode()
            .rstrip("=")
        )
        token2 = f"a.{payload2}.c"
        self.assertFalse(api_client.token_expired(token2))

    def test_token_expired_expired_and_valid(self):
        payload = (
            base64.urlsafe_b64encode(
                json.dumps({"exp": int(time.time()) - 3600}).encode()
            )
            .decode()
            .rstrip("=")
        )
        token = f"a.{payload}.c"
        self.assertTrue(api_client.token_expired(token))
        payload2 = (
            base64.urlsafe_b64encode(
                json.dumps({"exp": int(time.time()) + 3600}).encode()
            )
            .decode()
            .rstrip("=")
        )
        token2 = f"a.{payload2}.c"
        self.assertFalse(api_client.token_expired(token2))

    def test_blocked_session_payload_detects_keywords(self):
        sess = {"error": "cloudflare challenge"}
        r = api_client._blocked_session_payload(sess)
        self.assertIsInstance(r, api_client.BlockedError)

    def test_blocked_session_payload_ignores_user(self):
        sess = {"user": {"email": "cloudflare@test.com"}, "data": {}}
        r = api_client._blocked_session_payload(sess)
        self.assertIsNone(r)

    def test_blocked_session_payload_none_for_clean(self):
        sess = {"accessToken": None, "user": {"name": "x"}}
        r = api_client._blocked_session_payload(sess)
        self.assertIsNone(r)

    def test_apply_cookie_records(self):
        calls = []

        class D:
            def __init__(self):
                self.cookies = self

            def set(self, *a, **kw):
                calls.append((a, kw))

        dd = D()
        api_client.apply_cookie_records(dd, [{"name": "x", "value": "y"}])
        self.assertEqual(calls[0], (("x", "y"), {"path": "/"}))
        calls.clear()
        api_client.apply_cookie_records(
            dd,
            [
                {"name": "a", "value": "1"},
                {
                    "name": "b",
                    "value": "2",
                    "domain": ".abonoteatro.com",
                    "secure": True,
                    "path": "/",
                },
            ],
        )
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1][1].get("domain"), ".abonoteatro.com")
        self.assertTrue(calls[1][1].get("secure"))
        self.assertEqual(calls[1][1].get("path"), "/")

    def test_events_page_returns_total_when_present(self):
        class Resp:
            status_code = 200

            @staticmethod
            def json():
                return {"items": [{"id": "e1"}], "totalItems": 501}

        api = api_client.AbonoAPI.__new__(api_client.AbonoAPI)
        api.api_get = lambda *a, **k: Resp()
        page = api.events_page(1, 500)
        self.assertEqual(page["total"], 501)

    def test_events_page_total_absent_is_none(self):
        class Resp:
            status_code = 200

            @staticmethod
            def json():
                return {"items": [{"id": "e1"}]}

        api = api_client.AbonoAPI.__new__(api_client.AbonoAPI)
        api.api_get = lambda *a, **k: Resp()
        page = api.events_page(1, 500)
        self.assertIsNone(page["total"])

    def test_events_page_1000_usa_items_per_page_y_total_null(self):
        paths = []

        class Resp:
            status_code = 200

            @staticmethod
            def json():
                return {
                    "currentPage": 1,
                    "items": [{"id": "e1"}],
                    "lastPage": None,
                    "pageItems": 1,
                    "totalItems": None,
                }

        def fake_get(path):
            paths.append(path)
            return Resp()

        api = api_client.AbonoAPI.__new__(api_client.AbonoAPI)
        api.api_get = fake_get
        page = api.events_page(1, per_page=1000)
        self.assertEqual(paths, ["web/events?page=1&itemsPerPage=1000"])
        self.assertIsNone(page["total"])
