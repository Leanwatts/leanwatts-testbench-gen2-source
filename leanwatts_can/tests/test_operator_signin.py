"""Operator sign-in: Ops password, Google browser-approve, no local fallback. Fake clients only; no network."""
import os
import tempfile
import time
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from leanwatts_can import theme
from leanwatts_can.dashboard_client import DashboardError
from leanwatts_can.operator_signin import OperatorSignInDialog, SignedInBar, operator_label, sign_in_with_password
from leanwatts_can.pdi.service import Operator
from leanwatts_can.session_store import OperatorStore


class FakeClient:
    def __init__(self, sign_in=None, polls=()):
        self.sign_in = sign_in
        self.polls = list(polls)
        self.calls = []

    def operator_sign_in(self, employee_id, password):
        self.calls.append(("sign_in", employee_id))
        if isinstance(self.sign_in, Exception):
            raise self.sign_in
        return self.sign_in

    def web_sign_in_start(self):
        self.calls.append(("start",))
        return {"request_id": "req12345", "poll_secret": "secret-abcdefgh", "url": "https://ops.example/bench-sign-in#r=req12345&k=zz",
                "expires_at": "2026-12-15T10:05:00Z"}

    def web_sign_in_poll(self, request_id, poll_secret):
        self.calls.append(("poll", request_id, poll_secret))
        answer = self.polls.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def sync_submit(work, deliver):
    try:
        deliver(work(), None)
    except Exception as exc:
        deliver(None, exc)


class SignInTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        theme.load_fonts()
        cls.app.setStyleSheet(theme.STYLESHEET)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.opened = []

    def tearDown(self):
        self.temp.cleanup()

    def dialog(self, client, **kw):
        return OperatorSignInDialog(lambda: client, open_url=self.opened.append, submit=sync_submit, **kw)

    def test_label(self):
        self.assertEqual(operator_label(Operator("Asha", "LW-131", "password")), "Asha (LW-131)")
        self.assertEqual(operator_label(Operator("Ravi", None, "web")), "Ravi")

    def test_password_success_uses_ops_answer(self):
        client = FakeClient({"person": {"name": "Asha Rao", "employee_id": "LW-131"}, "method": "password"})
        result = sign_in_with_password(lambda: client, " LW-131 ", "secret")
        self.assertEqual((result.operator.name, result.operator.employee_id, result.operator.method),
                         ("Asha Rao", "LW-131", "password"))
        self.assertEqual(client.calls, [("sign_in", "LW-131")])

    def test_wrong_password_is_refused_and_never_falls_back_to_local(self):
        client = FakeClient(DashboardError("credentials", 401, "Employee number or password is incorrect."))
        with self.assertRaises(ValueError) as caught:
            sign_in_with_password(lambda: client, "LW-200", "pw-local-1")  # a valid LOCAL login
        self.assertIn("incorrect", str(caught.exception))

    def test_not_eligible_and_throttled_are_refused(self):
        for kind in ("not_eligible", "throttled"):
            client = FakeClient(DashboardError(kind, 403, "This login can't use the testbench."))
            with self.assertRaises(ValueError):
                sign_in_with_password(lambda: client, "LW-200", "pw-local-1")

    def test_nobody_signs_in_when_ops_cannot_be_reached_even_with_a_valid_local_login(self):
        for kind in ("network", "server"):
            client = FakeClient(DashboardError(kind, None, "down"))
            with self.assertRaises(ValueError) as caught:
                sign_in_with_password(lambda: client, "LW-200", "pw-local-1")  # matches a local store entry
            self.assertIn("Ops could not be reached", str(caught.exception))

    def test_dashboard_not_configured_refuses_sign_in(self):
        def provider():
            raise ValueError("no dashboard")
        with self.assertRaises(ValueError) as caught:
            sign_in_with_password(provider, "LW-200", "pw-local-1")
        self.assertIn("not set up", str(caught.exception))

    def test_empty_fields(self):
        with self.assertRaises(ValueError):
            sign_in_with_password(lambda: FakeClient(), "", "")

    def test_dialog_password_flow_accepts_and_clears_password(self):
        client = FakeClient({"person": {"name": "Asha Rao", "employee_id": "LW-131"}, "method": "password"})
        dialog = self.dialog(client)
        dialog.employee.setText("LW-131")
        dialog.password.setText("secret")
        dialog._password_sign_in()
        self.assertEqual(dialog.result(), 1)
        self.assertEqual(dialog.sign_in.operator.method, "password")
        self.assertEqual(dialog.password.text(), "")

    def test_dialog_shows_refusal_and_stays_open(self):
        dialog = self.dialog(FakeClient(DashboardError("credentials", 401, "Employee number or password is incorrect.")))
        dialog.employee.setText("LW-131")
        dialog.password.setText("bad")
        dialog._password_sign_in()
        self.assertIsNone(dialog.sign_in)
        self.assertIn("incorrect", dialog.error.text())
        self.assertTrue(dialog.sign_in_button.isEnabled())

    def test_google_flow_waits_then_allows(self):
        client = FakeClient(polls=[{"state": "waiting"},
                                   {"state": "allowed", "person": {"name": "Meena", "employee_id": None}, "method": "web"}])
        dialog = self.dialog(client)
        dialog._google_start()
        self.assertEqual(dialog.stack.currentIndex(), 1)
        self.assertEqual(len(self.opened), 1)
        self.assertIn("bench-sign-in", self.opened[0])
        dialog._poll()
        self.assertIsNone(dialog.sign_in)
        dialog._poll()
        self.assertEqual((dialog.sign_in.operator.name, dialog.sign_in.operator.method, dialog.sign_in.operator.employee_id),
                         ("Meena", "web", None))
        self.assertEqual(client.calls[1], ("poll", "req12345", "secret-abcdefgh"))

    def test_open_browser_again_and_cancel(self):
        dialog = self.dialog(FakeClient())
        dialog._google_start()
        dialog.reopen_button.click()
        self.assertEqual(len(self.opened), 2)
        dialog.cancel_web_button.click()
        self.assertEqual(dialog.stack.currentIndex(), 0)
        self.assertFalse(dialog._timer.isActive())
        self.assertTrue(dialog.google_button.isEnabled())

    def test_denied_and_expired_return_to_the_form_with_a_message(self):
        for state, text in (("denied", "denied"), ("expired", "expired")):
            dialog = self.dialog(FakeClient(polls=[{"state": state}]))
            dialog._google_start()
            dialog._poll()
            self.assertEqual(dialog.stack.currentIndex(), 0)
            self.assertIn(text, dialog.error.text())
            self.assertIsNone(dialog.sign_in)

    def test_local_expiry_stops_waiting(self):
        now = [1000.0]
        dialog = self.dialog(FakeClient(), clock=lambda: now[0])
        dialog._google_start()
        now[0] += 301
        dialog._poll()
        self.assertEqual(dialog.stack.currentIndex(), 0)
        self.assertIn("expired", dialog.error.text())

    def test_network_blip_while_waiting_keeps_waiting(self):
        dialog = self.dialog(FakeClient(polls=[DashboardError("network", None, "x"), {"state": "waiting"}]))
        dialog._google_start()
        dialog._poll()
        self.assertEqual(dialog.stack.currentIndex(), 1)
        self.assertIn("still trying", dialog.wait_state.text())

    def test_google_start_failure_shows_message(self):
        class Down(FakeClient):
            def web_sign_in_start(self):
                raise DashboardError("network", None, "Could not reach the dashboard")
        dialog = self.dialog(Down())
        dialog._google_start()
        self.assertEqual(dialog.stack.currentIndex(), 0)
        self.assertIn("Could not reach", dialog.error.text())

    def test_signed_in_bar_shows_person_and_sign_out(self):
        bar = SignedInBar(lambda: None)
        self.assertEqual(bar.button.text(), "Sign in")
        from leanwatts_can.operator_signin import SignIn
        bar.set_sign_in(SignIn(Operator("Asha Rao", "LW-131", "password")))
        self.assertIn("Asha Rao (LW-131)", bar.label.text())
        self.assertEqual(bar.button.text(), "Sign out")
        bar.button.click()
        self.assertIsNone(bar.operator)



class EnterKeyTests(unittest.TestCase):
    """Enter in the password box signs in once and never presses another button (reported 17 Dec 2026:
    Enter closed the window). The real app answers on a background thread, so the boxes and buttons
    are disabled when the key reaches the dialog; these tests answer later, the same way."""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def make(self, dialog_class=OperatorSignInDialog):
        self.pending = []
        dialog = dialog_class(lambda: FakeClient({"person": {"name": "Asha Rao", "employee_id": "LW-131"}, "method": "password"}),
                              None, submit=lambda work, deliver: self.pending.append((work, deliver)))
        self.addCleanup(dialog.deleteLater)
        dialog.show()
        dialog.activateWindow()
        QTest.qWaitForWindowActive(dialog)  # focus moves between buttons only in an active window
        dialog.employee.setText("LW-131")
        dialog.password.setText("secret")
        dialog.password.setFocus()
        return dialog

    def test_enter_in_the_password_box_signs_in_once_and_keeps_the_window_open(self):
        dialog = self.make()
        QTest.keyClick(dialog.password, Qt.Key.Key_Return)
        self.app.processEvents()
        self.assertTrue(dialog.isVisible())
        self.assertEqual(dialog.result(), 0)
        self.assertEqual(len(self.pending), 1)

    def test_the_keypad_enter_key_behaves_the_same(self):
        dialog = self.make()
        QTest.keyClick(dialog.password, Qt.Key.Key_Enter)
        self.app.processEvents()
        self.assertTrue(dialog.isVisible())
        self.assertEqual(len(self.pending), 1)

    def test_enter_in_the_employee_box_moves_to_the_password_and_does_not_sign_in(self):
        dialog = self.make()
        dialog.password.clear()
        dialog.employee.setFocus()
        QTest.keyClick(dialog.employee, Qt.Key.Key_Return)
        self.app.processEvents()
        self.assertTrue(dialog.isVisible())
        self.assertEqual(self.pending, [])
        self.assertTrue(dialog.password.hasFocus())

    def test_enter_never_presses_close_google_or_the_other_buttons(self):
        dialog = self.make()
        for button in (dialog.close_button, dialog.google_button, dialog.sign_in_button):
            self.assertFalse(button.autoDefault())
        before = len(self.pending)
        QTest.keyClick(dialog.close_button, Qt.Key.Key_Return)
        self.app.processEvents()
        self.assertTrue(dialog.isVisible())
        self.assertEqual(len(self.pending), before)

    def test_the_answer_arriving_after_enter_still_signs_in(self):
        dialog = self.make()
        QTest.keyClick(dialog.password, Qt.Key.Key_Return)
        work, deliver = self.pending[0]
        deliver(work(), None)
        self.app.processEvents()
        self.assertEqual(dialog.result(), 1)
        self.assertEqual(dialog.sign_in.operator.employee_id, "LW-131")


if __name__ == "__main__":
    unittest.main()
