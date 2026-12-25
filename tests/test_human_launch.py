from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import human  # noqa: E402


class FakeContext:
    async def add_init_script(self, script):
        return None

    async def grant_permissions(self, permissions):
        return None


class FakeChromium:
    def __init__(self, failures=None):
        self.failures = failures or {}
        self.calls = []

    async def launch_persistent_context(self, **kwargs):
        self.calls.append(kwargs)
        channel = kwargs.get("channel")
        failure = self.failures.get(channel)
        if failure:
            raise RuntimeError(failure)
        return FakeContext()


class FakePlaywright:
    def __init__(self, chromium):
        self.chromium = chromium


class LaunchHumanBrowserTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self._old_warn = human._warn_ua_drift
        human._warn_ua_drift = lambda ua: None
        self.addCleanup(setattr, human, "_warn_ua_drift", self._old_warn)

    def _launch(self, chromium, channel="chrome"):
        async def run():
            with patch.dict(os.environ, {"ABONO_BROWSER_CHANNEL": channel}):
                return await human.launch_human_browser(
                    FakePlaywright(chromium),
                    headless=True,
                    profile_dir=self.tmp.name,
                )

        return asyncio.run(run())

    def test_chrome_missing_falls_back_to_full_chromium(self):
        chromium = FakeChromium(
            {
                "chrome": "Chromium distribution 'chrome' is not found at ...",
            }
        )
        context, channel = self._launch(chromium)
        self.assertIsInstance(context, FakeContext)
        self.assertEqual(channel, "chromium")
        self.assertEqual(
            [c.get("channel") for c in chromium.calls], ["chrome", "chromium"]
        )

    def test_chromium_missing_falls_back_to_headless_shell(self):
        chromium = FakeChromium(
            {
                "chrome": "Chromium distribution 'chrome' is not found at ...",
                "chromium": "Executable doesn't exist at .../chrome-linux/chrome",
            }
        )
        context, channel = self._launch(chromium)
        self.assertIsInstance(context, FakeContext)
        self.assertIsNone(channel)
        self.assertEqual(
            [c.get("channel") for c in chromium.calls], ["chrome", "chromium", None]
        )

    def test_all_browsers_missing_raises(self):
        chromium = FakeChromium(
            {
                "chrome": "Chromium distribution 'chrome' is not found at ...",
                "chromium": "Executable doesn't exist at .../chrome-linux/chrome",
                None: "Executable doesn't exist at .../headless_shell",
            }
        )
        with self.assertRaises(RuntimeError):
            self._launch(chromium)

    def test_forced_chromium_does_not_try_chrome(self):
        chromium = FakeChromium()
        context, channel = self._launch(chromium, channel="chromium")
        self.assertIsInstance(context, FakeContext)
        self.assertEqual(channel, "chromium")
        self.assertEqual([c.get("channel") for c in chromium.calls], ["chromium"])

    def test_sandbox_error_retries_with_no_sandbox(self):
        class SandboxChromium(FakeChromium):
            async def launch_persistent_context(self, **kwargs):
                self.calls.append(kwargs)
                if (
                    kwargs.get("channel") == "chrome"
                    and "--no-sandbox" not in kwargs["args"]
                ):
                    raise RuntimeError("sandbox blocked by zygote")
                return FakeContext()

        chromium = SandboxChromium()
        context, channel = self._launch(chromium)
        self.assertIsInstance(context, FakeContext)
        self.assertEqual(channel, "chrome")
        self.assertEqual(len(chromium.calls), 2)
        self.assertIn("--no-sandbox", chromium.calls[1]["args"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
