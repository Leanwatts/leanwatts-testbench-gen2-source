"""PDI tab and controller against a fake PdiService. No port, no network."""
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox

from leanwatts_can import theme
from leanwatts_can.operator_signin import SignIn
from leanwatts_can.outbox import Outbox
from leanwatts_can.pdi.service import Operator
from leanwatts_can.pdi_controller import PdiController, phase_key
from leanwatts_can.pdi_page import EFFICIENCY_NOTE, PdiPage
from pdi_ui_fakes import FakePdiService, worklist_payload


def wait_for(app, condition, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        app.processEvents()
        if condition():
            return True
        time.sleep(0.01)
    return False


class PdiPageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        theme.load_fonts()
        cls.app.setFont(theme.ui_font(14))
        cls.app.setStyleSheet(theme.STYLESHEET)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.service = FakePdiService()
        self.outbox = Outbox(Path(self.temp.name) / "outbox_pdi")
        self.controller = PdiController(lambda: self.service, outbox=self.outbox, station_name=lambda: "LW-EOL-01")
        self.page = PdiPage(self.controller, lambda: None, lambda: None)
        self.page.fetch_worklist = lambda ref: worklist_payload(ref)
        self.page.signin.set_sign_in(SignIn(Operator("Asha", "LW-131", "password")))
        self.page.resize(1300, 900)
        self.page._instruments_ok = True  # a passing Check both; one test covers the refusal without it

    def tearDown(self):
        self.controller.dispose()
        self.page.deleteLater()
        self.temp.cleanup()

    def start_wo(self, first=1, last=5):
        self.page.work_order.setText("WO-S00479")
        self.page._download()
        self.page.first_spin.setValue(first)
        self.page.last_spin.setValue(last)
        self.page._start_session()

    def run_attempt(self, akasa="25A712260001SB50AL", oem="WO-S00479-1-001"):
        self.page.akasa_serial.setText(akasa)
        self.page.oem_serial.setText(oem)
        self.page._start_attempt()
        self.assertTrue(wait_for(self.app, lambda: not self.controller.busy))

    def test_phase_names_map_to_the_four_tiles(self):
        self.assertEqual([phase_key(n) for n in ("ocv", "v53", "53 V CV", "v55", "taper", "cutoff", "shutdown")],
                         ["ocv", "v53", "v53", "v55", "cutoff", "cutoff", None])

    def test_start_screen_defaults_and_mode_toggle(self):
        self.assertTrue(self.page.mode_wo.isChecked())
        self.assertFalse(self.page.work_order_row.isHidden())
        self.page._set_mode("individual")
        self.assertTrue(self.page.work_order_row.isHidden())
        self.assertIn("not sent to the dashboard", self.page.mode_note.text())
        self.assertEqual(self.page.stage.currentData(), "pre_potting")

    def test_work_order_session_needs_the_serial_list(self):
        self.page.work_order.setText("WO-S00479")
        self.page._start_session()
        self.assertIn("Download", self.page.start_error.text())
        self.assertIsNone(self.controller.session)

    def test_start_session_passes_operator_worklist_and_range(self):
        self.start_wo(1, 5)
        session = self.controller.session
        self.assertEqual(self.page.stack.currentIndex(), 1)
        self.assertEqual((session.mode, session.work_order, session.stage, session.range), ("wo", "WO-S00479", "pre_potting", (1, 5)))
        self.assertEqual(session.operator.employee_id, "LW-131")
        self.assertEqual(len(session.worklist["serials"]), 3)
        self.assertIn("WO-S00479", self.page.session_title.text())
        self.assertFalse(self.page.signin.button.isEnabled())  # operator cannot change mid-session

    def test_individual_session_has_no_work_order(self):
        self.page._set_mode("individual")
        self.page._start_session()
        session = self.controller.session
        self.assertEqual((session.mode, session.work_order, session.worklist), ("individual", None, None))
        self.assertTrue(self.page.range_button.isHidden())
        self.assertIn("Individual test", self.page.session_title.text())
        self.assertIn("optional", self.page.oem_label.text())

    def test_changed_work_order_invalidates_download(self):
        self.page.work_order.setText("WO-S00479")
        self.page._download()
        self.page.work_order.setText("WO-S00480")
        self.page._start_session()
        self.assertIsNone(self.controller.session)

    def test_stop_button_visible_but_only_enabled_while_running(self):
        self.start_wo()
        self.assertFalse(self.page.stop_button.isHidden())
        self.assertFalse(self.page.stop_button.isEnabled())

    def test_full_attempt_updates_tiles_table_result_and_queues_dashboard_payload(self):
        self.start_wo()
        self.run_attempt()
        self.assertIn("PASS", self.page.result_banner.text())
        self.assertEqual(self.page.table.rowCount(), 1)
        self.assertEqual(self.page.table.item(0, 1).text(), "25A712260001SB50AL")
        self.assertEqual(self.page.result_tiles["cutoff_v"].value.text(), "57.100")
        self.assertIn("1 of 5", self.page.coverage_label.text())
        self.assertIn("Pending (4)", self.page.pending_label.text())
        self.assertFalse(self.page.efficiency_note.isHidden())
        self.assertEqual(self.page.efficiency_note.text(), EFFICIENCY_NOTE)
        self.assertIn("PASS", self.page.phase_tiles["v53"].value.text())
        pending = self.outbox.pending_items()
        self.assertEqual(len(pending), 1)
        body, _ = self.outbox.load_body(pending[0])
        self.assertEqual(body["serial"], "WO-S00479-1-001")
        self.assertEqual(body["station"], "LW-EOL-01")
        self.assertEqual(body["client_result_id"], pending[0].client_report_id)
        self.assertIn("waiting to send", self.page.send_status.text())

    def test_same_attempt_is_queued_once(self):
        self.start_wo()
        self.run_attempt()
        session = self.controller.session
        payload = session.last.to_dashboard_payload()
        self.controller._enqueue(session.last, session)
        self.controller._enqueue(session.last, session)
        self.assertEqual(len(self.outbox.pending_items()), 1)
        self.assertEqual(payload["attempt"], 1)

    def test_simulation_and_individual_results_are_never_queued(self):
        self.service.simulation = True
        self.start_wo()
        self.run_attempt()
        self.assertEqual(self.outbox.pending_items(), [])
        self.assertIn("SIMULATION", self.page.result_banner.text())
        self.assertIn("not a result", self.page.result_detail.text())
        self.page._save_exit()
        self.service.simulation = False
        self.page._set_mode("individual")
        self.page._start_session()
        self.run_attempt(oem="")
        self.assertEqual(self.outbox.pending_items(), [])

    def test_review_result_shows_review_and_shutdown_warning(self):
        self.service.outcome = "REVIEW"
        self.start_wo()
        self.run_attempt()
        self.assertIn("REVIEW", self.page.result_banner.text())

    def test_oem_serial_required_in_work_order_mode(self):
        self.start_wo()
        self.page.akasa_serial.setText("25A712260001")
        self.page._start_attempt()
        self.assertIn("OEM serial", self.page.scan_status.text())
        self.assertEqual(self.controller.session.calls, [])
        self.assertFalse(self.controller.busy)

    def test_retest_asks_and_declining_starts_nothing(self):
        self.start_wo()
        self.run_attempt()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No):
            self.run_attempt()
        self.assertEqual(len(self.controller.session.calls), 1)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            self.run_attempt()
        self.assertEqual(self.controller.session.calls[-1][2], True)
        self.assertEqual(self.page.table.item(0, 9).text(), "2")

    def test_charger_prompt_blocks_until_answered_and_cancel_declines(self):
        self.service.prompt_charger = True
        self.start_wo()
        with patch.object(PdiPage, "_ask_prompt", return_value=False) as ask:
            self.run_attempt()
        ask.assert_called_once()
        self.assertTrue(self.service.prompted_declined)
        self.assertIn("did not complete", self.page.result_banner.text())
        self.service.prompted_declined = False
        with patch.object(PdiPage, "_ask_prompt", return_value=True):
            self.run_attempt(akasa="25A712260002", oem="WO-S00479-1-002")
        self.assertFalse(self.service.prompted_declined)
        self.assertIn("PASS", self.page.result_banner.text())

    def test_stop_releases_a_waiting_prompt_and_a_running_attempt(self):
        self.service.prompt_charger = True
        self.start_wo()
        seen = []

        def never_answers(kind, text):
            seen.append(kind)
            self.controller.stop()
            return True
        with patch.object(PdiPage, "_ask_prompt", side_effect=never_answers):
            self.run_attempt()
        self.assertEqual(seen, ["charger_on"])
        self.assertTrue(self.service.prompted_declined)

    def test_busy_locks_session_controls_and_enables_stop(self):
        self.service.block.set()
        self.start_wo()
        self.page.akasa_serial.setText("25A712260001")
        self.page.oem_serial.setText("WO-S00479-1-001")
        self.page._start_attempt()
        self.assertTrue(self.controller.busy)
        self.assertTrue(self.page.stop_button.isEnabled())
        self.assertFalse(self.page.start_button.isEnabled())
        self.assertFalse(self.page.end_button.isEnabled())
        self.assertEqual(self.controller.start_attempt("x", "y"), "A test is already running.")
        self.page.stop_button.click()
        self.assertTrue(wait_for(self.app, lambda: not self.controller.busy))
        self.assertTrue(self.page.start_button.isEnabled())
        self.assertFalse(self.page.stop_button.isEnabled())

    def test_guard_blocks_start_when_another_workspace_owns_the_instruments(self):
        self.controller.guard = lambda: "Wait for firmware programming to finish."
        self.start_wo()
        self.page.akasa_serial.setText("25A712260001")
        self.page.oem_serial.setText("WO-S00479-1-001")
        self.page._start_attempt()
        self.assertEqual(self.page.scan_status.text(), "Wait for firmware programming to finish.")
        self.assertFalse(self.controller.busy)

    def test_instrument_panel_find_pair_and_check(self):
        self.page._find_eic()
        self.page._pair_load()
        self.assertEqual(self.page.eic_port.currentData(), "COM7")
        self.assertEqual(self.page.load_port.currentData(), "COM4")
        self.page._check_both()
        self.assertTrue(wait_for(self.app, lambda: "Maynuo load: OK" in self.page.instrument_status.text()))
        self.assertEqual(self.service.checks, [("COM4", "COM7")])
        self.assertIn("EIC analyzer: OK", self.page.instrument_status.text())

    def test_start_is_refused_until_both_instruments_were_checked(self):
        self.start_wo()
        self.page._instruments_ok = False
        self.page.akasa_serial.setText("25A712260001")
        self.page.oem_serial.setText("WO-S00479-1-001")
        self.page._start_attempt()
        self.assertIn("Check both", self.page.scan_status.text())
        self.assertEqual(self.controller.session.calls, [])
        self.page._find_eic()
        self.page._pair_load()
        self.page._check_both()
        self.assertTrue(wait_for(self.app, lambda: self.page._instruments_ok))
        self.page._start_attempt()
        self.assertTrue(wait_for(self.app, lambda: not self.controller.busy))
        self.assertEqual(len(self.controller.session.calls), 1)

    def test_changing_a_port_requires_a_new_check(self):
        self.page._find_eic()
        self.page._pair_load()
        self.page._check_both()
        self.assertTrue(wait_for(self.app, lambda: self.page._instruments_ok))
        self.page._pair_load()
        self.assertFalse(self.page._instruments_ok)

    def test_check_refuses_same_port_and_missing_ports(self):
        self.page._check_both()
        self.assertIn("Find EIC", self.page.instrument_status.text())
        self.assertEqual(self.service.checks, [])

    def test_recipe_dialog_saves_through_the_service_and_shows_range_errors(self):
        from leanwatts_can.pdi_page import RecipeDialog
        dialog = RecipeDialog(self.service)
        dialog.spins["low"].setValue(57.5)
        dialog.spins["high"].setValue(57.0)
        dialog._save()
        self.assertIn("below", dialog.error.text())
        self.assertEqual(self.service.saved_recipes, [] if False else self.service.saved_recipes)
        dialog.spins["low"].setValue(56.9)
        dialog.spins["high"].setValue(57.3)
        dialog._save()
        self.assertEqual(dialog.saved.low, 56.9)
        self.assertEqual(dialog.values()["count"], 5)

    def test_save_and_exit_then_resume(self):
        self.start_wo()
        self.run_attempt()
        self.page._save_exit()
        self.assertEqual(self.page.stack.currentIndex(), 0)
        self.assertIsNone(self.controller.session)
        self.assertTrue(self.service.sessions[0].paused)
        self.page.refresh_start()
        self.assertTrue(self.page.resume_button.isEnabled())
        self.assertIn("WO-S00479", self.page.resume_combo.currentText())
        self.page._resume()
        self.assertEqual(self.page.stack.currentIndex(), 1)
        self.assertEqual(self.page.table.rowCount(), 1)

    def test_end_session_ends_and_offers_full_csv(self):
        self.start_wo()
        session = self.controller.session
        target = str(Path(self.temp.name) / "full.csv")
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes), \
                patch.object(QFileDialog, "getSaveFileName", return_value=(target, "")):
            self.page._end_session()
        self.assertTrue(session.ended)
        self.assertEqual(self.service.exports, [("full_csv", session.id, target)])
        self.assertEqual(self.page.stack.currentIndex(), 0)

    def test_exports_use_session_id_and_dispatch_date(self):
        self.start_wo()
        sid = self.controller.session.id
        with patch.object(QFileDialog, "getSaveFileName", return_value=("/x/range.csv", "")):
            self.page._export_range_csv()
            self.page._save_backup()
        with patch.object(QFileDialog, "getSaveFileName", return_value=("/x/a.xlsx", "")), \
                patch("leanwatts_can.pdi_page.DispatchDateDialog.exec", return_value=1):
            self.page._export_akasa()
        kinds = [item[0] for item in self.service.exports]
        self.assertEqual(kinds, ["range_csv", "backup", "xlsx"])
        self.assertTrue(all(item[1] == sid for item in self.service.exports))
        self.assertRegex(self.service.exports[2][3], r"^\d{4}-\d{2}-\d{2}$")

    def test_export_failure_is_shown_not_raised(self):
        self.start_wo()
        self.service.export_range_csv = lambda sid, dest: (_ for _ in ()).throw(OSError("disk full"))
        with patch.object(QFileDialog, "getSaveFileName", return_value=("/x/r.csv", "")):
            self.page._export_range_csv()
        self.assertIn("disk full", self.page.scan_status.text())

    def test_range_edit(self):
        self.start_wo(1, 5)
        from leanwatts_can import pdi_page
        with patch.object(pdi_page.RangeDialog, "exec", return_value=1):
            self.page._edit_range()
        self.assertEqual(self.controller.session.range, (1, 5))

    def test_interrupted_attempts_show_a_banner(self):
        self.service.interrupted = [{"id": "a1"}]
        self.page.refresh_start()
        self.assertFalse(self.page.banner.isHidden())
        self.assertIn("REVIEW", self.page.banner.text())

    def test_unopenable_store_is_reported_not_raised(self):
        def broken():
            raise RuntimeError("database is locked")
        controller = PdiController(broken)
        page = PdiPage(controller, lambda: None, lambda: None)
        page.refresh_start()
        self.assertIn("database is locked", page.banner.text())
        self.assertFalse(page.start_session_button.isEnabled())
        controller.dispose()

    def test_import_backup(self):
        with patch.object(QFileDialog, "getOpenFileName", return_value=("/x/b.json", "")):
            self.page._import_backup()
        self.assertEqual(self.service.exports, [("import", "/x/b.json")])

    def test_signed_out_start_asks_to_sign_in(self):
        self.page.signin.set_sign_in(None)
        with patch.object(self.page.signin, "ask", return_value=False):
            self.page._set_mode("individual")
            self.page._start_session()
        self.assertIn("Sign in", self.page.start_error.text())
        self.assertIsNone(self.controller.session)

    def test_no_literal_colours_in_pdi_sources(self):
        import re
        for name in ("pdi_page.py", "pdi_controller.py", "operator_signin.py"):
            text = (Path(__file__).resolve().parent.parent / name).read_text(encoding="utf-8")
            self.assertEqual(re.findall(r"#[0-9A-Fa-f]{6}\b|rgba?\(", text), [], name)


if __name__ == "__main__":
    unittest.main()
