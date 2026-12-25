from __future__ import annotations

import base64
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import api_client  # noqa: E402


class TokenCacheTests(unittest.TestCase):
    def _make_token(self) -> str:
        payload = {"exp": int(time.time()) + 3600, "userMarketId": "mkt"}
        body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
        return f"header.{body}.sig"

    def test_token_cache_valido_evita_refresh(self):
        d = tempfile.mkdtemp()
        cache = Path(d) / "access_token.json"
        cache.write_text(
            json.dumps({"accessToken": self._make_token(), "userMarketId": "mkt"}),
            encoding="utf-8",
        )
        storage = Path(d) / "storage_state.json"
        storage.write_text(json.dumps({"cookies": []}), encoding="utf-8")

        with (
            mock.patch.object(api_client, "ACCESS_TOKEN_CACHE_FILE", cache),
            mock.patch.object(api_client, "token_expired", lambda t: False),
        ):
            api = api_client.AbonoAPI(str(storage))
            self.assertTrue(api._token_from_cache)
            self.assertTrue(api._api_headers is not None)
            self.assertEqual(
                api._api_headers["Authorization"], f"Bearer {json.loads(cache.read_text())['accessToken']}"
            )

    def test_token_cache_caducado_no_se_usa(self):
        d = tempfile.mkdtemp()
        cache = Path(d) / "access_token.json"
        cache.write_text(
            json.dumps({"accessToken": "bad", "userMarketId": "mkt"}),
            encoding="utf-8",
        )
        storage = Path(d) / "storage_state.json"
        storage.write_text(json.dumps({"cookies": []}), encoding="utf-8")

        with (
            mock.patch.object(api_client, "ACCESS_TOKEN_CACHE_FILE", cache),
            mock.patch.object(api_client, "token_expired", lambda t: True),
        ):
            api = api_client.AbonoAPI(str(storage))
            self.assertFalse(api._token_from_cache)
            self.assertIsNone(api._api_headers)


if __name__ == "__main__":
    unittest.main()
