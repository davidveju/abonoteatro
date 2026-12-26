from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import notify_alerts as na  # noqa: E402


class FakeResponse:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload if payload is not None else {"ok": True}
        self.text = text

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


class NotifyTelegramTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name) / "data"
        self.data.mkdir()
        self.media = self.data / "media"
        self.media.mkdir()
        self.photo = self.media / "cartel.jpg"
        self.photo.write_bytes(b"fake-jpeg")
        self.queue = self.data / "novelty_queue.json"
        self.lock = self.data / "delivery.lock"
        self._old = (na.DATA, na.QUEUE_FILE, na.DELIVERY_LOCK)
        na.DATA, na.QUEUE_FILE, na.DELIVERY_LOCK = self.data, self.queue, self.lock
        self.sent = []
        self.result = (True, "")
        self._old_send = na._send_telegram
        self._real_send = na._send_telegram

        def fake_send(text, photo, token, chat_id):
            self.sent.append((text, photo, token, chat_id))
            return self.result

        na._send_telegram = fake_send

    def tearDown(self):
        na.DATA, na.QUEUE_FILE, na.DELIVERY_LOCK = self._old
        na._send_telegram = self._old_send
        self.tmp.cleanup()

    def _event(self, title="Obra", url="https://example.test/e/1"):
        return {
            "title": title,
            "venue": "Sala X",
            "price": 20,
            "dates": ["2026-11-01"],
            "url": url,
            "photo": "media/cartel.jpg",
        }

    def test_telegram_success_sends_one_message_and_clears_queue(self):
        self.queue.write_text(json.dumps([self._event()]), encoding="utf-8")
        rc = na.main(telegram_token="tok", telegram_chat_id="123")
        self.assertEqual(rc, 0)
        self.assertFalse(self.queue.exists())
        self.assertEqual(len(self.sent), 1)
        text, photo, token, chat_id = self.sent[0]
        self.assertIn("*Obra*", text)
        self.assertEqual(photo, str(self.photo.resolve()))
        self.assertEqual(token, "tok")
        self.assertEqual(chat_id, "123")

    def test_telegram_failure_keeps_queue(self):
        self.queue.write_text(json.dumps([self._event()]), encoding="utf-8")
        self.result = (False, "telegram: HTTP 500")
        rc = na.main(telegram_token="tok", telegram_chat_id="123")
        self.assertEqual(rc, 1)
        remaining = json.loads(self.queue.read_text(encoding="utf-8"))
        self.assertEqual(len(remaining), 1)

    def test_telegram_missing_credentials_fails_without_clearing_queue(self):
        self.queue.write_text(json.dumps([self._event()]), encoding="utf-8")
        old_tok = na.os.environ.pop("TELEGRAM_BOT_TOKEN", None)
        old_abono = na.os.environ.pop("ABONO_TELEGRAM_BOT_TOKEN", None)
        old_chat = na.os.environ.pop("TELEGRAM_CHAT_ID", None)
        old_achat = na.os.environ.pop("ABONO_TELEGRAM_CHAT_ID", None)
        try:
            rc = na.main()
        finally:
            for k, v in (
                ("TELEGRAM_BOT_TOKEN", old_tok),
                ("ABONO_TELEGRAM_BOT_TOKEN", old_abono),
                ("TELEGRAM_CHAT_ID", old_chat),
                ("ABONO_TELEGRAM_CHAT_ID", old_achat),
            ):
                if v is not None:
                    na.os.environ[k] = v
        self.assertEqual(rc, 1)
        self.assertTrue(self.queue.exists())

    def test_credentials_env_fallbacks(self):
        with patch.dict(
            na.os.environ,
            {"TELEGRAM_BOT_TOKEN": "tok", "TELEGRAM_CHAT_ID": "42"},
            clear=False,
        ):
            self.assertEqual(na._telegram_credentials(), ("tok", "42"))
        with patch.dict(
            na.os.environ,
            {
                "ABONO_TELEGRAM_BOT_TOKEN": "atok",
                "ABONO_TELEGRAM_CHAT_ID": "7",
            },
            clear=False,
        ):
            self.assertEqual(
                na._telegram_credentials("explicit-tok", None),
                ("explicit-tok", "7"),
            )

    def test_send_telegram_uses_sendphoto_with_multipart(self):
        na._send_telegram = self._real_send
        calls = []

        def fake_post(url, *, data, files=None):
            calls.append((url, data, files))
            return FakeResponse(200, {"ok": True, "result": {}})

        with patch.object(na, "_telegram_post", fake_post):
            ok, err = na._send_telegram(
                "hola", str(self.photo), "TOKEN", "123"
            )
        self.assertTrue(ok, err)
        self.assertEqual(len(calls), 1)
        url, data, files = calls[0]
        self.assertTrue(url.endswith("/botTOKEN/sendPhoto"))
        self.assertEqual(data, {"chat_id": "123", "caption": "hola", "parse_mode": "Markdown"})
        self.assertIn("photo", files)
        name, content, mime = files["photo"]
        self.assertEqual(name, "cartel.jpg")
        self.assertEqual(content, b"fake-jpeg")
        self.assertEqual(mime, "image/jpeg")

    def test_send_telegram_without_photo_uses_sendmessage(self):
        na._send_telegram = self._real_send
        calls = []

        def fake_post(url, *, data, files=None):
            calls.append((url, data, files))
            return FakeResponse(200, {"ok": True})

        with patch.object(na, "_telegram_post", fake_post):
            ok, err = na._send_telegram("hola", "", "TOKEN", "123")
        self.assertTrue(ok, err)
        url, data, files = calls[0]
        self.assertTrue(url.endswith("/botTOKEN/sendMessage"))
        self.assertEqual(data, {"chat_id": "123", "text": "hola", "parse_mode": "Markdown"})
        self.assertIsNone(files)

    def test_send_telegram_error_is_reported_and_hides_token(self):
        na._send_telegram = self._real_send

        def fake_post(url, *, data, files=None):
            return FakeResponse(400, {"ok": False, "description": "chat not found"})

        with patch.object(na, "_telegram_post", fake_post):
            ok, err = na._send_telegram("hola", "", "SECRET", "123")
        self.assertFalse(ok)
        self.assertIn("chat not found", err)
        self.assertNotIn("SECRET", err)

        def failing_post(url, *, data, files=None):
            raise RuntimeError("boom https://api.telegram.org/botSECRET/sendMessage")

        with patch.object(na, "_telegram_post", failing_post):
            ok2, err2 = na._send_telegram("hola", "", "SECRET", "123")
        self.assertFalse(ok2)
        self.assertNotIn("SECRET", err2)
        self.assertIn("***", err2)

    def test_send_telegram_without_credentials_returns_error(self):
        na._send_telegram = self._real_send
        ok, err = na._send_telegram("hola", "", "", "")
        self.assertFalse(ok)
        self.assertIn("TELEGRAM_BOT_TOKEN", err)


if __name__ == "__main__":
    unittest.main(verbosity=2)
