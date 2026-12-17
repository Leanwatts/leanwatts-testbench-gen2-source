"""Start-up Ops sign-in gate and attribution to the signed-in person. Fake dashboard client; no network, no ports."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PySide6.QtCore import QTimer, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog

from leanwatts_can import current_operator as _co; _co.allow_station_fallback(True)  # tests may use the station identity
from leanwatts_can import current_operator
from leanwatts_can.dashboard_client import DashboardError
from leanwatts_can.gui import CalibrationWindow
from leanwatts_can.operator_signin import SignIn
from leanwatts_can.pdi.service import Operator
from leanwatts_can.startup_gate import QUIT, SETTINGS, GateSignInDialog, run_startup_gate

ASHA = {"person": {"name": "Asha Rao", "employee_id": "LW-131"}, "method": "password"}


class FakeClient:
    def __init__(self, answer):
        self.answer = answer
        self.calls = []

    def operator_sign_in(self, employee_id, password):
        self.calls.append((employee_id, password))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def sync_submit(work, deliver):
    try:
        result, error = work(), None
    except Exception as exc:
        result, error = None, exc
    deliver(result, error)


class FakeSettings:
    def __init__(self, client=None, error=None):
        self._client, self._error = client, error

    def client(self, **_):
        if self._error:
            raise ValueError(self._error)
        return self._client


class FakeWindow:
    def __init__(self, settings):
        self.dashboard_settings = settings


def factory(script):
    """A GateSignInDialog (sync network) driven by `script(dialog)` once it is open; returns the dialogs made."""
    made = []

    def make(provider, parent):
        dialog = GateSignInDialog(provider, None, submit=sync_submit)
        made.append(dialog)
        QTimer.singleShot(0, lambda: script(dialog))
        return dialog
    make.made = made
    return make


def fill(dialog, employee="LW-131", password="secret"):
    dialog.employee.setText(employee)
    dialog.password.setText(password)
    dialog.sign_in_button.click()


class GateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        current_operator.clear()
        self.addCleanup(current_operator.clear)

    def test_success_signs_in_and_sets_the_operator(self):
        client = FakeClient(ASHA)
        make = factory(fill)
        self.assertTrue(run_startup_gate(FakeWindow(FakeSettings(client)), dialog_factory=make))
        self.assertEqual(client.calls, [("LW-131", "secret")])
        self.assertEqual(current_operator.current_operator(),
                         {"id": "LW-131", "name": "Asha Rao", "role": "operator", "enabled": True})

    def test_wrong_password_stays_on_the_gate_then_quit_lets_nobody_in(self):
        client = FakeClient(DashboardError("credentials", 401, "Employee number or password is incorrect."))

        def script(dialog):
            fill(dialog, password="wrong")
            self.assertTrue(dialog.isVisible())
            self.assertIn("incorrect", dialog.error.text())
            dialog.close_button.click()  # Quit
        self.assertFalse(run_startup_gate(FakeWindow(FakeSettings(client)), dialog_factory=factory(script)))
        self.assertFalse(current_operator.is_signed_in())

    def test_enter_in_the_password_box_does_not_press_quit(self):
        """Reported 17 Dec 2026: pressing Enter at the gate closed it. The answer comes from a background
        thread in the real app, so the Sign in button is disabled when the key reaches the dialog."""
        pending = []
        dialog = GateSignInDialog(FakeClient(ASHA), None, submit=lambda work, deliver: pending.append((work, deliver)))
        self.addCleanup(dialog.deleteLater)
        dialog.show()
        dialog.activateWindow()
        QTest.qWaitForWindowActive(dialog)  # focus moves between buttons only in an active window
        dialog.employee.setText("LW-131")
        dialog.password.setText("secret")
        dialog.password.setFocus()
        QTest.keyClick(dialog.password, Qt.Key.Key_Return)
        QApplication.processEvents()
        self.assertTrue(dialog.isVisible())
        self.assertEqual(dialog.result(), 0)
        self.assertEqual(len(pending), 1)
        for button in (dialog.close_button, dialog.settings_button, dialog.google_button):
            self.assertFalse(button.autoDefault())

    def test_unreachable_ops_blocks_and_says_so(self):
        client = FakeClient(DashboardError("network", None, "down"))
        seen = {}

        def script(dialog):
            fill(dialog)
            seen["text"] = dialog.error.text()
            seen["visible"] = dialog.isVisible()
            dialog.close_button.click()
        self.assertFalse(run_startup_gate(FakeWindow(FakeSettings(client)), dialog_factory=factory(script)))
        self.assertTrue(seen["visible"])
        self.assertIn("could not be reached", seen["text"])
        self.assertFalse(current_operator.is_signed_in())

    def test_escape_and_close_do_not_dismiss_the_gate(self):
        def script(dialog):
            dialog.reject()
            dialog.close()
            self.assertTrue(dialog.isVisible())
            self.assertEqual(dialog.close_button.text(), "Quit")
            dialog.close_button.click()
        self.assertFalse(run_startup_gate(FakeWindow(FakeSettings(FakeClient(ASHA))), dialog_factory=factory(script)))

    def test_not_configured_offers_retry_settings_quit_and_never_lets_in(self):
        settings = FakeSettings(error="Set the dashboard address in Settings > Dashboard first.")
        window, steps = FakeWindow(settings), []
        answers = iter([1, SETTINGS, QUIT])  # Retry, Open Settings, Quit
        texts = []

        def notice(_window, text):
            texts.append(text)
            return next(answers)
        self.assertFalse(run_startup_gate(window, notice=notice, settings_step=lambda w: steps.append(w) or True))
        self.assertEqual(len(texts), 3)
        self.assertIn("not set up", texts[0])
        self.assertIn("Settings > Dashboard", texts[0])
        self.assertEqual(steps, [window])
        self.assertFalse(current_operator.is_signed_in())

    def test_settings_then_retry_reaches_the_sign_in_once_configured(self):
        settings = FakeSettings(error="not set")
        window = FakeWindow(settings)

        def configure(_window):
            settings._error, settings._client = None, FakeClient(ASHA)
            return True
        self.assertTrue(run_startup_gate(window, notice=lambda w, t: SETTINGS, settings_step=configure,
                                         dialog_factory=factory(fill)))
        self.assertEqual(current_operator.current_person().employee_id, "LW-131")

    def test_dashboard_settings_button_on_the_sign_in_returns_to_settings(self):
        calls = []
        script_runs = iter([lambda d: d.settings_button.click(), lambda d: d.close_button.click()])
        make = factory(lambda dialog: next(script_runs)(dialog))
        self.assertFalse(run_startup_gate(FakeWindow(FakeSettings(FakeClient(ASHA))), dialog_factory=make,
                                          settings_step=lambda w: calls.append(1) or True))
        self.assertEqual(calls, [1])


class AttributionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        current_operator.clear()
        self.addCleanup(current_operator.clear)

    def test_holder_falls_back_to_the_station_identity_only_when_nobody_signed_in(self):
        self.assertEqual(current_operator.current_operator()["id"], "STATION")
        current_operator.set_current(Operator("Asha Rao", "LW-131", "password"))
        record = current_operator.current_operator()
        self.assertEqual(record, {"id": "LW-131", "name": "Asha Rao", "role": "operator", "enabled": True})
        record["name"] = "changed"
        self.assertEqual(current_operator.current_operator()["name"], "Asha Rao")
        self.assertEqual(current_operator.sign_off_text(), "Asha Rao (LW-131)")
        current_operator.clear()
        self.assertEqual(current_operator.current_operator()["id"], "STATION")

    def test_session_started_after_sign_in_records_that_person_and_sign_out_is_guarded(self):
        with tempfile.TemporaryDirectory() as folder:
            window = CalibrationWindow(Path(folder))
            try:
                current_operator.set_current(Operator("Asha Rao", "LW-131", "password"))
                window._signed_in_changed()
                self.assertIn("Asha Rao (LW-131)", window.user_label.text())
                self.assertFalse(window.sign_out_button.isHidden())
                self.assertEqual(window.pdi_page.signin.operator.employee_id, "LW-131")
                self.assertIn("Asha Rao", window.test_page.identity.operator.text())
                self.assertIn("Asha Rao", window.firmware_page.identity.operator.text())
                with patch("leanwatts_can.session_page.SessionModeDialog") as choice:
                    choice.return_value.exec.return_value = QDialog.DialogCode.Accepted
                    choice.return_value.mode = "independent"
                    window.operator_page._start_session()
                session = window.session_store.active()
                self.assertEqual(session["operator"]["id"], "LW-131")
                self.assertEqual(session["operator"]["name"], "Asha Rao")
                self.assertEqual(window.operator_page._authenticated_operator["id"], "LW-131")
                # an open session blocks Sign out; nobody is signed out and the gate is not shown
                with patch("leanwatts_can.gui.QMessageBox.information") as info, \
                        patch("leanwatts_can.gui.run_startup_gate", side_effect=AssertionError("gate")) as gate:
                    self.assertFalse(window.sign_out())
                    info.assert_called_once()
                    gate.assert_not_called()
                self.assertEqual(current_operator.current_person().employee_id, "LW-131")
                window.session_store.close()
                # idle: Sign out returns to the gate, which signs a different person in
                other = Operator("Ben Roy", "LW-200", "password")

                def gate(_window, **_):
                    current_operator.set_current(other)
                    return True
                with patch("leanwatts_can.gui.run_startup_gate", side_effect=gate):
                    self.assertTrue(window.sign_out())
                self.assertEqual(window.pdi_page.signin.operator.employee_id, "LW-200")
                self.assertIn("Ben Roy", window.user_label.text())
            finally:
                window.close()

    def test_sign_out_then_quit_at_the_gate_closes_the_app(self):
        with tempfile.TemporaryDirectory() as folder:
            window = CalibrationWindow(Path(folder))
            current_operator.set_current(Operator("Asha Rao", "LW-131", "password"))
            window._signed_in_changed()
            with patch("leanwatts_can.gui.run_startup_gate", return_value=False):
                self.assertFalse(window.sign_out())
            self.assertFalse(current_operator.is_signed_in())
            self.assertTrue(window._closing)

    def test_signing_out_from_the_pdi_bar_returns_to_the_gate(self):
        with tempfile.TemporaryDirectory() as folder:
            window = CalibrationWindow(Path(folder))
            try:
                current_operator.set_current(Operator("Asha Rao", "LW-131", "password"))
                window._signed_in_changed()
                with patch.object(window, "sign_out") as out:
                    window.pdi_page.signin.button.click()  # the bar's Sign out
                    QApplication.processEvents()
                    out.assert_called_once()
            finally:
                window.close()


if __name__ == "__main__":
    unittest.main()
