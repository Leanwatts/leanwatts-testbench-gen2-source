"""Review fixes: work-order combo reload loop, unclamped range with hint, Retry off the GUI thread,
person-bound sessions, sign-out reset, validation messages, no station fallback in production. Fakes only."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from PySide6.QtWidgets import QApplication

from leanwatts_can import current_operator
from leanwatts_can.current_operator import NotSignedIn
from leanwatts_can.gui import CalibrationWindow
from leanwatts_can.operator_signin import sign_in_with_password
from leanwatts_can.outbox import Outbox
from leanwatts_can.outbox_service import PdiOutboxService
from leanwatts_can.pdi.service import Operator
from leanwatts_can.pdi_controller import PdiController
from leanwatts_can.pdi_page import PdiPage, RangeDialog, range_hint
from leanwatts_can.worklist import Worklist
from pdi_ui_fakes import FakePdiService, worklist_payload

ROW = {"wo_number": "WO-S00479", "order": "SO-1", "customer": "Acme", "total": 5, "tested": 1, "passed": 1,
       "failed": 0, "untested": 4, "last_report_at": None, "state": "open", "signoff": None}


def pump(seconds, until=lambda: False):
    end = time.time() + seconds
    while time.time() < end and not until():
        QApplication.processEvents()
        time.sleep(0.01)


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def make_page(self, folder):
        controller = PdiController(lambda: FakePdiService(), outbox=Outbox(Path(folder) / "o"), station_name=lambda: "x")
        return PdiPage(controller, lambda: None, data_dir=folder)


class WorkOrderComboLoopTests(Base):
    def test_typing_once_fetches_once_and_keeps_the_worklist(self):
        with tempfile.TemporaryDirectory() as folder:
            page = self.make_page(folder)
            calls = []
            page.fetch_worklist = lambda ref: calls.append(ref) or worklist_payload(ref, 5)
            page.fetch_work_orders = lambda: {"work_orders": [ROW]}
            page._set_mode("wo")
            page.work_order.setText("WO-S00479")
            pump(3.0)
            self.assertEqual(calls, ["WO-S00479"])
            self.assertIsNotNone(page._worklist)

    def test_set_entries_does_not_emit_line_edit_changes(self):
        with tempfile.TemporaryDirectory() as folder:
            page = self.make_page(folder)
            seen = []
            page.work_order.lineEdit().textChanged.connect(seen.append)
            page.work_order.setText("WO-S00479")
            seen.clear()
            page.work_order.set_entries([], "note")
            self.assertEqual(seen, [])
            self.assertEqual(page.work_order.text(), "WO-S00479")

    def test_unchanged_text_does_not_reset_the_worklist(self):
        with tempfile.TemporaryDirectory() as folder:
            page = self.make_page(folder)
            page._set_mode("wo")
            page.work_order.setText("WO-S00479")
            page._auto_timer.stop()
            page._worklist, page._worklist_ref = Worklist.from_contract(worklist_payload("WO-S00479", 3)), "WO-S00479"
            generation = page._worklist_generation
            page._work_order_edited()
            self.assertIsNotNone(page._worklist)
            self.assertEqual(page._worklist_generation, generation)


class RangeTests(Base):
    def load(self, page, count=5, mode="wo"):
        page._set_mode(mode)
        page._worklist_generation += 1
        page._worklist_done(page._worklist_generation, "WO-S00479", Worklist.from_contract(worklist_payload("WO-S00479", count)), 1, "")

    def test_prefilled_from_ops_but_not_clamped_and_hint_shows_outside(self):
        with tempfile.TemporaryDirectory() as folder:
            page = self.make_page(folder)
            self.load(page)
            self.assertEqual((page.first_spin.value(), page.last_spin.value()), (1, 5))
            self.assertEqual(page.range_hint.text(), "")
            page.last_spin.setValue(250)  # beyond Ops's units: allowed, but visibly flagged
            self.assertEqual(page.last_spin.value(), 250)
            self.assertEqual(page.last_spin.maximum(), 9999)
            self.assertIn("Outside the units Ops lists", page.range_hint.text())
            page.last_spin.setValue(4)
            self.assertEqual(page.range_hint.text(), "")

    def test_individual_mode_range_untouched_by_a_worklist_answer(self):
        with tempfile.TemporaryDirectory() as folder:
            page = self.make_page(folder)
            page._set_mode("individual")
            page.first_spin.setValue(7)
            page.last_spin.setValue(70)
            self.load(page, mode="individual")
            self.assertEqual((page.first_spin.value(), page.last_spin.value()), (7, 70))

    def test_edit_range_dialog_allows_any_range_and_warns(self):
        dialog = RangeDialog(1, 5, bounds=(1, 5))
        self.assertEqual((dialog.first.minimum(), dialog.last.maximum()), (1, 9999))
        self.assertEqual(dialog.hint.text(), "")
        dialog.last.setValue(900)
        self.assertEqual(dialog.last.value(), 900)
        self.assertIn("Outside", dialog.hint.text())
        self.assertEqual(range_hint(None, 1, 9999), "")


class RetryTests(Base):
    def test_retry_clears_a_pause_and_sends_off_the_gui_thread(self):
        import threading
        with tempfile.TemporaryDirectory() as folder:
            seen = []
            service = PdiOutboxService(Outbox(Path(folder) / "o"), lambda: None, busy_check=lambda: False)
            service.paused_message = "The API key was refused."
            real_tick = service.tick
            service.tick = lambda now, busy=None: seen.append(threading.current_thread()) or real_tick(now, busy)
            messages = []
            service.retry_message.connect(messages.append)
            self.assertEqual(service.poll_now(), "")
            self.assertEqual(service.paused_message, "")
            pump(5, lambda: messages)
            self.assertEqual(messages, [""])
            self.assertNotEqual(seen[0], threading.main_thread())

    def test_retry_says_why_when_busy_or_paused_again(self):
        with tempfile.TemporaryDirectory() as folder:
            service = PdiOutboxService(Outbox(Path(folder) / "o"), lambda: None, busy_check=lambda: True)
            messages = []
            service.retry_message.connect(messages.append)
            text = service.poll_now()
            self.assertIn("results are sent when it ends", text)
            self.assertEqual(messages, [text])
            service.paused_message = "The API key was refused."
            service._on_finished({"sent": 0, "failed": 0, "dead": 0, "stopped": "paused"})
            self.assertEqual(messages[-1], "The API key was refused.")

    def test_page_shows_the_note(self):
        with tempfile.TemporaryDirectory() as folder:
            page = self.make_page(folder)
            page.controller.open_session(mode="wo", work_order="WO-S00479", first=1, last=5, stage="final",
                                         operator=Operator("A", "LW-1"), worklist=None)
            page.show_sync_note("The API key was refused.")
            self.assertIn("The API key was refused.", page.send_status.text())
            page.show_sync_note("")
            self.assertNotIn("refused.", page.send_status.text())


class ResumeOwnershipTests(Base):
    def test_resume_by_another_employee_needs_a_confirmed_handover_and_keeps_the_owner_until_then(self):
        service = FakePdiService()
        controller = PdiController(lambda: service, outbox=None, station_name=lambda: "x")
        owner = Operator("Ben Roy", "LW-200", "password")
        session = service.open_session(mode="individual", work_order=None, first=1, last=1, stage="final",
                                       operator=owner, worklist=None)
        controller.operator = Operator("Asha Rao", "LW-131", "password")
        with self.assertRaises(ValueError) as caught:
            controller.resume_session(session.id)
        self.assertIn("Started by Ben Roy", str(caught.exception))
        self.assertIn("Confirm the handover", str(caught.exception))
        self.assertEqual(session.operator.employee_id, "LW-200")  # not taken silently
        self.assertIsNone(controller.session)
        self.assertIs(controller.resume_session(session.id, take_over=True), session)  # the confirmed handover
        self.assertEqual(session.operator.employee_id, "LW-131")
        controller.session = None
        session.operator = Operator("Ben Roy", "LW-200", "password")
        controller.operator = Operator("Ben Roy", "LW-200", "password")
        self.assertIs(controller.resume_session(session.id), session)


class SignInMessageTests(unittest.TestCase):
    class Client:
        def __init__(self, error):
            self.error = error

        def operator_sign_in(self, employee_id, password):
            raise self.error

    def test_validation_errors_are_shown_as_they_are(self):
        with self.assertRaisesRegex(ValueError, "^Enter your employee number and password.$"):
            sign_in_with_password(lambda: None, "", "")
        with self.assertRaisesRegex(ValueError, "^That employee number is not valid.$"):
            sign_in_with_password(lambda: self.Client(ValueError("That employee number is not valid.")), "x", "y")

    def test_only_a_missing_client_means_not_set_up(self):
        def provider():
            raise ValueError("Set the dashboard address in Settings > Dashboard first.")
        with self.assertRaisesRegex(ValueError, "not set up"):
            sign_in_with_password(provider, "LW-131", "pw")


class SignOutAndFallbackTests(Base):
    def setUp(self):
        current_operator.clear()
        self.addCleanup(current_operator.clear)
        self.addCleanup(current_operator.allow_station_fallback, True)

    def test_sign_out_clears_the_last_persons_screen_state(self):
        with tempfile.TemporaryDirectory() as folder:
            window = CalibrationWindow(Path(folder))
            try:
                current_operator.set_current(Operator("Asha Rao", "LW-131", "password"))
                window._signed_in_changed()
                window.operator_page.serial.setText("SN123")
                window.operator_page._last_report = "/tmp/report.html"
                window.pdi_page.work_order.setText("WO-S00479")
                window.pdi_page.akasa_serial.setText("AK1")
                with patch("leanwatts_can.gui.run_startup_gate", return_value=False):
                    window.sign_out()
                self.assertEqual(window.operator_page.serial.text(), "")
                self.assertIsNone(window.operator_page._last_report)
                self.assertEqual(window.pdi_page.work_order.text(), "")
                self.assertEqual(window.pdi_page.akasa_serial.text(), "")
                self.assertIsNone(window.pdi_page._worklist)
            finally:
                window.close()

    def test_an_exception_in_the_gate_exits_cleanly(self):
        with tempfile.TemporaryDirectory() as folder:
            window = CalibrationWindow(Path(folder))
            current_operator.set_current(Operator("Asha Rao", "LW-131", "password"))
            window._signed_in_changed()
            with patch("leanwatts_can.gui.run_startup_gate", side_effect=RuntimeError("boom")):
                self.assertFalse(window.sign_out())
            self.assertTrue(window._closing)
            self.assertFalse(current_operator.is_signed_in())

    def test_without_sign_in_nothing_starts_in_production_mode(self):
        current_operator.allow_station_fallback(False)
        with self.assertRaises(NotSignedIn):
            current_operator.current_operator()
        self.assertIsNone(current_operator.current_operator_or_none())
        with tempfile.TemporaryDirectory() as folder:
            window = CalibrationWindow(Path(folder))
            try:
                with patch("leanwatts_can.session_page.SessionModeDialog") as choice:
                    choice.return_value.exec.return_value = 1
                    choice.return_value.mode = "independent"
                    window.operator_page._start_session()
                self.assertIsNone(window.session_store.active())
                self.assertIn("Sign in", window.operator_page.detail.text())
                from leanwatts_can.workspace_identity import resolve_operator
                with self.assertRaises(ValueError):
                    resolve_operator(window)
                self.assertEqual(window.test_page.identity.operator.text(), "Not signed in")
                self.assertEqual(window.firmware_page.identity.operator.text(), "Not signed in")
            finally:
                window.close()


if __name__ == "__main__":
    unittest.main()
