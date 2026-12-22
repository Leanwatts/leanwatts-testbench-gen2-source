"""The per-serial detail window, and how the PDI serial table opens it. Fakes only; no port, no network."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from leanwatts_can import serial_detail as sd
from leanwatts_can import serial_detail_dialog as dlg
from leanwatts_can import theme
from leanwatts_can.outbox import Outbox
from leanwatts_can.pdi_controller import PdiController
from leanwatts_can.pdi_page import PdiPage
from test_pdi_support import OEM, PdiTestCase

SHOTS = os.environ.get("SERIAL_SHOTS_DIR")


def setup_app():
    app = QApplication.instance() or QApplication([])
    theme.load_fonts()
    app.setFont(theme.ui_font(14))
    app.setStyleSheet(theme.STYLESHEET)
    return app


class DialogTests(PdiTestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = setup_app()

    def setUp(self):
        super().setUp()
        self.b = self.bench()
        self.sess = self.b.session()

    def detail(self, serial=OEM):
        return self.sess._svc.serial_history(self.sess.id, serial)

    def shot(self, widget, name):
        if SHOTS:
            Path(SHOTS).mkdir(parents=True, exist_ok=True)
            widget.grab().save(str(Path(SHOTS) / name))

    def test_pass_serial_window(self):
        self.b.run(self.sess)
        d = dlg.SerialDetailDialog(self.detail())
        d.show()
        self.app.processEvents()
        self.assertEqual(d.banner.text(), "PASSED")
        self.assertEqual(d.attempt_list.count(), 1)
        self.assertGreater(d.readings.rowCount(), 10)
        self.assertIn("passed", d.suggestions.toPlainText().lower())
        self.assertEqual(d.header_labels["Attempts"].text(), "1")
        self.assertEqual(d.header_labels["Work order"].text(), "WO-S00479-1")
        self.assertIn(sd.FOOTER, d.footer.text())
        self.assertIn("not saved per attempt", d.log_note.text())
        self.assertIn("Test finished", d.log.toPlainText())
        self.assertIsNotNone(d.trace)
        self.shot(d, "pass.png")
        d.tabs.setCurrentIndex(1)
        self.app.processEvents()
        self.shot(d, "pass_graph.png")
        d.tabs.setCurrentIndex(2)
        self.shot(d, "pass_log.png")
        d.close()

    def test_failed_serial_with_several_attempts(self):
        self.b.load_kw["cutoff_v"] = 57.6
        self.b.run(self.sess)
        self.b.load_kw["cutoff_v"] = 57.25
        self.b.run(self.sess, confirm=True)
        self.b.load_kw["collapse_a"] = None
        self.b.run(self.sess, confirm=True)
        d = dlg.SerialDetailDialog(self.detail())
        d.show()
        self.app.processEvents()
        self.assertEqual(d.attempt_list.count(), 3)
        self.assertEqual(d.attempt_list.currentRow(), 2)            # latest attempt first on screen
        self.assertEqual(d.banner.text(), "NEEDS REVIEW")
        self.assertIn("Suggestions", d.suggest_title.text())
        d.attempt_list.setCurrentRow(0)
        self.assertEqual(d.current_attempt["result"], "FAIL")
        self.assertIn("Cutoff voltage was outside", d.suggestions.toPlainText())
        self.assertIn("Likely causes to check", d.suggestions.toPlainText())
        self.assertIn("Next step", d.suggestions.toPlainText())
        self.assertIn("outside", d.reasons_label.text())
        self.assertIn("Cutoff", d.measure_label.text())
        d.attempt_list.setCurrentRow(1)
        self.shot(d, "fail_attempt2.png")
        d.attempt_list.setCurrentRow(2)
        self.assertTrue(d.suggestions.toPlainText())
        self.shot(d, "review_latest.png")
        d.resize(1366, 768)
        self.app.processEvents()
        self.shot(d, "review_latest_1366x768.png")
        d.close()

    def test_serial_with_no_attempts(self):
        self.b.run(self.sess)
        d = dlg.SerialDetailDialog(self.detail("WO-S00479-1-050"))
        d.show()
        self.app.processEvents()
        self.assertEqual(d.banner.text(), "NO TEST YET")
        self.assertEqual(d.attempt_list.count(), 0)
        self.assertIn("No test has been recorded", d.measure_label.text())
        self.assertEqual(d.readings.rowCount(), 0)
        d.copy_details()
        self.assertIn("No test has been recorded", QApplication.clipboard().text())
        self.shot(d, "none.png")
        d.close()

    def test_copy_and_close(self):
        self.b.load_kw["cutoff_v"] = 57.6
        self.b.run(self.sess)
        d = dlg.SerialDetailDialog(self.detail())
        d.show()
        QTest.mouseClick(d.copy_button, Qt.MouseButton.LeftButton)
        text = QApplication.clipboard().text()
        self.assertIn(OEM, text)
        self.assertIn(sd.FOOTER, text)
        self.assertIn("Copied", d.status.text())
        QTest.mouseClick(d.close_button, Qt.MouseButton.LeftButton)
        self.assertFalse(d.isVisible())

    def test_report_button_hidden_until_connected_then_emits_context(self):
        self.b.run(self.sess)
        d = dlg.SerialDetailDialog(self.detail())
        d.show()
        self.assertTrue(d.report_button.isHidden())
        d.close()
        d = dlg.SerialDetailDialog(self.detail())
        got = []
        d.report_problem_requested.connect(got.append)
        d.show()
        self.assertFalse(d.report_button.isHidden())
        QTest.mouseClick(d.report_button, Qt.MouseButton.LeftButton)
        attempt_id = d.current_attempt["id"]
        self.assertEqual(got, [{"work_order": "WO-S00479-1", "serial": OEM, "session_id": self.sess.id, "attempt_id": attempt_id}])
        d.close()

    def test_dialog_makes_no_instrument_calls(self):
        self.b.run(self.sess)
        loads_before = len(self.b.loads)
        d = dlg.SerialDetailDialog(self.detail())
        d.show()
        d.attempt_list.setCurrentRow(0)
        d.close()
        self.assertEqual(len(self.b.loads), loads_before)


class PageHookupTests(PdiTestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = setup_app()

    def setUp(self):
        super().setUp()
        self.b = self.bench()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.controller = PdiController(lambda: self.b.svc, outbox=Outbox(Path(self.temp.name) / "o"), station_name=lambda: "LW-EOL-01")
        self.addCleanup(self.controller.dispose)
        self.page = PdiPage(self.controller, lambda: None)
        self.page.resize(1300, 900)
        self.addCleanup(self.page.deleteLater)
        self.sess = self.b.session()
        self.controller.session = self.sess

    def fill(self):
        self.b.run(self.sess)
        self.b.run(self.sess, serial="25A712260002SB50AL", oem="WO-S00479-1-002")
        self.page.refresh_session()

    def test_a_running_test_can_be_stopped_from_the_window(self):
        self.fill()
        d = dlg.open_for_page(self.page, 0)
        self.addCleanup(d.close)
        self.assertFalse(d.stop_button.isVisible())
        with patch.object(self.controller, "stop") as stop:
            self.controller._busy = True
            try:
                d.stop_button.refresh()
                self.assertTrue(d.stop_button.isVisible())
                d.stop_button.click()
                d.activateWindow()
                self.app.processEvents()
                QTest.keyClick(d, Qt.Key.Key_Escape)
                self.assertEqual((stop.call_count, d.isVisible()), (2, True))
            finally:
                self.controller._busy = False

    def test_double_click_opens_the_window_for_that_serial(self):
        self.fill()
        self.assertEqual(self.page.table.rowCount(), 2)
        self.page.table.cellDoubleClicked.emit(1, 1)
        d = self.page._serial_dialog
        self.assertTrue(d.isVisible())
        self.assertEqual(d.detail["oem"], "WO-S00479-1-002")
        self.assertEqual(d.detail["attempt_count"], 1)
        self.assertEqual(d.banner.text(), "PASSED")
        self.assertFalse(d.report_button.isHidden())     # the page forwards it to the debug report (wired in PdiPage)
        d.close()

    def test_details_button_uses_the_selected_row(self):
        self.fill()
        self.page.show()
        self.assertTrue(self.page.details_button.text())
        self.page.table.selectRow(0)
        self.page.details_button.click()
        d = self.page._serial_dialog
        self.assertEqual(d.detail["oem"], OEM)
        d.close()

    def test_button_without_a_selection_says_what_to_do(self):
        self.fill()
        self.page.table.clearSelection()
        self.page.table.setCurrentCell(-1, -1)
        self.page.details_button.click()
        self.assertIn("Select a serial", self.page.banner.text())
        self.assertIsNone(getattr(self.page, "_serial_dialog", None))

    def test_report_signal_is_forwarded_when_the_page_signal_is_connected(self):
        self.fill()
        got = []
        self.page.serial_report_requested.connect(got.append)
        self.page.table.cellDoubleClicked.emit(0, 1)
        d = self.page._serial_dialog
        self.assertFalse(d.report_button.isHidden())
        d.report_button.click()
        self.assertEqual(got[0]["serial"], OEM)
        self.assertEqual(got[0]["session_id"], self.sess.id)
        d.close()

    def test_earlier_session_after_resume_and_individual_mode(self):
        self.b.run(self.sess)
        sess2 = self.b.session(mode="individual", work_order=None, first=None, last=None, worklist=None)
        self.b.run(sess2, serial="25A712260009SB50AL", oem="WO-S00479-1-009")
        self.controller.session = sess2
        self.page.refresh_session()
        self.page.table.cellDoubleClicked.emit(0, 1)
        d = self.page._serial_dialog
        self.assertEqual((d.detail["mode"], d.detail["attempt_count"]), ("individual", 1))
        self.assertEqual(d.header_labels["Work order"].text(), "Individual test")
        d.close()

    def test_fallback_when_the_service_has_no_history_method(self):
        self.b.run(self.sess)
        self.page.refresh_session()
        with patch.object(type(self.b.svc), "serial_history", create=True, new=None):
            self.page.table.cellDoubleClicked.emit(0, 1)
        d = self.page._serial_dialog
        self.assertEqual(d.detail["attempt_count"], 1)
        d.close()


if __name__ == "__main__":
    unittest.main()
