"""The Test reports tab and its serial window, with a fake dashboard client. No port, no network."""
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from leanwatts_can import test_reports_jobs as jobs
from leanwatts_can import test_reports_page as trp
from leanwatts_can import theme
from leanwatts_can.dashboard_client import DashboardError
from reports_fakes import CSV, DRIVE, PDF, WO, FakeClient, attempt, report, serial_report
from test_pdi_support import OEM, PdiTestCase


def pump(app, condition, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        app.processEvents()
        if condition():
            return True
        time.sleep(0.005)
    return False


class PageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        theme.load_fonts()
        cls.app.setFont(theme.ui_font(14))
        cls.app.setStyleSheet(theme.STYLESHEET)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        (self.folder / "data").mkdir()
        self.client, self.now, self.unsent = FakeClient(), 1000.0, (0, 0)
        self.page = trp.TestReportsPage(lambda: self.client, self.folder / "data", clock=lambda: self.now)
        self.page.fetch_work_orders = lambda: {"generated_at": None, "work_orders": [
            {"wo_number": WO, "order": "S00473", "customer": "Example Customer", "total": 20, "tested": 15, "passed": 10, "failed": 2,
             "untested": 5, "last_report_at": None, "state": "open", "signoff": None}]}
        self.page.unsent_counts = lambda: self.unsent
        self.page.resize(1008, 560)
        self.addCleanup(self.page.deleteLater)
        self.addCleanup(self.page.dispose)
        self.addCleanup(self.client.gate.set)
        self.dialog = self.page.dialog

    def show(self, reference=WO):
        self.page.session_work_order = lambda: reference
        self.page.show()
        self.settle()

    def settle(self):
        self.assertTrue(pump(self.app, lambda: not (self.page.jobs._done or self.dialog.jobs._done)))

    def names(self, kind):
        return [key for name, key in self.client.calls if name == kind]

    def test_opens_on_the_sessions_work_order_and_fills_the_dropdown(self):
        self.show()
        self.assertEqual(self.names("report"), [WO])
        self.assertEqual(self.page.work_order.text(), WO)
        self.assertIn("Example Customer", self.page.work_order.itemText(0))
        self.assertEqual(self.page.model.rowCount(), 20)
        self.assertEqual(self.page.tiles["tested"].value.text(), "15")
        self.assertEqual(self.page.filters["review"].text(), "Needs review 3")
        self.assertNotIn(threading.get_ident(), self.client.threads)     # never on the GUI thread

    def drive(self):
        opened = []
        self.page.open_url = lambda url: opened.append(url) or True
        self.page.drive_button.click()
        self.settle()
        return opened

    def test_open_in_drive_opens_the_folder_of_the_work_order(self):
        self.assertFalse(self.page.drive_button.isEnabled())
        self.show()
        self.assertEqual(self.drive(), [DRIVE])
        self.assertEqual(self.names("archive"), [WO])
        self.assertEqual(self.page.notice.text(), "")
        self.assertTrue(self.page.drive_button.isEnabled())

    def test_open_in_drive_says_why_when_there_is_nothing_to_open(self):
        self.show()
        for change, words in (({"connected": False}, "not connected to Google Drive"),
                              ({"folder_url": None}, "No files of"),
                              ({"folder_url": None, "files": [{"name": "x"}]}, "waiting to be saved")):
            with self.subTest(words):
                self.client.archive = {"connected": True, "folder_url": DRIVE, "files": [], **change}
                self.assertEqual(self.drive(), [])
                self.assertIn(words, self.page.notice.text())
        self.client.error = DashboardError("not_deployed", 404, "Ops needs an update for this page.")
        self.assertEqual(self.drive(), [])
        self.assertIn("needs an update", self.page.notice.text())

    def test_only_a_google_drive_address_is_opened(self):
        self.show()
        for url in ("http://drive.google.com/x", "https://drive.google.com.example.com/x", "https://a@drive.google.com/x",
                    "https://example.com/drive.google.com", "file:///etc/hosts", "https://drive.google.com\\@example.com/x",
                    "https://drive.google.com:444/x", "https://drive.google.com/a\nb", 7):
            with self.subTest(url):
                self.client.archive = {"connected": True, "folder_url": url, "files": []}
                self.assertEqual(self.drive(), [])
                self.assertIn("not opened", self.page.notice.text())

    def test_the_browser_does_not_cover_stop_during_a_test(self):
        self.show()
        self.page.is_busy = lambda: True
        self.assertEqual(self.drive(), [])
        self.assertEqual(self.names("archive"), [])
        self.assertIn("A test is running", self.page.notice.text())

    def test_another_work_order_drops_the_folder_that_was_asked_for(self):
        self.client.reports["WO-S00500"] = report(number="WO-S00500")
        self.show()
        opened = []
        self.page.open_url = lambda url: opened.append(url) or True
        self.client.gate.clear()
        self.page.drive_button.click()
        self.page.open_work_order("WO-S00500")
        self.client.gate.set()
        self.settle()
        self.assertEqual(opened, [])
        self.assertTrue(self.page.drive_button.isEnabled())

    def test_files_waiting_for_the_archive_are_named_apart_from_results(self):
        self.unsent, self.page.unsent_files = (1, 0), lambda: (3, 1)
        self.show()
        self.assertIn("1 result on this bench", self.page.unsent.text())
        self.assertIn("3 report files are waiting", self.page.unsent.text())
        self.assertIn("1 report file was not archived", self.page.unsent.text())

    def test_without_a_session_it_asks_for_a_work_order(self):
        self.show("")
        self.assertEqual(self.names("report"), [])
        self.assertIn("Choose a work order", self.page.empty.text())
        self.page.work_order.setText(WO.lower())
        QTest.keyClick(self.page.work_order.lineEdit(), Qt.Key.Key_Return)
        self.settle()
        self.assertEqual(self.page.report.wo_number, WO)

    def test_a_choice_by_hand_stays_until_the_session_changes(self):
        self.client.reports["WO-S00500"] = report(number="WO-S00500")
        self.client.reports["WO-S00501"] = report(number="WO-S00501")
        self.show()
        self.page.open_work_order("WO-S00500")
        self.settle()
        self.page.hide()
        self.page.show()
        self.assertEqual(self.page.reference, "WO-S00500")
        self.page.hide()
        self.show("WO-S00501")
        self.assertEqual(self.page.report.wo_number, "WO-S00501")

    def test_the_answer_of_an_older_request_is_dropped(self):
        self.client.reports["WO-S00500"] = report(number="WO-S00500")
        self.client.gate.clear()
        self.page.open_work_order(WO)
        self.page.open_work_order("WO-S00500")
        self.client.gate.set()
        self.settle()
        self.assertTrue(pump(self.app, lambda: self.page.report is not None))
        self.app.processEvents()
        self.assertEqual(self.page.report.wo_number, "WO-S00500")

    def test_filter_search_and_sort(self):
        self.show()
        self.page.filters["fail"].click()
        self.assertEqual(self.page.shown_serials(), [f"{WO}-1-001", f"{WO}-1-002"])
        self.page.filters["all"].click()
        self.page._sort_by(0)
        self.page._sort_by(0)
        self.assertEqual(self.page.shown_serials()[0], f"{WO}-1-020")
        self.page._sort_by(0)       # back to the server's order
        self.assertEqual(self.page.shown_serials()[0], f"{WO}-1-001")
        self.page.search.setText("nothing like this")
        self.assertEqual(self.page.empty.text(), "No serial matches.")

    def test_view_report_by_button_double_click_and_enter(self):
        self.show()
        table = self.page.table
        for column, action in ((trp.VIEW_COLUMN, QTest.mouseClick), (0, QTest.mouseDClick)):
            QTest.mouseClick(table.viewport(), Qt.MouseButton.LeftButton, pos=table.visualRect(self.page.model.index(1, 0)).center())
            self.assertFalse(self.dialog.isVisible())
            action(table.viewport(), Qt.MouseButton.LeftButton, pos=table.visualRect(self.page.model.index(1, column)).center())
            self.assertTrue(self.dialog.isVisible())
            self.assertEqual(self.dialog.serial, f"{WO}-1-002")
            self.dialog.close()
        QTest.keyClick(table, Qt.Key.Key_Return)
        self.assertTrue(self.dialog.isVisible())

    def test_a_scan_opens_the_serial_and_clears_the_box(self):
        self.show()
        self.page.set_filter("fail")
        self.page.search.setText(f"https://ops.example.com/dashboard/stock/unit?serial={WO}-1-010")
        QTest.keyClick(self.page.search, Qt.Key.Key_Return)
        self.settle()
        self.assertEqual((self.dialog.report.serial, self.page.search.text()), (f"{WO}-1-010", ""))
        self.assertEqual(self.dialog.neighbours(), (f"{WO}-1-009", f"{WO}-1-011"))
        self.page.search.setText("1-01")
        self.dialog.close()
        QTest.keyClick(self.page.search, Qt.Key.Key_Return)
        self.assertFalse(self.dialog.isVisible())   # only a search

    def test_previous_and_next_follow_the_list_as_shown(self):
        self.show()
        self.page.set_filter("review")
        self.dialog.open_serial(f"{WO}-1-003")
        self.settle()
        self.assertFalse(self.dialog.previous.isEnabled())
        self.dialog.next.click()
        self.dialog.next.click()
        self.settle()
        self.assertEqual(self.dialog.report.serial, f"{WO}-1-005")
        self.assertFalse(self.dialog.next.isEnabled())

    def test_no_network_keeps_the_report_with_its_time(self):
        self.show()
        self.client.error = DashboardError("network", None, "x")
        self.page.refresh_button.click()
        self.settle()
        self.assertIn("No connection to Ops", self.page.notice.text())
        self.assertIn("Showing the report from " + trp.trd.when(self.page.report.as_of), self.page.notice.text())
        self.assertEqual(self.page.model.rowCount(), 20)
        self.client.error = None
        self.page.refresh_button.click()
        self.settle()
        self.assertTrue(self.page.notice.isHidden())

    def test_another_work_orders_numbers_never_stay_under_a_new_name(self):
        self.show()
        self.page.open_work_order("WO-S00999")
        self.settle()
        self.assertEqual(self.page.notice.text(), "Ops does not have work order WO-S00999.")
        self.assertEqual((self.page.model.rowCount(), self.page.tiles["tested"].value.text()), (0, "—"))
        self.assertFalse(self.page.pdf_button.isEnabled())

    def test_plain_states(self):
        def refused():
            raise ValueError("Set the dashboard address in Settings > Dashboard first.")
        for error, words in ((DashboardError("auth", 401, "x"), "refused this bench's key"),
                             (DashboardError("not_deployed", 404, "Ops needs an update for this page."), "Ops needs an update for this page.")):
            self.client.error = error
            self.page.open_work_order(WO)
            self.settle()
            self.assertIn(words, self.page.notice.text())
        self.client.error = None
        self.client.reports[WO] = {"hello": 1}
        self.page.refresh()
        self.settle()
        self.assertIn("does not understand", self.page.notice.text())
        self.client.reports[WO] = report(0, 0, 0, 0)
        self.page.refresh()
        self.settle()
        self.assertEqual(self.page.empty.text(), "This work order has no serials.")
        self.page._client_provider = refused
        self.page.refresh()
        self.settle()
        self.assertIn("Ops is not set up on this bench.", self.page.notice.text())

    def test_sent_results_refresh_quietly_and_not_for_each(self):
        self.show()
        self.unsent = (3, 0)
        self.page.results_changed()
        self.assertEqual(self.page.unsent.text(), "3 results on this bench are not sent to Ops yet.")
        self.assertFalse(self.page._quiet.isActive())       # more waiting: Ops has nothing new
        self.unsent = (2, 0)
        self.page.results_changed()
        self.assertGreater(self.page._quiet.remainingTime(), 10_000)    # just loaded, so it waits
        self.now += 60
        self.page._quiet.stop()
        self.unsent = (0, 0)
        self.page.results_changed()
        self.assertTrue(pump(self.app, lambda: len(self.names("report")) == 2))
        self.settle()
        self.assertTrue(self.page.unsent.isHidden())

    def test_a_hidden_tab_asks_nothing_and_catches_up_when_opened(self):
        self.show()
        self.page.hide()
        self.unsent = (1, 0)
        self.page.results_changed()
        self.unsent = (0, 0)
        self.page.results_changed()
        self.assertFalse(self.page._quiet.isActive())
        self.assertEqual(len(self.names("report")), 1)
        self.page.show()
        self.settle()
        self.assertEqual(len(self.names("report")), 2)

    def test_a_refresh_keeps_the_place_in_the_list(self):
        self.client.reports[WO] = report(5, 5, 100, 0)
        self.show()
        self.page.table.verticalScrollBar().setValue(40)
        self.page.refresh()
        self.settle()
        self.assertEqual(self.page.table.verticalScrollBar().value(), 40)

    def test_downloads_are_saved_where_the_operator_says(self):
        self.show()
        for button, name, data in ((self.page.pdf_button, "report.pdf", PDF), (self.page.csv_button, "report", CSV)):
            with patch.object(jobs.QFileDialog, "getSaveFileName", return_value=(str(self.folder / name), "")) as ask:
                button.click()
            self.assertIn(f"{WO}-test-report", ask.call_args.args[2])
            self.settle()
        self.assertEqual((self.folder / "report.pdf").read_bytes(), PDF)
        self.assertEqual((self.folder / "report.csv").read_bytes(), CSV)
        self.assertEqual(self.page.saved.text(), f"Saved: {self.folder / 'report.csv'}")
        self.page.set_filter("fail")        # looking around or a refresh does not take the path away
        self.page.refresh()
        self.settle()
        self.assertEqual((self.page.saved.text(), self.page.saved.isVisible()), (f"Saved: {self.folder / 'report.csv'}", True))
        self.assertEqual(self.page.footer.text(), "Showing 2 of 20 serials.")
        with patch.object(jobs.QFileDialog, "getSaveFileName", return_value=("", "")):
            self.page.pdf_button.click()
        self.assertEqual(self.names("pdf"), [WO])
        self.client.reports["WO-S00500"] = report(number="WO-S00500")
        self.page.open_work_order("WO-S00500")
        self.assertTrue(self.page.saved.isHidden())

    def test_a_failed_download_leaves_no_file(self):
        self.show()
        self.client.error = DashboardError("network", None, "x")
        with patch.object(jobs.QFileDialog, "getSaveFileName", return_value=(str(self.folder / "x.pdf"), "")):
            self.page.pdf_button.click()
        self.assertEqual(self.page.saved.text(), f"Downloading the PDF of {WO}…")
        self.settle()
        self.assertIn("was not saved", self.page.notice.text())
        self.assertEqual((self.page.saved.text(), self.page.footer.text()), ("", "Showing 20 of 20 serials."))
        self.assertTrue(self.page.saved.isHidden())
        self.assertFalse((self.folder / "x.pdf").exists())

    def test_while_a_test_runs_no_save_window_covers_stop(self):
        self.show()
        self.page.is_busy = lambda: True
        with patch.object(jobs, "downloads_folder", return_value=self.folder), \
             patch.object(jobs.QFileDialog, "getSaveFileName", side_effect=AssertionError("a window opened during a test")):
            self.page.pdf_button.click()
            self.settle()
            self.page.pdf_button.click()
            self.settle()
        self.assertEqual({p.name for p in self.folder.glob("*.pdf")}, {f"{WO}-test-report.pdf", f"{WO}-test-report (2).pdf"})

    def test_nothing_about_a_serial_is_written_to_disk(self):
        self.show()
        self.dialog.open_serial(f"{WO}-1-001")
        self.settle()
        files = [p for p in (self.folder / "data").rglob("*") if p.is_file()]
        self.assertEqual([p.name for p in files], ["work_orders.json"])
        self.assertNotIn(f"{WO}-1-", files[0].read_text(encoding="utf-8"))

    def test_leaving_the_tab_closes_the_window_and_sign_out_clears_everything(self):
        self.show()
        self.dialog.open_serial(f"{WO}-1-001")
        self.settle()
        self.page.hide()
        self.assertFalse(self.dialog.isVisible())
        self.page.reset()
        self.assertEqual((self.page.model.rowCount(), self.page.headline.text(), self.page.work_order.text()), (0, "", ""))
        self.assertNotIn(WO, self.dialog.title.text() + self.dialog.line.text() + self.dialog.caption.text())

    # ---- the serial window
    def open(self, data):
        self.client.serials[data["serial"]] = data
        self.dialog.open_serial(data["serial"])
        self.settle()
        return self.dialog

    def cells(self, row):
        return [self.dialog.table.item(row, c).text() for c in range(4)]

    def test_serial_window_shows_readings_attempts_and_suggestion(self):
        d = self.open(serial_report())
        self.assertEqual(d.badge.text(), "✖ Fail")
        self.assertEqual(self.cells(0), ["Open-circuit voltage", "56.320 V", "—", "—"])
        self.assertEqual(self.cells(4), ["Cutoff voltage", "56.295 V", "56.5 to 57.5 V", "✖ Fail"])
        self.assertEqual(self.cells(6)[1], "Not measured")
        self.assertIn("3 other serials in this work order have the same problem.", d.suggestion.toPlainText())
        self.assertIn("Why: Cutoff 56.295 V", d.why.toPlainText())
        self.assertIn("attempt 2 of 2", d.line.text())
        self.assertFalse(d.bench_log.isVisible())
        self.assertIn("kept on the bench", d.log_note.text())
        d.history.setCurrentRow(1)
        self.assertIn("attempt 1 of 2", d.line.text())

    def test_pass_not_tested_and_calibration_only(self):
        self.assertIn("This attempt passed", self.open(serial_report(result="pass", attempts=[attempt(1, 1, "pass")])).suggestion.toPlainText())
        d = self.open(serial_report(result=None, attempts=[]))
        self.assertEqual((d.badge.text(), d.why.toPlainText()), ("Not tested", "No test result for this serial yet."))
        self.assertIn("EoL calibration report", self.open(serial_report(result="pass", attempts=[], eol_report_id="r1")).why.toPlainText())

    def test_text_from_ops_is_never_markup(self):
        evil = "<img src=x><b>bold</b>"
        d = self.open(serial_report(product=evil, attempts=[attempt(1, 1, reasons=[evil], suggestion={
            "title": evil, "meaning": evil, "causes": [evil], "steps": [evil], "same_in_work_order": 0})]))
        self.assertEqual(d.suggestion.toPlainText().count(evil), 4)
        self.assertIn(evil, d.why.toPlainText())
        self.assertIn(evil, d.line.text())
        self.assertEqual(d.line.textFormat(), Qt.TextFormat.PlainText)

    def test_a_serial_that_does_not_load_never_shows_the_last_ones_numbers(self):
        self.open(serial_report())
        self.client.error = DashboardError("network", None, "x")
        self.dialog.open_serial(f"{WO}-1-002")
        self.settle()
        self.assertIn("No connection", self.dialog.notice.text())
        self.assertEqual((self.dialog.table.rowCount(), self.dialog.title.text()), (0, f"{WO}-1-002"))
        self.assertFalse(self.dialog.download.isEnabled())

    def test_scanner_enter_presses_nothing_in_the_window(self):
        self.show()
        d = self.open(serial_report(f"{WO}-1-002"))
        QTest.keyClicks(d, "WO-S00473-1-009")
        QTest.keyClick(d, Qt.Key.Key_Return)
        self.assertEqual((d.isVisible(), d.serial), (True, f"{WO}-1-002"))
        self.assertEqual(self.names("serial_pdf"), [])

    def test_serial_pdf(self):
        d = self.open(serial_report())
        with patch.object(jobs.QFileDialog, "getSaveFileName", return_value=(str(self.folder / "s.pdf"), "")) as ask:
            d.download.click()
        self.assertIn(f"{WO}-1-001-test-report.pdf", ask.call_args.args[2])
        self.settle()
        self.assertEqual((self.folder / "s.pdf").read_bytes(), PDF)
        note = d.log_note.text()
        self.assertIn("kept on the bench", note)
        d._load(f"{WO}-1-002")      # Previous / Next
        self.settle()
        self.assertEqual((d.saved.text(), d.log_note.text()), (f"Saved: {self.folder / 's.pdf'}", note))
        self.client.error = DashboardError("network", None, "x")
        with patch.object(jobs.QFileDialog, "getSaveFileName", return_value=(str(self.folder / "t.pdf"), "")):
            d.download.click()
        self.settle()
        self.assertIn("was not saved", d.notice.text())
        self.assertEqual((d.saved.text(), d.log_note.text()), ("", note))

    def test_an_attempt_with_another_result_than_the_serial_is_named(self):
        d = self.open(serial_report(result="pass", attempts=[attempt(3, 3, "pass"), attempt(2, 3, "pass"), attempt(1, 3)]))
        self.assertTrue(d.attempt_line.isHidden())
        d.history.setCurrentRow(1)
        self.assertEqual(d.attempt_line.text(), "This is an earlier attempt. PDI, attempt 2: ✔ Pass.")
        d.history.setCurrentRow(2)
        self.assertEqual((d.badge.text(), d.attempt_line.text()), (
            "✔ Pass", "This is an earlier attempt. PDI, attempt 1: ✖ Fail. This serial overall: ✔ Pass."))
        d = self.open(serial_report(f"{WO}-1-002", result="fail", attempts=[attempt(1, 1, "pass")]))
        self.assertEqual(d.attempt_line.text(), "PDI, attempt 1: ✔ Pass. This serial overall: ✖ Fail.")
        self.open(serial_report(f"{WO}-1-003", result=None, attempts=[]))
        self.assertTrue(d.attempt_line.isHidden())


class ClosingWithAStuckServer(unittest.TestCase):
    SCRIPT = """
import socket, sys, time
from PySide6.QtCore import QCoreApplication
from leanwatts_can.dashboard_client import DashboardClient
from leanwatts_can.test_reports_jobs import LatestJobs
silent = socket.create_server(("127.0.0.1", 0))
client = DashboardClient(f"http://127.0.0.1:{silent.getsockname()[1]}", "lw_test_key_0123456789abcdef", allow_loopback_http=True)
app = QCoreApplication([])
jobs = LatestJobs()
jobs.start_save(sys.argv[1], lambda: client.work_order_test_report_pdf("WO-S00473"), lambda *_: None)
silent.accept()
jobs.close()
"""

    def test_the_process_ends_although_a_download_never_answers(self):
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "x.pdf"
            env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[2]))
            done = subprocess.run([sys.executable, "-c", self.SCRIPT, str(target)], env=env, timeout=25, capture_output=True, text=True)
            self.assertEqual((done.returncode, done.stderr), (0, ""))
            self.assertEqual(list(Path(folder).iterdir()), [])

    def test_no_file_is_written_once_closing_began(self):
        QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as folder:
            gate, ended, runner = threading.Event(), threading.Event(), jobs.LatestJobs()

            def fetch():
                gate.wait(5)
                threading.Timer(0.2, ended.set).start()
                return PDF
            runner.start_save(Path(folder) / "x.pdf", fetch, lambda *_: None)
            runner.close()
            gate.set()
            self.assertTrue(ended.wait(5))
            self.assertEqual(list(Path(folder).iterdir()), [])


class HeldOnThisBench(PdiTestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_the_bench_button_opens_the_stored_readings_of_that_attempt(self):
        bench = self.bench()
        session = bench.session()
        first = bench.run(session)
        bench.run(session, confirm=True)
        client = FakeClient()
        client.serials[OEM] = serial_report(OEM, attempts=[attempt(2, 2, session_id="other", attempt_id="other"),
                                                           attempt(1, 2, session_id=session.id, attempt_id=first.attempt_id)])
        page = trp.TestReportsPage(lambda: client)
        self.addCleanup(page.deleteLater)
        self.addCleanup(page.dispose)
        page.bench_service = lambda: bench.svc
        page.dialog.open_serial(OEM)
        self.assertTrue(pump(self.app, lambda: page.dialog.report is not None))
        self.assertFalse(page.dialog.bench_log.isVisible())     # tested on another bench
        page.dialog.history.setCurrentRow(1)
        self.assertTrue(page.dialog.bench_log.isVisible())
        problems = []
        page.serial_report_requested.connect(problems.append)
        page.dialog.bench_log.click()
        window = page.dialog.findChild(trp.serial_detail_dialog.SerialDetailDialog)
        self.assertEqual(window.current_attempt["id"], first.attempt_id)
        self.assertTrue(window.report_button.isVisible())
        stops = []
        page.is_busy, page.stop_run = lambda: True, lambda: stops.append(1)
        for covering in (page.dialog, window):
            self.assertTrue(pump(self.app, covering.stop_button.isVisible))
            covering.stop_button.click()
        self.assertEqual(len(stops), 2)
        page.is_busy = lambda: False
        window.report_button.click()
        self.assertEqual(problems[0]["session_id"], session.id)
        window.close()
        self.assertFalse(session.ended if hasattr(session, "ended") else False)
        self.assertEqual(len(bench.loads), 2)       # nothing was opened for looking


if __name__ == "__main__":
    unittest.main()
