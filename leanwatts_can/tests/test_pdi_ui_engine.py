"""The PDI tab driving the real PdiService with the engine's fake instruments (simulated clock). No port, no network."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication

from leanwatts_can import theme
from leanwatts_can.operator_signin import SignIn
from leanwatts_can.outbox import Outbox
from leanwatts_can.pdi.service import Operator
from leanwatts_can.pdi_controller import PdiController
from leanwatts_can.pdi_page import PdiPage
from pdi_ui_fakes import worklist_payload
from test_pdi_support import Bench
from test_pdi_ui_page import wait_for


class ShutdownTests(unittest.TestCase):
    def test_close_waits_for_final_checkpoint_and_runs_once(self):
        from concurrent.futures import Future
        from unittest.mock import Mock

        service = Mock()
        controller = PdiController(lambda: service)
        self.assertIs(controller.service, service)
        future = Future()
        controller._future = future
        controller.dispose()
        service.close.assert_not_called()
        future.set_result(None)
        controller.dispose()
        service.close.assert_called_once_with()


class PdiEngineIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        theme.load_fonts()
        cls.app.setStyleSheet(theme.STYLESHEET)

    def setUp(self):
        guard = patch("serial.Serial", side_effect=AssertionError("a serial port was opened in a test"))
        guard.start()
        self.addCleanup(guard.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.bench = Bench(Path(self.temp.name) / "pdi")
        self.bench.svc.station = "LW-EOL-01"
        self.outbox = Outbox(Path(self.temp.name) / "outbox_pdi")
        self.controller = PdiController(lambda: self.bench.svc, outbox=self.outbox, station_name=lambda: "LW-EOL-01")
        self.addCleanup(self.controller.dispose)
        self.page = PdiPage(self.controller, lambda: None)
        self.page.fetch_worklist = lambda ref: worklist_payload(ref, 100)
        self.page.signin.set_sign_in(SignIn(Operator("Asha Rao", "LW-131", "password")))
        self.page._instruments_ok = True
        self.page.work_order.setText("WO-S00479")
        self.page._download()
        self.assertTrue(wait_for(self.app, lambda: self.page._worklist is not None))
        self.page.first_spin.setValue(1)
        self.page.last_spin.setValue(10)
        self.page._start_session()

    def charger_on(self, kind, text):
        self.bench.loads[-1].switch_charger_on()
        return True

    def run_unit(self, akasa, oem):
        self.page.akasa_serial.setText(akasa)
        self.page.oem_serial.setText(oem)
        with patch.object(PdiPage, "_ask_prompt", side_effect=self.charger_on):
            self.page._start_attempt()
            self.assertTrue(wait_for(self.app, lambda: not self.controller.busy, timeout=30))

    def test_ended_oem_only_session_can_be_downloaded_without_resuming(self):
        from leanwatts_can.pdi_page import PdiReportsPage
        self.run_unit("", "WO-S00479-1-001")
        sid = self.controller.session.id
        self.controller.end_session()
        reports = PdiReportsPage(self.page)
        self.addCleanup(reports.deleteLater)
        reports.refresh()
        self.assertEqual(reports.sessions.currentData(), sid)
        self.assertEqual(reports.formats.count(), 4)
        dest = Path(self.temp.name) / "history.csv"
        with patch.object(self.page, "_save_path", return_value=str(dest)):
            reports.save()
        self.assertIn("WO-S00479-1-001", dest.read_text(encoding="utf-8-sig"))
        self.assertIsNone(self.controller.session)

    def test_engine_phase_names_light_the_four_tiles_and_rows_fill_the_table(self):
        seen = []
        self.controller.phase.connect(lambda name, state: seen.append((name, state)))
        self.run_unit("25A712260001SB50AL", "WO-S00479-1-001")
        self.assertTrue({"ocv", "cv53", "cv55", "cutoff"} <= {name for name, _ in seen}, seen)
        self.assertIn("PASS", self.page.result_banner.text())
        self.assertEqual(self.page.table.item(0, 1).text(), "25A712260001SB50AL")
        self.assertEqual(self.page.table.item(0, 2).text(), "WO-S00479-1-001")
        self.assertEqual(self.page.table.item(0, 8).data(theme.STATUS_ROLE), "PASS")
        self.assertIn("1 of 10", self.page.coverage_label.text())
        self.assertFalse(self.page.efficiency_note.isHidden())
        pending = self.outbox.pending_items()
        self.assertEqual(len(pending), 1)
        body, _ = self.outbox.load_body(pending[0])
        self.assertEqual((body["serial"], body["akasa_serial"], body["result"], body["station"]),
                         ("WO-S00479-1-001", "25A712260001SB50AL", "pass", "LW-EOL-01"))
        self.assertEqual(body["operator"]["employee_id"], "LW-131")
        self.assertIs(body["measurements"]["efficiency_validated"], False)
        self.assertEqual(body["client_result_id"], pending[0].client_report_id)

    def test_unknown_oem_serial_is_refused_before_any_load_command(self):
        self.page.akasa_serial.setText("25A712260001SB50AL")
        self.page.oem_serial.setText("WO-S00479-9-999")
        self.page._start_attempt()  # asks Ops once for a newer list (the unit may have been added after the session began)
        self.assertTrue(wait_for(self.app, lambda: "not a unit" in self.page.scan_status.text()))
        self.assertFalse(self.controller.busy)
        self.assertEqual(self.bench.loads, [])

    def test_save_exit_and_resume_keep_the_session_and_use_the_signed_in_operator(self):
        self.run_unit("25A712260001SB50AL", "WO-S00479-1-001")
        self.page._save_exit()
        self.page.signin.set_sign_in(SignIn(Operator("Meena", "LW-200", "web")))
        self.page.refresh_start()
        asked = []
        from unittest import mock
        from PySide6.QtWidgets import QMessageBox
        with mock.patch.object(QMessageBox, "question", side_effect=lambda *a, **k: asked.append(a[2]) or QMessageBox.StandardButton.No):
            self.page._resume()  # started by LW-131: the next operator must confirm a handover, and may decline
        self.assertIsNone(self.controller.session)
        self.assertIn("Handover cancelled", self.page.start_error.text())
        self.assertIn("Take it over as Meena", asked[0])
        with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            self.page._resume()  # confirmed: Meena carries on under her own name
        self.assertEqual(self.controller.session.operator.employee_id, "LW-200")
        self.page._save_exit()
        self.page.signin.set_sign_in(SignIn(Operator("Same person", "LW-200", "web")))
        self.page._resume()  # the session is Meena's now: resuming as her needs no handover
        self.assertEqual(self.controller.session.operator.employee_id, "LW-200")
        self.assertEqual(self.page.table.rowCount(), 1)

    def test_individual_session_runs_and_sends_nothing(self):
        self.page._save_exit()
        self.page._set_mode("individual")
        self.page._start_session()
        self.assertEqual(self.controller.session.mode, "individual")
        self.run_unit("", "OEM-002")
        self.assertEqual(len(self.outbox.pending_items()), 0)
        self.assertEqual(self.page.table.rowCount(), 1)

    def test_fake_instruments_are_a_simulation_never_pass_and_never_queued(self):
        self.bench.real = False
        self.run_unit("25A712260001SB50AL", "WO-S00479-1-001")
        self.assertIn("SIMULATION", self.page.result_banner.text())
        self.assertNotIn("PASS", self.page.result_banner.text())
        self.assertEqual(self.outbox.pending_items(), [])

    def test_decline_at_the_charger_prompt_leaves_no_pass(self):
        self.page.akasa_serial.setText("25A712260001SB50AL")
        self.page.oem_serial.setText("WO-S00479-1-001")
        with patch.object(PdiPage, "_ask_prompt", return_value=False):
            self.page._start_attempt()
            self.assertTrue(wait_for(self.app, lambda: not self.controller.busy, timeout=30))
        self.assertNotIn("PASS", self.page.result_banner.text())
        # The engine records the declined attempt as REVIEW (and sends it as review, which never marks a unit passed).
        results = [self.outbox.load_body(item)[0]["result"] for item in self.outbox.pending_items()]
        self.assertNotIn("pass", results)


if __name__ == "__main__":
    unittest.main()
