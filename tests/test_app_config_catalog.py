from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import app_config  # noqa: E402


class AppConfigCatalogTests(unittest.TestCase):
    def _load_with_json(self, payload: dict) -> dict:
        """Carga app_config con un JSON temporal, sin tocar el config real."""
        with tempfile.TemporaryDirectory() as tmp:
            cfg_file = Path(tmp) / "abonoteatro.json"
            cfg_file.write_text(json.dumps(payload), encoding="utf-8")
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("ABONO_CATALOG_PER_PAGE", None)
                with mock.patch.object(app_config, "CONFIG_FILE", cfg_file):
                    return app_config.load()

    def test_default_catalog_per_page_es_1000(self):
        self.assertEqual(app_config.DEFAULTS["catalog_per_page"], 1000)
        self.assertEqual(
            self._load_with_json({})["catalog_per_page"],
            1000,
        )

    def test_catalog_per_page_1000_se_conserva(self):
        self.assertEqual(
            self._load_with_json({"catalog_per_page": 1000})["catalog_per_page"],
            1000,
        )

    def test_catalog_per_page_1001_cae_al_default(self):
        self.assertEqual(
            self._load_with_json({"catalog_per_page": 1001})["catalog_per_page"],
            1000,
        )

    def test_catalog_per_page_0_cae_al_default(self):
        self.assertEqual(
            self._load_with_json({"catalog_per_page": 0})["catalog_per_page"],
            1000,
        )


if __name__ == "__main__":
    unittest.main()
