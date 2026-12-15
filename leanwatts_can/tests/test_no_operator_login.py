"""No local operator login: no accounts, no LoginDialog. The only sign-in is the Ops gate (startup_gate.py);
the built-in station identity is only the fallback when nobody has signed in (tests, headless). Fakes only."""
import ast
import json
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from PySide6.QtWidgets import QApplication

from leanwatts_can import current_operator as _co; _co.allow_station_fallback(True)  # tests may use the station identity
import leanwatts_can
from leanwatts_can import eol_report
from leanwatts_can.dashboard_client import DashboardClient
from leanwatts_can.gui import CalibrationWindow
from leanwatts_can.outbox_service import report_body
from leanwatts_can.session_store import SessionStore
from leanwatts_can import current_operator
from leanwatts_can.station_identity import (STATION_OPERATOR, STATION_SIGN_OFF_TEXT, close_foreign_session,
                                            station_operator)
from test_eol_report import SERIAL, pass_attempt, session as eol_session
from test_production_sessions import production_recipe

OLD_OPERATOR = {"id": "OP07", "name": "R. Kumar", "role": "operator", "enabled": True}
RUNTIME_DIR = Path(leanwatts_can.__file__).parent
# Kept in the tree but never imported by the running application.
DEAD_MODULES = {"account_settings.py", "operator_page.py"}


class IdentityTests(unittest.TestCase):
    def test_constant_is_complete_and_copies_are_independent(self):
        self.assertEqual(STATION_OPERATOR, {"id": "STATION", "name": "Station operator", "role": "operator", "enabled": True})
        copy = station_operator()
        copy["name"] = "changed"
        self.assertEqual(station_operator(), STATION_OPERATOR)
        self.assertEqual(STATION_SIGN_OFF_TEXT, "Station operator (STATION)")

    def test_session_store_and_session_reports_accept_it(self):
        with tempfile.TemporaryDirectory() as folder:
            store = SessionStore(folder)
            started = store.start(station_operator(), mode="independent")
            self.assertEqual(started["operator"], STATION_OPERATOR)
            attempt = store.begin_unit("SERIAL", production_recipe(), 1, serial_override=True, station="LW-EOL-01", run_tests=False)
            self.assertEqual(store.active()["units"][0]["operator"], {"id": "STATION", "name": "Station operator", "role": "operator"})
            closed = SessionStore(folder).close()  # reopening records the running attempt as INTERRUPTED
            self.assertEqual(closed["status"], "CLOSED")
            paths = closed["report_paths"]
            for key in ("html", "csv"):
                text = Path(paths[key]).read_text(encoding="utf-8")
                self.assertIn("STATION", text)
                self.assertNotIn("None", text.split("Operator:")[-1][:40] if key == "html" else "")
            self.assertTrue(attempt)

    def test_eol_report_outbox_body_and_dashboard_signoff(self):
        station = station_operator()
        data = eol_session([pass_attempt(operator=dict(station))], operator=dict(station))
        report = eol_report.build_report(data, SERIAL, station="LW-EOL-01",
                                         now_utc=datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc))
        self.assertEqual(report["operator"]["id"], "STATION")
        self.assertIn("Station operator (STATION)", eol_report.render_html(report))
        body = report_body(report, "<html/>", station="LW-EOL-01", generated_at="2026-12-02T10:00:00Z")
        self.assertEqual(body["operator"], "Station operator (STATION)")
        self.assertNotIn("None", body["operator"])
        client = DashboardClient.__new__(DashboardClient)
        client._request = Mock(return_value={"ok": True})
        client.sign_off("WO-S00410", STATION_SIGN_OFF_TEXT, None, "LW-EOL-01")
        self.assertEqual(client._request.call_args.args[2]["operator"], "Station operator (STATION)")


class NoLoginTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        current_operator.clear()  # nobody signed in: the station identity is the fallback

    def test_windows_built_by_tests_never_show_the_gate_but_real_start_up_does(self):
        with tempfile.TemporaryDirectory() as folder, \
                patch("leanwatts_can.gui.run_startup_gate", side_effect=AssertionError("gate in a test window")) as gate:
            window = CalibrationWindow(Path(folder))
            window.close()
            gate.assert_not_called()
        source = (RUNTIME_DIR / "gui.py").read_text(encoding="utf-8")
        main_body = source.split("def main(", 1)[1]
        self.assertIn("window.run_gate()", main_body)  # the real start-up path asks; the constructor does not
        self.assertNotIn("run_gate", source.split("def main(", 1)[0].split("class CalibrationWindow", 1)[1].split("def run_gate", 1)[0])

    def test_runtime_has_no_local_password_check(self):
        for name in ("startup_gate.py", "current_operator.py"):
            text = (RUNTIME_DIR / name).read_text(encoding="utf-8")
            for banned in ("hashlib", "bcrypt", "pbkdf2", "operators.json"):
                self.assertNotIn(banned, text)

    def test_runtime_modules_do_not_reference_login_or_accounts(self):
        offenders = []
        for path in sorted(RUNTIME_DIR.glob("*.py")):
            if path.name in DEAD_MODULES or path.name == "session_store.py":
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                names = []
                if isinstance(node, ast.ImportFrom):
                    names = [alias.name for alias in node.names] + [node.module or ""]
                elif isinstance(node, ast.Name):
                    names = [node.id]
                elif isinstance(node, ast.Attribute):
                    names = [node.attr]
                if any(name in ("LoginDialog", "OperatorStore", "AccountSettings", "account_settings", "accounts_page",
                                "list_operators", "has_accounts") for name in names):
                    offenders.append(f"{path.name}:{node.lineno}")
        self.assertEqual(offenders, [])

    def test_window_constructs_no_login_dialog_and_has_no_accounts_tab(self):
        with tempfile.TemporaryDirectory() as folder, \
                patch("leanwatts_can.account_settings.LoginDialog", side_effect=AssertionError("no login")) as dialog:
            window = CalibrationWindow(Path(folder))
            try:
                tabs = [window.settings_page.tabText(i) for i in range(window.settings_page.count())]
                self.assertNotIn("Operator accounts", tabs)
                self.assertFalse(hasattr(window.test_page.identity, "login"))
                self.assertFalse(hasattr(window.firmware_page.identity, "login"))
                self.assertIn("Station operator", window.test_page.identity.operator.text())
                self.assertEqual(window.test_controller._context.__self__, window.test_controller)
            finally:
                window.close()
            dialog.assert_not_called()

    def test_existing_operators_file_is_ignored_and_kept(self):
        with tempfile.TemporaryDirectory() as folder:
            for content in ('{"schema": 1, "operators": []}', "garbage that is not json"):
                path = Path(folder) / "operators.json"
                path.write_text(content, encoding="utf-8")
                window = CalibrationWindow(Path(folder))
                try:
                    with patch("leanwatts_can.session_page.SessionModeDialog") as choice:
                        choice.return_value.exec.return_value = 1
                        choice.return_value.mode = "independent"
                        window.operator_page._start_session()
                    self.assertEqual(window.session_store.active()["operator"], STATION_OPERATOR)
                    window.session_store.close()
                finally:
                    window.close()
                self.assertEqual(path.read_text(encoding="utf-8"), content)


class UpgradeFrom1116Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def open_old_session(self, folder, *, running):
        store = SessionStore(folder)
        store.start(dict(OLD_OPERATOR), mode="independent")
        if running:
            store.begin_unit("SERIAL", production_recipe(), 1, serial_override=True, run_tests=False)
        return store.active()["session_id"]

    def test_helper_closes_only_a_foreign_session(self):
        with tempfile.TemporaryDirectory() as folder:
            self.assertIsNone(close_foreign_session(SessionStore(folder)))
            store = SessionStore(folder)
            store.start(station_operator())
            self.assertIsNone(close_foreign_session(store))
            self.assertIsNotNone(store.active())

    def sign_in(self, window, employee_id="LW-131", name="Asha Rao"):
        from leanwatts_can.pdi.service import Operator
        current_operator.set_current(Operator(name, employee_id, "password"))
        window._signed_in_changed()

    def tearDown(self):
        current_operator.clear()

    def test_constructing_the_window_closes_nothing_before_sign_in(self):
        with tempfile.TemporaryDirectory() as folder:
            session_id = self.open_old_session(folder, running=True)
            window = CalibrationWindow(Path(folder))
            try:
                self.assertEqual(window.session_store.active()["session_id"], session_id)
            finally:
                window.close()

    def test_open_session_of_another_person_is_closed_after_sign_in_not_relabelled_or_passed(self):
        with tempfile.TemporaryDirectory() as folder:
            session_id = self.open_old_session(folder, running=True)
            window = CalibrationWindow(Path(folder))
            try:
                self.sign_in(window)
                self.assertIsNone(window.session_store.active())
                self.assertIsNone(window.operator_page._session)
                self.assertFalse((Path(folder) / "sessions" / "active.json").exists())
                self.assertIn("started by another person", window.operator_page.detail.text())
                self.assertIn("R. Kumar", window.operator_page.detail.text())
                saved = json.loads((Path(folder) / "sessions" / (session_id + ".json")).read_text(encoding="utf-8"))
                self.assertEqual(saved["status"], "CLOSED")
                self.assertEqual(saved["operator"], OLD_OPERATOR)
                self.assertEqual([unit["outcome"] for unit in saved["units"]], ["INTERRUPTED"])
                self.assertNotIn("PASS", [unit["outcome"] for unit in saved["units"]])
                with patch("leanwatts_can.session_page.SessionModeDialog") as choice:
                    choice.return_value.exec.return_value = 1
                    choice.return_value.mode = "independent"
                    window.operator_page._start_session()
                self.assertEqual(window.session_store.active()["operator"]["id"], "LW-131")
                self.assertNotEqual(window.session_store.active()["session_id"], session_id)
            finally:
                window.close()

    def test_the_same_persons_open_session_is_kept_after_sign_in(self):
        with tempfile.TemporaryDirectory() as folder:
            own = {"id": "LW-131", "name": "Asha Rao", "role": "operator", "enabled": True}
            session_id = SessionStore(folder).start(own, mode="test_only")["session_id"]
            window = CalibrationWindow(Path(folder))
            try:
                self.sign_in(window)
                self.assertEqual(window.session_store.active()["session_id"], session_id)
                self.assertEqual(window.operator_page._session["session_id"], session_id)
                self.assertNotIn("another person", window.operator_page.detail.text())
            finally:
                window.close()

    def test_helper_keeps_only_the_signed_in_persons_session(self):
        with tempfile.TemporaryDirectory() as folder:
            store = SessionStore(folder)
            store.start(station_operator())
            self.assertIsNone(close_foreign_session(store, "STATION"))
            self.assertIsNotNone(close_foreign_session(store, "LW-131"))  # not theirs

    def test_a_failing_close_is_reported_not_raised(self):
        with tempfile.TemporaryDirectory() as folder:
            self.open_old_session(folder, running=False)
            window = CalibrationWindow(Path(folder))
            try:
                with patch("leanwatts_can.gui.close_foreign_session", side_effect=ValueError("disk full")):
                    self.sign_in(window)
                self.assertIn("disk full", window.operator_page.detail.text())
            finally:
                window.close()


if __name__ == "__main__":
    unittest.main()
