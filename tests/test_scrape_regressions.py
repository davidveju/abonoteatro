from __future__ import annotations

import inspect
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import scrape  # noqa: E402


class ScrapeRegressionTests(unittest.TestCase):
    def test_cmd_pass_does_not_shadow_eid_helper(self):
        """El bucle de novelties no puede reutilizar `_eid`: lo haría local
        en todo `cmd_pass` y rompería la llamada a `_eid()` del catálogo."""
        src = inspect.getsource(scrape.cmd_pass)
        self.assertNotIn("for _eid in novelty", src)
        self.assertNotIn("catalog.get(_eid)", src)
        self.assertNotIn("dates_by_event.get(_eid", src)
        self.assertNotIn("_eid", scrape.cmd_pass.__code__.co_varnames)


if __name__ == "__main__":
    unittest.main(verbosity=2)
