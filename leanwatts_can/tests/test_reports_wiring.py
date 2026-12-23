"""The Test reports tab in the main window. No port, no network, no store opened for looking."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from leanwatts_can import current_operator as _co; _co.allow_station_fallback(True)
from leanwatts_can import theme
from leanwatts_can.gui import CalibrationWindow
from leanwatts_can.serial_detail_dialog import SerialDetailDialog
from reports_fakes import WO, FakeClient
from test_pdi_support import OP
from test_reports_screens import pump


class WiringTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        theme.load_fonts()
        cls.app.setStyleSheet(theme.STYLESHEET)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        for target in ("leanwatts_can.maynuo.MaynuoLoad.open", "serial.Serial"):
            guard = patch(target, side_effect=AssertionError("Hardware forbidden"))
            guard.start()
            self.addCleanup(guard.stop)
        self.w = CalibrationWindow(Path(temp.name))
        self.w.operator_page.timer.stop()
        self.w.outbox_service.stop()
        self.w.pdi_outbox_service.stop()
        self.client = FakeClient()
        self.page = self.w.test_reports
        self.page._client_provider = self.page.dialog._client_provider = lambda: self.client
        self.addCleanup(self.w.close)
        self.w.show()

    def start_session(self):
        self.w.gen1_card.click()
        self.w.pdi_controller.open_session(mode="wo", work_order=WO, first=1, last=20, operator=OP, worklist={
            "serials": [{"serial": f"{WO}-1-{n:03d}"} for n in range(1, 21)]})
        self.w.pdi_page._show_scan()

    def loaded(self):
        return pump(self.app, lambda: self.page.report is not None and not self.page.jobs._done)

    def test_the_tab_is_in_both_workspaces_and_not_on_home(self):
        tabs = self.w.tabs
        index = tabs.indexOf(self.page)
        self.assertFalse(tabs.isTabVisible(index))
        for card in (self.w.gen1_card, self.w.gen2_card):
            card.click()
            self.assertTrue(tabs.isTabVisible(index))
            tabs.setCurrentWidget(self.w.home_page)
            self.assertFalse(tabs.isTabVisible(index))

    def test_the_pdi_link_opens_this_work_order_once(self):
        self.start_session()
        session = self.w.pdi_controller.session
        self.assertTrue(self.w.pdi_page.work_order_report_button.isVisible())
        self.w.pdi_page.work_order_report_button.click()
        self.assertIs(self.w.tabs.currentWidget(), self.page)
        self.assertTrue(self.loaded())
        self.assertEqual([c for c in self.client.calls if c[0] == "report"], [("report", WO)])
        self.assertIs(self.w.pdi_controller.session, session)

    def test_the_archive_starts_only_with_the_real_app_and_hears_of_a_finished_session(self):
        service = self.w.archive_service
        self.assertFalse(service._timer.isActive())
        reports = self.w.data_dir / "reports"
        self.start_session()
        self.w.pdi_controller.service.reports_dir = reports
        with patch.object(service.archiver, "request") as asked:
            self.w.pdi_controller.end_session()
        asked.assert_called_once_with(str(reports / WO))
        self.assertIsNone(self.w.pdi_controller.session)
        service.paused_message = "x"
        self.w._dashboard_saved()
        self.assertEqual(service.paused_message, "")

    def test_no_link_when_the_results_do_not_reach_ops(self):
        self.w.gen1_card.click()
        self.w.pdi_controller.open_session(mode="individual", operator=OP)
        self.w.pdi_page._show_scan()
        self.assertFalse(self.w.pdi_page.work_order_report_button.isVisible())
        self.assertEqual(self.w._session_work_order(), "")

    def test_the_tab_works_during_a_run_and_a_new_result_does_not_move_the_scan_focus(self):
        self.start_session()
        self.w.pdi_controller._busy = True
        self.w._pdi_active(True)
        try:
            self.assertTrue(self.w.tabs.isTabEnabled(self.w.tabs.indexOf(self.page)))
            self.assertTrue(self.page.is_busy())
            self.w.tabs.setCurrentWidget(self.page)
            self.assertTrue(self.loaded())
            self.assertTrue(self.w.run_stop.isVisible())
        finally:
            self.w.pdi_controller._busy = False
            self.w._pdi_active(False)
        self.w.tabs.setCurrentWidget(self.w.pdi_page)
        self.w.pdi_page.oem_serial.setFocus()
        focused = self.w.focusWidget()
        self.w.pdi_outbox_service.changed.emit()
        self.app.processEvents()
        self.assertIs(self.w.focusWidget(), focused)

    def test_stop_stays_in_reach_when_a_window_covers_it(self):
        """At laptop size the serial window lies over the main window's Stop and takes its Escape key."""
        self.w.resize(1040, 680)
        self.start_session()
        controller, stops = self.w.pdi_controller, []
        self.w.tabs.setCurrentWidget(self.page)
        self.assertTrue(self.loaded())
        self.page.dialog.open_serial(f"{WO}-1-001")
        report = self.page.dialog
        bench = SerialDetailDialog({"serial": "X", "attempts": []}, report, is_busy=self.page.dialog.stop_button._is_busy,
                                   stop=self.page.dialog.stop_button._stop)
        self.addCleanup(bench.deleteLater)
        self.assertFalse(report.stop_button.isVisible())
        with patch.object(controller, "stop", side_effect=lambda: stops.append(1)):
            for window in (report, bench):
                stops.clear()
                window.show()
                window.activateWindow()
                controller._busy = True
                self.w._pdi_active(True)
                try:
                    self.assertTrue(pump(self.app, window.stop_button.isVisible))     # a run that began with the window open
                    self.app.processEvents()
                    self.assertTrue(window.rect().contains(window.stop_button.geometry()))
                    QTest.mouseClick(window.stop_button, Qt.MouseButton.LeftButton)
                    self.assertEqual(len(stops), 1)
                    QTest.keyClick(window, Qt.Key.Key_Return)       # a scanner's Enter presses nothing
                    self.assertEqual(len(stops), 1)
                    QTest.keyClick(window, Qt.Key.Key_Escape)
                    self.assertEqual((len(stops), window.isVisible()), (2, True))
                finally:
                    controller._busy = False
                    self.w._pdi_active(False)
                self.assertTrue(pump(self.app, lambda: not window.stop_button.isVisible()))
            for window in (bench, report):
                window.activateWindow()
                self.app.processEvents()
                QTest.keyClick(window, Qt.Key.Key_Escape)
                self.assertEqual((len(stops), window.isVisible()), (2, False))

    def test_waiting_results_are_counted_from_both_outboxes(self):
        self.w.gen2_card.click()
        self.w.tabs.setCurrentWidget(self.page)
        self.w.pdi_outbox.write_pending({"serial": f"{WO}-1-001"}, None, "00000000-aaaa")
        self.w.outbox.write_pending({"serial": f"{WO}-1-002"}, None, "00000000-bbbb")
        self.w.pdi_controller.queue_changed.emit()
        self.assertEqual(self.page.unsent.text(), "2 results on this bench are not sent to Ops yet.")

    def test_a_can_only_charger_says_its_results_stay_here(self):
        self.w.pdi_variant.setCurrentIndex(1)
        self.w.gen1_card.click()
        self.page.open_work_order(WO)
        self.w.tabs.setCurrentWidget(self.page)
        self.assertTrue(self.loaded())
        self.assertIn("stay on this bench", self.page.headline.text())

    def test_sign_out_clears_the_report(self):
        self.start_session()
        self.w.pdi_page.work_order_report_button.click()
        self.assertTrue(self.loaded())
        self.w._reset_person_state()
        self.assertIsNone(self.page.report)

    def test_opening_the_tab_creates_no_pdi_store(self):
        self.w.gen2_card.click()
        self.w.tabs.setCurrentWidget(self.page)
        self.app.processEvents()
        self.assertIsNone(self.w.pdi_controller._service)


if __name__ == "__main__":
    unittest.main()
