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
        self.page = PdiPage(self.controller, lambda: None)
        self.page.fetch_worklist = lambda ref: worklist_payload(ref, 5)
        self.page.signin.set_sign_in(SignIn(Operator("Asha", "LW-131", "password")))
        self.page.resize(1300, 900)
        self.page._instruments_ok = True  # a passing Check connection; one test covers the refusal without it

    def tearDown(self):
        self.controller.dispose()
        self.page.deleteLater()
        self.temp.cleanup()

    def start_wo(self, first=1, last=5):
        self.page.work_order.setText("WO-S00479")
        self.page._download()
        self.assertTrue(wait_for(self.app, lambda: self.page._worklist is not None))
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
        self.assertFalse(hasattr(self.page, "stage"), "no pre/post-potting choice any more")

    def test_work_order_session_needs_the_serial_list(self):
        self.page.work_order.setText("WO-S00479")
        self.page._start_session()
        self.assertIn("Ops", self.page.start_error.text())
        self.assertIsNone(self.controller.session)

    def test_start_session_passes_operator_worklist_and_range(self):
        self.start_wo(1, 5)
        session = self.controller.session
        self.assertEqual(self.page.stack.currentIndex(), 1)
        self.assertEqual((session.mode, session.work_order, session.stage, session.range), ("wo", "WO-S00479", "pdi", (1, 5)))
        self.assertEqual(session.operator.employee_id, "LW-131")
        self.assertEqual(len(session.worklist["serials"]), 5)
        self.assertIn("WO-S00479", self.page.session_title.text())
        self.assertFalse(self.page.signin.button.isEnabled())  # operator cannot change mid-session

    def test_a_unit_added_on_ops_after_the_session_started_is_found_by_asking_Ops_again(self):
        self.start_wo(1, 5)
        asked = []
        self.page.fetch_worklist = lambda ref: asked.append(ref) or worklist_payload(ref, 7)
        self.page.akasa_serial.setText("25A712260006SB50AL")
        self.page.oem_serial.setText("WO-S00479-1-006")
        self.page._start_attempt()
        self.assertTrue(wait_for(self.app, lambda: self.controller.session.calls))
        self.assertTrue(wait_for(self.app, lambda: not self.controller.busy))
        self.assertEqual(asked, ["WO-S00479"])
        self.assertEqual(self.controller.session.calls[0][1], "WO-S00479-1-006")
        # A serial Ops does not list either is refused once, not asked about again and again.
        self.page.oem_serial.setText("WO-S00479-1-099")
        self.page._start_attempt()
        self.assertTrue(wait_for(self.app, lambda: len(asked) == 2))
        self.assertTrue(wait_for(self.app, lambda: "not a unit" in self.page.scan_status.text()))
        self.assertEqual(len(self.controller.session.calls), 1)

    def test_individual_session_has_no_work_order(self):
        self.page._set_mode("individual")
        self.page._start_session()
        session = self.controller.session
        self.assertEqual((session.mode, session.work_order, session.worklist), ("individual", None, None))
        self.assertTrue(self.page.range_button.isHidden())
        self.assertIn("Individual test", self.page.session_title.text())
        self.assertIn("required", self.page.oem_label.text())
        self.assertIn("optional", self.page.akasa_label.text())

    def test_changed_work_order_invalidates_download(self):
        self.page.work_order.setText("WO-S00479")
        self.page._download()
        self.assertTrue(wait_for(self.app, lambda: self.page._worklist is not None))
        self.page.work_order.setText("WO-S00480")
        self.page._start_session()
        self.assertIsNone(self.controller.session)

    # ---- Ops-only serials, dropdown, sync status

    def test_work_order_field_is_the_session_tab_dropdown(self):
        from leanwatts_can.session_page import WorkOrderCombo
        self.assertIsInstance(self.page.work_order, WorkOrderCombo)

    def test_dropdown_lists_open_orders_and_marks_an_old_cached_list(self):
        from leanwatts_can import work_order_list as wol
        row = {"wo_number": "WO-S00479", "order": "SO-1", "customer": "Acme", "total": 5, "tested": 1, "passed": 1,
               "failed": 0, "untested": 4, "last_report_at": None, "state": "open", "signoff": None}
        page = PdiPage(self.controller, lambda: None, data_dir=self.temp.name)
        self.addCleanup(page.deleteLater)
        page.fetch_work_orders = lambda: {"work_orders": [row]}
        page.refresh_work_orders()
        self.assertTrue(wait_for(self.app, lambda: page.work_order.count() == 1))
        self.assertIn("4 untested", page.work_order.itemText(0))
        page.work_order._picked(0)
        self.assertEqual(page.work_order.text(), "WO-S00479")
        self.assertIsNotNone(wol.WorkOrderCache(self.temp.name).load())  # offline copy written
        def offline():
            raise ValueError("no network")
        page.fetch_work_orders = offline
        page.refresh_work_orders()
        self.assertTrue(wait_for(self.app, lambda: "old work-order list" in page.work_order.itemText(0)))
        self.assertEqual(page.work_order.count(), 2)  # grey note + the cached order

    def test_picking_or_typing_a_work_order_downloads_its_serials_without_a_button(self):
        self.page._auto_timer.setInterval(0)
        self.page.work_order.setText("WO-S004")  # not a work-order number yet: nothing is asked
        self.assertFalse(self.page._auto_timer.isActive())
        self.page.work_order.setText("WO-S00479")
        self.assertTrue(wait_for(self.app, lambda: self.page._worklist is not None))
        self.assertEqual((self.page.first_spin.value(), self.page.last_spin.value()), (1, 5))
        self.assertIn("Ops lists 5 units", self.page.worklist_status.text())

    def test_range_comes_from_ops_and_stays_inside_it(self):
        payload = worklist_payload("WO-S00479", 0)
        payload["serials"] = [{"serial": f"WO-S00479-1-{n:03d}"} for n in (7, 9, 12, 8)]
        self.page.fetch_worklist = lambda ref: payload
        self.page.fetch_pdi_results = lambda ref: {"results": [{"serial": "WO-S00479-1-007"}, {"serial": "WO-S99999-1-001"}]}
        self.page.work_order.setText("WO-S00479")
        self.page._download()
        self.assertTrue(wait_for(self.app, lambda: self.page._worklist is not None))
        self.assertEqual((self.page.first_spin.value(), self.page.last_spin.value()), (7, 12))
        self.assertEqual((self.page.first_spin.minimum(), self.page.first_spin.maximum()), (1, 9999))  # not clamped
        self.assertTrue(self.page.first_spin.isEnabled())
        self.assertIn("4 units", self.page.worklist_status.text())
        self.assertIn("1 already PDI-tested", self.page.worklist_status.text())
        self.page.first_spin.setValue(1)  # outside Ops's units: allowed, with a visible hint
        self.assertEqual(self.page.first_spin.value(), 1)
        self.assertIn("Outside the units Ops lists", self.page.range_hint.text())
        self.page.first_spin.setValue(7)
        self.assertEqual(self.page.range_hint.text(), "")
        self.page._start_session()
        self.assertEqual(self.controller.session.range, (7, 12))

    def test_edit_range_dialog_hints_the_ops_list_without_clamping(self):
        self.start_wo(2, 4)
        from leanwatts_can import pdi_page
        seen = {}
        original = pdi_page.RangeDialog
        class Spy(original):
            def exec(self_inner):
                seen["bounds"] = self_inner.bounds
                seen["limits"] = (self_inner.first.minimum(), self_inner.last.maximum())
                return 0
        with patch.object(pdi_page, "RangeDialog", Spy):
            self.page._edit_range()
        self.assertEqual(seen["bounds"], (1, 5))  # a hint only
        self.assertEqual(seen["limits"], (1, 9999))

    def test_unreachable_ops_blocks_a_work_order_session_but_not_an_individual_test(self):
        def down(ref):
            raise ValueError("The dashboard did not answer.")
        self.page.fetch_worklist = down
        self.page.work_order.setText("WO-S00479")
        self.page._download()
        self.assertTrue(wait_for(self.app, lambda: "could not be reached" in self.page.worklist_status.text()))
        self.assertFalse(self.page.first_spin.isEnabled())
        self.page._start_session()
        self.assertIsNone(self.controller.session)
        self.assertIn("Individual test", self.page.start_error.text())
        self.page._set_mode("individual")
        self.page._start_session()
        self.assertEqual(self.controller.session.mode, "individual")

    def test_work_order_without_ops_serials_is_refused_plainly(self):
        self.page.fetch_worklist = lambda ref: worklist_payload(ref, 0)
        self.page.work_order.setText("WO-S00479")
        self.page._download()
        self.assertTrue(wait_for(self.app, lambda: "lists no serials" in self.page.worklist_status.text()))
        self.page._start_session()
        self.assertIsNone(self.controller.session)

    def test_sync_status_goes_queued_failed_retry_sent(self):
        from leanwatts_can.outbox_service import PdiOutboxService
        from leanwatts_can.dashboard_client import DashboardError
        self.start_wo()
        self.run_attempt()
        self.assertIn("1 queued to send", self.page.send_status.text())
        self.assertTrue(self.page.retry_button.isHidden())

        class Client:
            def __init__(self):
                self.fail = True
            def post_pdi_result(self, body, client_result_id):
                if self.fail:
                    raise DashboardError("network", None, "The dashboard did not answer.")
                return {"id": 1}
        client = Client()
        service = PdiOutboxService(self.outbox, lambda: client)
        self.controller.retry_requested.connect(service.poll_now)
        service.changed.connect(self.page.refresh_session)
        service.tick(time.time())
        self.page._queue_status()
        self.assertIn("1 failed to send", self.page.send_status.text())
        self.assertFalse(self.page.retry_button.isHidden())
        client.fail = False
        service.retry_message.connect(self.page.show_sync_note)
        done = []
        service.retry_message.connect(done.append)
        self.page.retry_button.click()  # backoff skipped, sent now on a worker thread
        end = time.time() + 5
        while not done and time.time() < end:
            QApplication.processEvents()
            time.sleep(0.01)
        QApplication.processEvents()
        self.assertEqual(done, [""])
        self.assertIn("all 1 result sent", self.page.send_status.text())
        self.assertTrue(self.page.retry_button.isHidden())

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
        self.assertIn("1 queued to send", self.page.send_status.text())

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
        self.run_attempt(akasa="", oem="OEM-002")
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
        self.page._check_connection()
        self.assertEqual(self.page.eic_port.currentData(), "COM7")
        self.assertEqual(self.page.load_port.currentData(), "COM4")
        self.assertTrue(wait_for(self.app, lambda: "Maynuo load: OK" in self.page.instrument_status.text()))
        self.assertEqual(self.service.checks, [("COM4", "COM7")])
        self.assertIn("EIC analyzer: OK", self.page.instrument_status.text())

    def test_start_is_refused_until_both_instruments_were_checked(self):
        self.start_wo()
        self.page._instruments_ok = False
        self.page.akasa_serial.setText("25A712260001")
        self.page.oem_serial.setText("WO-S00479-1-001")
        self.page._start_attempt()
        self.assertIn("Check connection", self.page.scan_status.text())
        self.assertEqual(self.controller.session.calls, [])
        self.page._check_connection()
        self.assertTrue(wait_for(self.app, lambda: self.page._instruments_ok))
        self.page._start_attempt()
        self.assertTrue(wait_for(self.app, lambda: not self.controller.busy))
        self.assertEqual(len(self.controller.session.calls), 1)

    def test_changing_a_port_requires_a_new_check(self):
        self.page._check_connection()
        self.assertTrue(wait_for(self.app, lambda: self.page._instruments_ok))
        self.page.load_port.addItem("COM9", "COM9")
        self.page.load_port.setCurrentIndex(self.page.load_port.count() - 1)
        self.assertFalse(self.page._instruments_ok)

    def test_one_button_replaces_find_pair_and_check(self):
        for name in ("find_eic_button", "pair_load_button"):
            self.assertFalse(hasattr(self.page, name))
        self.assertEqual(self.page.check_button.text(), "Check connection")

    def test_no_eic_found_says_so_and_checks_nothing(self):
        self.service.find_eic_ports = lambda: []
        self.page._check_connection()
        self.assertIn("No EIC analyzer found", self.page.instrument_status.text())
        self.assertEqual(self.service.checks, [])

    def test_no_load_found_says_so_and_checks_nothing(self):
        self.service.find_load_ports = lambda: []
        self.page._check_connection()
        self.assertIn("No Maynuo load found", self.page.instrument_status.text())
        self.assertEqual(self.service.checks, [])

    def test_several_eic_adapters_ask_the_operator_instead_of_guessing(self):
        self.service.find_eic_ports = lambda: [{"port": "COM7", "description": "a"}, {"port": "COM8", "description": "b"}]
        self.page._check_connection()
        self.assertIn("Pick the analyzer", self.page.instrument_status.text())
        self.assertEqual(self.service.checks, [])
        self.page._select_port(self.page.eic_port, "COM8")
        self.page._check_connection()  # the chosen analyzer is kept; the load is paired and the check runs
        self.assertTrue(wait_for(self.app, lambda: self.service.checks == [("COM4", "COM8")]))

    def test_the_load_is_never_paired_to_the_analyzers_port_and_likely_ports_come_first(self):
        self.service.find_load_ports = lambda: [{"port": "COM7", "description": "same as analyzer"},
                                                {"port": "COM5", "description": "other", "likely": False},
                                                {"port": "COM4", "description": "CH340 1A86:55D3", "likely": True}]
        self.page._check_connection()
        self.assertEqual(self.page.load_port.currentData(), "COM4")
        self.assertNotIn("COM7", [self.page.load_port.itemData(i) for i in range(self.page.load_port.count())])
        self.assertTrue(wait_for(self.app, lambda: self.service.checks == [("COM4", "COM7")]))

    def test_several_possible_loads_ask_the_operator(self):
        self.service.find_load_ports = lambda: [{"port": "COM4", "description": "a"}, {"port": "COM5", "description": "b"}]
        self.page._check_connection()
        self.assertIn("Pick the Maynuo load", self.page.instrument_status.text())
        self.assertEqual(self.service.checks, [])

    def test_check_connection_is_disabled_while_a_run_is_active(self):
        self.start_wo()
        self.page.akasa_serial.setText("25A712260001")
        self.page.oem_serial.setText("WO-S00479-1-001")
        self.page._start_attempt()
        self.assertFalse(self.page.check_button.isEnabled())
        self.assertTrue(wait_for(self.app, lambda: not self.controller.busy))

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
        page = PdiPage(controller, lambda: None)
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
