"""The PDI live test screen: stage rail, hero tiles, trace and the finish state. Fakes only; no port, no network."""
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication

from leanwatts_can import theme
from leanwatts_can.operator_signin import SignIn
from leanwatts_can.outbox import Outbox
from leanwatts_can.pdi.service import Operator
from leanwatts_can.pdi_controller import PHASES, PdiController
from leanwatts_can.pdi_page import EFFICIENCY_NOTE, PdiPage
from leanwatts_can.pdi_trace import MAX_POINTS, PdiTrace, TraceBuffer
from pdi_ui_fakes import FakeAttemptResult, FakePdiService, worklist_payload


def wait_for(app, condition, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        app.processEvents()
        if condition():
            return True
        time.sleep(0.01)
    return False


class LiveLayoutTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        theme.load_fonts()
        cls.app.setFont(theme.ui_font(14))
        cls.app.setStyleSheet(theme.STYLESHEET)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.service = FakePdiService()
        self.controller = PdiController(lambda: self.service, outbox=Outbox(Path(self.temp.name) / "o"),
                                        station_name=lambda: "LW-EOL-01")
        self.page = PdiPage(self.controller, lambda: None)
        self.page.fetch_worklist = lambda ref: worklist_payload(ref, 5)
        self.page.signin.set_sign_in(SignIn(Operator("Asha", "LW-131", "password")))
        self.page.resize(1366, 768)
        self.page._instruments_ok = True
        self.page.work_order.setText("WO-S00479")
        self.page._download()
        self.assertTrue(wait_for(self.app, lambda: self.page._worklist is not None))
        self.page.first_spin.setValue(1)
        self.page.last_spin.setValue(5)
        self.page._start_session()

    def tearDown(self):
        self.page.trace.stop()
        self.controller.dispose()
        self.page.deleteLater()
        self.temp.cleanup()

    def result(self, outcome="FAIL", **kw):
        res = FakeAttemptResult(outcome, 1, **kw)
        res.measurements.update({"ocv_v": 56.560, "cutoff_v": 56.527, "peak_a": 25.021})
        return res

    # ---- stage rail
    def test_rail_has_four_cells_waiting_then_running_then_done_with_results(self):
        page = self.page
        self.assertEqual(list(page.phase_tiles), list(PHASES))
        for cell in page.phase_tiles.values():
            self.assertEqual(cell.state, "WAITING")
            self.assertIn("WAITING", cell.value.text())
        page._on_phase("ocv", "running")
        self.assertEqual(page.phase_tiles["ocv"].state, "RUNNING")
        self.assertIn("0:00", page.phase_tiles["ocv"].value.text())
        page._on_reading({"v": 56.56, "a": 0.0})
        self.assertEqual(page.phase_tiles["ocv"].result.text(), "56.560 V")
        page._on_phase("ocv", "done")
        self.assertEqual(page.phase_tiles["ocv"].state, "PASS")
        self.assertIn("PASS", page.phase_tiles["ocv"].value.text())
        self.assertEqual(page.phase_tiles["ocv"].result.text(), "56.560 V")
        self.assertEqual(page.phase_tiles["v53"].state, "WAITING")

    def test_ocv_card_keeps_the_accepted_value_while_the_later_tests_run(self):
        """The OCV card shows the accepted (stable average) value as soon as the stage is done, and the
        readings of the loaded stages must never overwrite it."""
        page = self.page
        page._on_phase("ocv", "running")
        for volts in (57.031, 57.034, 57.036, 57.040, 57.044):   # live open-circuit samples; the last one is not the accepted value
            page._on_reading({"v": volts, "a": 0.0})
        page._on_final("ocv", 57.037)                              # the engine's accepted average
        page._on_phase("ocv", "done")
        self.assertEqual(page.phase_tiles["ocv"].result.text(), "57.037 V")
        page._on_reading({"v": 56.20, "a": 0.4})                   # readings while the load is switched on, before test 2 starts
        self.assertEqual(page.phase_tiles["ocv"].result.text(), "57.037 V")
        for name, volts, amps in (("cv53", 53.0, 24.8), ("cv55", 55.0, 24.9), ("cutoff", 56.9, 0.1)):
            page._on_phase(name, "running")
            page._on_reading({"v": volts, "a": amps})
            self.assertEqual(page.phase_tiles["ocv"].result.text(), "57.037 V", name)
            page._on_phase(name, "done")
        page._on_finished(self.result("PASS"), "")
        self.assertEqual(page.phase_tiles["ocv"].result.text(), "56.560 V")  # the final value is the attempt's recorded OCV

    def test_ocv_card_is_not_changed_by_readings_between_ocv_and_the_next_test(self):
        page = self.page
        page._on_phase("ocv", "running")
        page._on_reading({"v": 57.0, "a": 0.0})
        page._on_phase("ocv", "done")
        page._on_reading({"v": 12.3, "a": 0.0})
        self.assertEqual(page.phase_tiles["ocv"].result.text(), "57.000 V")

    def test_running_timer_text_advances(self):
        page = self.page
        page._on_phase("cv53", "running")
        page._stage_started["v53"] -= 65
        page._tick_stage()
        self.assertIn("1:05", page.phase_tiles["v53"].value.text())

    def test_failed_attempt_marks_the_cutoff_cell_fail_and_keeps_the_others_pass(self):
        page = self.page
        for name in ("ocv", "cv53", "cv55", "cutoff"):
            page._on_phase(name, "running")
            page._on_phase(name, "done")
        page._on_finished(self.result("FAIL", reasons=["Cutoff 56.527 V outside 56.8 to 57.2 V."]), "")
        self.assertEqual(page.phase_tiles["cutoff"].state, "FAIL")
        self.assertIn("FAIL", page.phase_tiles["cutoff"].value.text())
        self.assertEqual([page.phase_tiles[k].state for k in ("ocv", "v53", "v55")], ["PASS"] * 3)
        self.assertEqual(page.phase_tiles["cutoff"].result.text(), "56.527 V")

    def test_failure_while_a_stage_runs_blames_that_stage(self):
        page = self.page
        page._on_phase("ocv", "running")
        page._on_phase("ocv", "done")
        page._on_phase("cv53", "running")
        page._on_finished(self.result("REVIEW"), "")
        self.assertEqual(page.phase_tiles["v53"].state, "REVIEW")

    def test_simulation_never_shows_green_pass_cells(self):
        page = self.page
        page._on_phase("ocv", "running")
        page._on_phase("ocv", "done")
        page._on_finished(self.result("PASS", simulation=True), "")
        self.assertEqual(page.phase_tiles["ocv"].state, "SIMULATION")

    # ---- hero tiles
    def test_hero_tiles_update_from_readings_and_missing_values_show_a_dash(self):
        page = self.page
        page._on_phase("cv55", "running")
        page._on_reading({"v": 55.02, "a": 17.8, "ac_v": 223.3, "ac_a": 6.9, "ac_w": 1310})
        tiles = page.reading_tiles
        self.assertEqual(tiles["v"].value.text(), "55.020")
        self.assertEqual(tiles["a"].value.text(), "17.800")
        self.assertEqual(tiles["ac_v"].value.text(), "223.3")
        self.assertEqual(tiles["ac_w"].value.text(), "1310")
        self.assertIn("Target 55 V", tiles["v"].sub.text())
        self.assertIn("17.800", tiles["a"].sub.text())
        page._on_reading({"v": 55.0, "a": 25.021})
        self.assertIn("25.021", tiles["a"].sub.text())
        page._on_reading({"v": 55.0, "a": 3.0})
        self.assertIn("25.021", tiles["a"].sub.text())  # peak so far holds
        page._on_reading({"v": None, "a": float("nan")})
        self.assertEqual(tiles["v"].value.text(), "—")
        self.assertEqual(tiles["a"].value.text(), "—")
        self.assertEqual(tiles["ac_v"].value.text(), "—")
        self.assertEqual(tiles["pf"].value.text(), "—")

    def test_hero_value_uses_the_theme_hero_size(self):  # was 84 px; the shared size system sets it to theme.HERO_PX
        self.assertIn(f"{theme.HERO_PX}px", self.page.reading_tiles["v"].value.styleSheet())

    # ---- trace
    def test_trace_buffer_is_bounded_and_ignores_empty_points(self):
        buf = TraceBuffer(max_points=50)
        for i in range(500):
            buf.add(float(i), 55.0, 10.0, "v55")
        self.assertEqual(len(buf), 50)
        self.assertFalse(buf.add(501.0, None, float("nan"), "v55"))
        self.assertEqual(len(buf), 50)
        self.assertGreater(MAX_POINTS, 100)

    def test_trace_buffer_drops_points_older_than_the_window(self):
        buf = TraceBuffer(window_s=60)
        for i in range(0, 200, 10):
            buf.add(float(i), 55.0, 1.0, "v55")
        self.assertLessEqual(buf.points[-1][0] - buf.points[0][0], 60)

    def test_trace_clears_when_a_new_attempt_starts(self):
        page = self.page
        page._on_phase("cv55", "running")
        for i in range(5):
            page._on_reading({"v": 55.0, "a": float(i)})
        self.assertEqual(len(page.trace.buffer), 5)
        page.akasa_serial.setText("25A712260001SB50AL")
        page.oem_serial.setText("WO-S00479-1-001")
        page._start_attempt()
        self.assertTrue(wait_for(self.app, lambda: not self.controller.busy))
        # the fake run feeds two readings of its own; the earlier five are gone
        self.assertEqual(len(page.trace.buffer), 2)

    def test_trace_redraw_is_throttled(self):
        trace = PdiTrace()
        trace.show()
        self.addCleanup(trace.deleteLater)
        start = time.monotonic()
        for i in range(500):
            trace.add_point(55.0, float(i % 20), "v55")
            self.app.processEvents()
        elapsed = time.monotonic() - start
        self.assertLessEqual(trace.redraws, int(elapsed * 4) + 1)
        wait_for(self.app, lambda: trace.redraws >= 1, 2)
        self.assertGreaterEqual(trace.redraws, 1)
        trace.stop()

    def test_trace_takes_reference_lines_from_the_recipe(self):
        trace = PdiTrace()
        self.addCleanup(trace.deleteLater)
        trace.set_recipe(self.service.recipe())
        self.assertEqual(trace.limits["low"], 56.8)
        self.assertIsNotNone(trace.threshold)
        self.assertIsNotNone(trace.window)
        trace.set_recipe(None)  # no recipe: lines omitted
        self.assertIsNone(trace.threshold)
        self.assertIsNone(trace.window)

    def test_idle_trace_has_no_running_timer(self):
        self.assertFalse(self.page.trace._timer.isActive())
        self.assertFalse(self.page._stage_timer.isActive())

    # ---- finish state
    def test_finish_shows_banner_reasons_and_chips(self):
        page = self.page
        self.assertTrue(page.result_banner.isHidden())
        self.assertTrue(page.chips_row.isHidden())
        self.assertTrue(page.reason_box.isHidden())
        page._on_finished(self.result("FAIL", reasons=["Cutoff 56.527 V outside 56.8 to 57.2 V."],
                                      warnings=["Efficiency unverified"]), "")
        self.assertFalse(page.result_banner.isHidden())
        self.assertIn("FAIL", page.result_banner.text())
        self.assertIn("attempt 1", page.result_banner.text())
        self.assertFalse(page.reason_box.isHidden())
        self.assertIn("56.527", page.result_detail.text())
        self.assertIn("Warning: Efficiency unverified", page.result_detail.text())
        self.assertFalse(page.chips_row.isHidden())
        self.assertEqual(page.result_tiles["ocv_v"].value.text(), "56.560")
        self.assertEqual(page.result_tiles["cutoff_v"].value.text(), "56.527")
        self.assertEqual(page.result_tiles["peak_a"].value.text(), "25.021")
        self.assertEqual(page.result_tiles["efficiency_pct"].value.text(), "92.1")
        self.assertEqual(page.efficiency_note.text(), EFFICIENCY_NOTE)

    def test_clean_pass_hides_the_reason_block_and_new_attempt_hides_the_banner(self):
        page = self.page
        page._on_finished(self.result("PASS"), "")
        self.assertIn("PASS", page.result_banner.text())
        self.assertTrue(page.reason_box.isHidden())
        page._reset_result()
        page._reset_phases()
        self.assertTrue(page.result_banner.isHidden())
        self.assertTrue(page.chips_row.isHidden())

    def test_trace_is_not_shown_but_still_buffers(self):
        page = self.page
        page._on_reading({"v": 55.0, "a": 3.0})
        page._on_finished(self.result("PASS"), "")
        self.assertEqual(len(page.trace.buffer), 1)
        self.assertTrue(page.trace.isHidden())  # operators asked for numbers only

    def test_error_finish_shows_banner_and_marks_running_stage_error(self):
        page = self.page
        page._on_phase("cv53", "running")
        page._on_finished(None, "Load communication lost")
        self.assertIn("did not complete", page.result_banner.text())
        self.assertFalse(page.result_banner.isHidden())
        self.assertEqual(page.phase_tiles["v53"].state, "ERROR")
        self.assertIn("Load communication lost", page.result_detail.text())

    # ---- start / stop rules unchanged, nothing touches instruments
    def test_start_and_stop_enable_rules(self):
        page = self.page
        self.assertTrue(page.start_button.isEnabled())
        self.assertFalse(page.stop_button.isEnabled())
        page._on_active(True)
        self.assertFalse(page.start_button.isEnabled())
        self.assertTrue(page.stop_button.isEnabled())
        self.assertTrue(page._stage_timer.isActive())
        self.assertIn("46px", page.stop_button.styleSheet())
        page._on_active(False)
        self.assertTrue(page.start_button.isEnabled())
        self.assertFalse(page.stop_button.isEnabled())
        self.assertFalse(page._stage_timer.isActive())
        self.assertNotIn("46px", page.stop_button.styleSheet())

    def test_building_and_feeding_the_screen_opens_no_instrument(self):
        page = self.page
        page._on_active(True)
        page._on_phase("ocv", "running")
        page._on_reading({"v": 56.5, "a": 0.0})
        page._on_finished(self.result("PASS"), "")
        self.assertEqual(self.service.checks, [])  # check_instruments is the only instrument entry point of the fake
        self.assertEqual(self.service.sessions[-1].calls, [])  # no attempt was started

    def test_recipe_is_read_only_through_the_service(self):
        page = self.page
        page._load_recipe()
        self.assertEqual(page._recipe_limits["low"], 56.8)
        with patch.object(self.service, "recipe", side_effect=RuntimeError("boom")):
            page._load_recipe()  # a recipe that cannot be read only drops the reference lines
        self.assertIsNone(page.trace.threshold)


if __name__ == "__main__":
    unittest.main()


class SplitAndTraceTests(LiveLayoutTests):
    def test_serial_list_gets_forty_percent_and_shows_the_serial_numbers(self):
        page = self.page
        page.resize(1366, 768)
        page.show()
        self.app.processEvents()
        self.assertFalse(page.table.isColumnHidden(1))  # AKASA serial
        self.assertFalse(page.table.isColumnHidden(2))  # OEM serial
        self.assertGreaterEqual(page.table.parentWidget().width(), 360)
