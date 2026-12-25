from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import browser_env  # noqa: E402


class BrowserEnvTests(unittest.TestCase):
    def test_default_is_local_var_ms_playwright(self):
        with patch.dict(os.environ, {"ABONO_PLAYWRIGHT_BROWSERS_PATH": ""}):
            self.assertEqual(
                browser_env.browsers_path(),
                browser_env.ROOT / "var" / "ms-playwright",
            )

    def test_absolute_override(self):
        with (
            tempfile.TemporaryDirectory() as d,
            patch.dict(os.environ, {"ABONO_PLAYWRIGHT_BROWSERS_PATH": d}),
        ):
            self.assertEqual(browser_env.browsers_path(), Path(d))

    def test_relative_override_is_relative_to_repo_root(self):
        with patch.dict(
            os.environ,
            {"ABONO_PLAYWRIGHT_BROWSERS_PATH": "var/custom-pw"},
        ):
            self.assertEqual(
                browser_env.browsers_path(),
                browser_env.ROOT / "var" / "custom-pw",
            )

    def test_configure_sets_playwright_env_and_creates_dir(self):
        with (
            tempfile.TemporaryDirectory() as d,
            patch.object(browser_env, "DEFAULT", Path(d) / "pw"),
            patch.dict(
                os.environ,
                {
                    "ABONO_PLAYWRIGHT_BROWSERS_PATH": "",
                    "PLAYWRIGHT_BROWSERS_PATH": "/some/other/store",
                },
            ),
        ):
            path = browser_env.configure()
            self.assertEqual(path, Path(d) / "pw")
            self.assertTrue(path.is_dir())
            self.assertEqual(os.environ["PLAYWRIGHT_BROWSERS_PATH"], str(path))


if __name__ == "__main__":
    unittest.main(verbosity=2)
