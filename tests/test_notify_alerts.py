from __future__ import annotations

import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import notify_alerts as na  # noqa: E402


class NotifyAlertsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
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

    def tearDown(self):
        na.DATA, na.QUEUE_FILE, na.DELIVERY_LOCK = self._old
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

    def test_bad_photo_falls_back_to_text(self):
        ev = self._event()
        ev["photo"] = "media/no-existe.jpg"
        text, photo = na.format_one(ev)
        self.assertIn("*Obra*", text)
        self.assertEqual(photo, "")

    def test_queue_with_bom_is_readable(self):
        self.queue.write_text("\ufeff" + json.dumps([self._event()]), encoding="utf-8")
        queue = na._read_queue()
        self.assertEqual(len(queue), 1)
        self.assertEqual(queue[0]["title"], "Obra")

    def test_caption_uses_start_when_calendar_dates_are_empty(self):
        ev = self._event()
        ev["dates"] = []
        ev["start_display"] = "2026-11-01 19:00"
        text = na.caption(ev)
        self.assertIn(na.LBL_NEW, text)
        self.assertIn(na.bold("2026-11-01 19:00"), text)
        self.assertNotIn(na.LBL_KNOWN, text)
        self.assertNotIn("Inicio:", text)

    def test_caption_prefers_real_dates_over_start_fallback(self):
        ev = self._event()
        ev["dates"] = ["2026-12-01 20:00"]
        ev["start_display"] = "2026-11-01 19:00"
        text = na.caption(ev)
        self.assertIn(na.LBL_NEW, text)
        self.assertIn(na.bold("2026-12-01 20:00"), text)
        self.assertNotIn(na.LBL_KNOWN, text)
        self.assertNotIn("Inicio:", text)

    def test_caption_seen_event_separates_new_and_announced_dates(self):
        ev = self._event()
        ev["dates"] = ["2026-11-01 19:00", "2026-12-01 20:00"]
        text = na.caption(ev, new_dates=["2026-12-01 20:00"])
        new_pos = text.index(na.LBL_NEW)
        old_pos = text.index(na.LBL_KNOWN)
        self.assertLess(new_pos, old_pos)
        self.assertLess(text.index(na.bold("2026-12-01 20:00")), old_pos)
        self.assertGreater(text.index("2026-11-01 19:00"), old_pos)

    def test_caption_air_between_new_and_announced_sections(self):
        """Aire: línea en blanco entre la última fecha nueva y el rótulo
        'Ya anunciadas' (las dos secciones no se leen juntas)."""
        ev = self._event()
        ev["dates"] = ["2026-11-01 19:00", "2026-12-01 20:00"]
        text = na.caption(ev, new_dates=["2026-12-01 20:00"])
        lines = text.splitlines()
        lbl = lines.index(na.LBL_KNOWN)
        self.assertEqual(lines[lbl - 1], "")
        self.assertTrue(lines[lbl - 2].startswith("📅 "))

    def test_caption_without_dates_or_start_says_unavailable(self):
        ev = self._event()
        ev["dates"] = []
        ev.pop("start_display", None)
        text = na.caption(ev)
        self.assertIn("📅 Fechas no disponibles", text)

    def test_caption_purchase_url_plain_for_copy_and_whatsapp(self):
        """URL de compra CRUDA en texto: al copiar/reenviar el aviso a
        WhatsApp la etiqueta de Telegram no sale del chat, la URL sí;
        WhatsApp solo detecta URLs crudas, no etiquetas."""
        text = na.caption(self._event())
        self.assertIn("🛒 Comprar entradas:", text)
        self.assertIn("https://example.test/e/1", text)
        self.assertNotIn("[Comprar entradas](https", text)
        self.assertNotIn("COMPRAR:", text)

    def test_caption_includes_spanish_weekday(self):
        ev = self._event()
        ev["dates"] = ["2026-11-05 19:30", "2026-11-06 20:00"]
        text = na.caption(ev, new_dates=["2026-11-06 20:00"])
        self.assertIn("2026-11-05 19:30 - Jueves", text)
        self.assertIn(na.bold("2026-11-06 20:00 - Viernes"), text)

    def _dates(self, n: int, month: int = 9, hour: str = "19:00") -> list:
        return [f"2026-{month:02d}-{d:02d} {hour}" for d in range(1, n + 1)]

    def test_caption_hardcaps_announced_dates_with_ellipsis_footer(self):
        """Techo DURO de «Ya anunciadas»: aunque todo cupiera en el
        presupuesto, la lista anuncia su recorte con el pie de puntos
        suspensivos (evita paredes de fechas y deja margen)."""
        ev = self._event()
        ev["dates"] = self._dates(30)
        text = na.caption(ev, new_dates=["2099-01-01 19:00"])  # sin nuevas reales
        n_shown = sum(
            1
            for ln in text.splitlines()
            if ln.startswith("📅 ") and "(ver link)" not in ln
        )
        self.assertEqual(n_shown, na.MAX_KNOWN)
        self.assertIn(na.FOOTER_DATES.format(30 - na.MAX_KNOWN), text)
        self.assertLessEqual(na._utf16_units(text), na.CAPTION_TOTAL)

    def test_caption_footer_counts_hidden_and_budget_dropped(self):
        """El pie suma las ocultas por techo Y las recortadas por
        presupuesto; el recuento del 'N' nunca miente, pase lo que pase."""
        ev = self._event()
        ev["dates"] = self._dates(30, month=11) + self._dates(15, month=12)
        text = na.caption(ev, new_dates=[ev["dates"][0]])  # 1 nueva, 44 anunciadas
        n_shown = sum(
            1
            for ln in text.splitlines()
            if ln.startswith("📅 ") and "(ver link)" not in ln
        )
        m = re.search(r"y (\d+) fechas más", text)
        self.assertIsNotNone(m)
        hidden = len(ev["dates"]) - n_shown
        self.assertEqual(int(m.group(1)), hidden)
        self.assertLessEqual(na._utf16_units(text), na.CAPTION_TOTAL)

    def test_caption_300_dates_still_within_caption_limit(self):
        """Caso extremo real (recurrente de temporada): el presupuesto y el
        techo contienen el mensaje aunque la agenda sea enorme."""
        ev = self._event()
        ev["dates"] = (
            self._dates(25, month=9)
            + self._dates(25, month=10)
            + self._dates(25, month=11)
            + self._dates(25, month=12)
        )
        text = na.caption(ev, new_dates=["2099-01-01 19:00"])
        self.assertLessEqual(na._utf16_units(text), na.CAPTION_TOTAL)
        self.assertIn("fechas más", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
