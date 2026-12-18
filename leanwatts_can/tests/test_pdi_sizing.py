"""Guards the PDI size system: equal cards and tiles, readable boxed error text, nothing clipped. Fakes only."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication, QLabel

from leanwatts_can import theme
from leanwatts_can.operator_signin import SignIn
from leanwatts_can.outbox import Outbox
from leanwatts_can.pdi.service import Operator
from leanwatts_can.pdi_controller import PdiController
from leanwatts_can.pdi_page import PdiPage
from pdi_ui_fakes import FakeAttemptResult, FakePdiService, worklist_payload
from test_pdi_live_layout import wait_for

SIZES = ((1366, 768), (1920, 1080), (1280, 720))
LONG_REASONS = ["Open-circuit voltage 56.560 V is outside the recipe limit 57.000 V to 57.600 V",
                "55 V stage: load current 24.512 A is below the minimum 25.000 A for this recipe",
                "Cutoff voltage 56.527 V did not reach 57.100 V within the allowed time"]


def pixel_size(label):
    px = label.font().pixelSize()
    if px > 0:
        import re
        found = re.findall(r"font-size:\s*(\d+)px", label.styleSheet())
        return int(found[-1]) if found else px
    return round(label.font().pointSizeF() * 96 / 72)


class SizingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        theme.load_fonts()
        cls.app.setFont(theme.ui_font(14))
        cls.app.setStyleSheet(theme.STYLESHEET)

    def build(self, width, height):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        service = FakePdiService()
        controller = PdiController(lambda: service, outbox=Outbox(Path(temp.name) / "o"), station_name=lambda: "LW-EOL-01")
        page = PdiPage(controller, lambda: None)
        self.addCleanup(page.deleteLater)
        self.addCleanup(controller.dispose)
        self.addCleanup(page.trace.stop)
        page.fetch_worklist = lambda ref: worklist_payload(ref, 5)
        page.signin.set_sign_in(SignIn(Operator("Asha", "LW-131", "password")))
        page._instruments_ok = True
        page.resize(width, height)
        page.show()
        page.work_order.setText("WO-S00479")
        page._download()
        self.assertTrue(wait_for(self.app, lambda: page._worklist is not None))
        return page

    def live_failed(self, width, height):
        page = self.build(width, height)
        page.first_spin.setValue(1)
        page.last_spin.setValue(5)
        page._start_session()
        page._on_phase("ocv", "running")
        page._on_final("ocv", 56.560)
        page._on_phase("ocv", "done")
        for key, volts in (("v53", 53.012), ("v55", 55.012)):
            page._on_phase(key, "running")
            page._on_reading({"v": volts, "a": 24.612, "ac_v": 230.4, "ac_a": 6.912, "ac_w": 1560})
            page._on_phase(key, "done")
        res = FakeAttemptResult("FAIL", 1, reasons=LONG_REASONS, warnings=["AC power factor is below 0.95 on this unit"])
        res.measurements.update({"ocv_v": 56.560, "cutoff_v": 56.527, "peak_a": 25.021})
        page._on_finished(res, None)
        wait_for(self.app, lambda: False, 0.1)
        return page

    def test_stage_cards_are_equal_and_fit_their_text(self):
        for width, height in SIZES:
            page = self.live_failed(width, height)
            cells = list(page.phase_tiles.values())
            with self.subTest(size=(width, height)):
                self.assertEqual({c.height() for c in cells}, {theme.STAGE_CARD_H})
                self.assertLessEqual(max(c.width() for c in cells) - min(c.width() for c in cells), 2)
                for cell in cells:
                    self.assertGreaterEqual(cell.result.width(), cell.result.sizeHint().width(), cell.result.text())
                    self.assertGreaterEqual(cell.height(), cell.minimumSizeHint().height())
                    self.assertGreaterEqual(pixel_size(cell.title), theme.FONT_LABEL)
                    self.assertGreaterEqual(pixel_size(cell.value), theme.FONT_LABEL)
                    self.assertGreaterEqual(pixel_size(cell.result), theme.FONT_RESULT)

    def test_reading_tiles_and_chips_are_equal(self):
        for width, height in SIZES:
            page = self.live_failed(width, height)
            ac = [page.reading_tiles[k] for k in ("ac_v", "ac_a", "pf", "ac_w")]
            hero = [page.reading_tiles[k] for k in ("v", "a")]
            chips = list(page.result_tiles.values())
            with self.subTest(size=(width, height)):
                self.assertEqual(len({t.height() for t in ac}), 1)
                self.assertLessEqual(max(t.width() for t in ac) - min(t.width() for t in ac), 2)
                self.assertEqual(hero[0].height(), hero[1].height())
                self.assertEqual({c.height() for c in chips}, {theme.CHIP_H})
                self.assertLessEqual(max(c.width() for c in chips) - min(c.width() for c in chips), 2)
                for tile in ac + hero:
                    self.assertGreaterEqual(tile.height(), tile.minimumSizeHint().height())
                    self.assertGreaterEqual(tile.value.width(), tile.value.sizeHint().width())
                for chip in chips:
                    for label in chip.findChildren(QLabel):
                        self.assertGreaterEqual(label.width(), label.sizeHint().width(), label.text())
                self.assertGreaterEqual(pixel_size(page.result_banner), theme.FONT_BANNER)

    def test_reason_box_shows_every_line_unclipped(self):
        for width, height in SIZES:
            page = self.live_failed(width, height)
            with self.subTest(size=(width, height)):
                self.assertTrue(page.reason_box.isVisible())
                label = page.result_detail
                self.assertGreaterEqual(label.height(), label.heightForWidth(label.width()))
                self.assertGreaterEqual(pixel_size(label), theme.FONT_NOTICE)
                self.assertIn("font-size: 16px", page.reason_box.styleSheet())
                self.assertEqual(label.text().count("\n"), 3)

    def test_error_and_status_labels_are_large_visible_and_wrapped(self):
        for width, height in SIZES:
            page = self.build(width, height)
            page.start_error.setText("The first position must not be above the last. Check the OEM positions and try again.")
            page.range_hint.setText("Position 9 is not on this work order.")
            page.set_banner("Ops is not reachable. Results are saved on this station and will be sent later.")
            page._wo_recipe_error, page._wo_recipe_loading = "Ops has no recipe for this work order.", False
            with patch.object(page, "_wo_recipe_active", return_value=True):
                page._refresh_recipe_panel()
            self.app.processEvents()
            with self.subTest(size=(width, height)):
                for name in ("start_error", "range_hint", "banner", "worklist_status"):
                    label = getattr(page, name)
                    self.assertTrue(label.isVisible(), name)
                    self.assertTrue(label.wordWrap(), name)
                    self.assertGreaterEqual(pixel_size(label), theme.FONT_LABEL, name)
                    self.assertGreaterEqual(label.height(), label.heightForWidth(label.width()), name)
                for name in ("start_error", "range_hint"):
                    self.assertGreaterEqual(pixel_size(getattr(page, name)), theme.FONT_NOTICE, name)
                self.assertEqual(page.recipe_status.text(), "Ops has no recipe for this work order.")
                self.assertGreaterEqual(pixel_size(page.recipe_status), theme.FONT_NOTICE)

    def test_empty_notice_leaves_no_empty_box(self):
        page = self.build(1366, 768)
        self.assertFalse(page.start_error.isVisible())
        page.start_error.setText("x")
        self.assertTrue(page.start_error.isVisible())
        page.start_error.clear()
        self.assertFalse(page.start_error.isVisible())

    def test_theme_text_floor(self):
        for name in ("FONT_BODY", "FONT_LABEL", "FONT_NOTICE", "FONT_RESULT", "FONT_STATUS", "FONT_BANNER"):
            self.assertGreaterEqual(getattr(theme, name), 15, name)


if __name__ == "__main__":
    unittest.main()
