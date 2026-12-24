"""PDI tab wiring in the main window. The store opens lazily; no instrument is touched."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication

from leanwatts_can import current_operator as _co; _co.allow_station_fallback(True)  # tests may use the station identity
from leanwatts_can import theme
from leanwatts_can.gui import CalibrationWindow


class PdiGuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        theme.load_fonts()
        cls.app.setStyleSheet(theme.STYLESHEET)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.guards = [patch("leanwatts_can.maynuo.MaynuoLoad.open", side_effect=AssertionError("Hardware forbidden")),
                       patch("serial.Serial", side_effect=AssertionError("Serial port forbidden"))]
        for guard in self.guards:
            guard.start()
        self.window = CalibrationWindow(Path(self.temp.name))
        self.window.operator_page.timer.stop()

    def tearDown(self):
        self.window.close()
        for guard in self.guards:
            guard.stop()
        self.temp.cleanup()

    def names(self):
        tabs = self.window.tabs
        return [tabs.tabText(i) for i in range(tabs.count()) if tabs.isTabVisible(i)]

    def test_variant_switch_pauses_and_preserves_each_station_history(self):
        from leanwatts_can.tests.test_pdi_support import OP
        w = self.window
        w.gen1_card.click()
        session = w.pdi_controller.open_session(mode="individual", operator=OP)
        sid = w.pdi_controller.session.id
        w.tabs.setCurrentWidget(w.home_page)
        w.pdi_variant.setCurrentIndex(1)
        w.gen1_card.click()
        self.assertEqual(w.pdi_page.variant, "baxy")
        self.assertEqual(w.pdi_controller.service.list_sessions(), [])
        self.assertFalse(w.pdi_page.akasa_serial.isHidden())
        self.assertFalse(w.pdi_page.akasa_serial.isEnabled())
        w.pdi_recipes.refresh()
        self.assertIn("4855", w.pdi_recipes.heading.text())
        w.pdi_controller.open_session(mode="individual", operator=OP)
        w.pdi_reports.refresh()
        self.assertEqual(w.pdi_reports.formats.findData("akasa"), -1)
        w.tabs.setCurrentWidget(w.home_page)
        w.pdi_variant.setCurrentIndex(0)
        w.gen1_card.click()
        self.assertEqual(w.pdi_page.resume_combo.currentData(), sid)
        self.assertFalse(w.pdi_controller.service.session_by_id(sid).ended)

    def test_baxy_limits_must_be_set_and_remain_local(self):
        from leanwatts_can.pdi_page import RecipeDialog
        w = self.window
        w.pdi_variant.setCurrentIndex(1)
        w.gen1_card.click()
        w.pdi_recipes.refresh()
        svc = w.pdi_controller.service
        editor = RecipeDialog(svc)
        self.addCleanup(editor.deleteLater)
        self.assertEqual([editor.tabs.tabText(n) for n in range(editor.tabs.count())],
                         ["1  CAN + EIC", "2  OCV", "3  SOC", "4  Point 1", "5  Short + limit",
                          "6  Point 2", "7  Unload", "8  Voltage + cutoff", "9  Timeout + STOP"])
        self.assertFalse(w.pdi_page.eic_port.isHidden())
        self.assertEqual(editor.spins['maximum'].maximum(), 56)
        self.assertEqual(editor.spins['current'].maximum(), 55)
        self.assertEqual(editor.spins['trip_v'].value(), 59)
        self.assertEqual(editor.adapter.currentData(), 'waveshare')
        self.assertIn("540 W", editor.power.text())
        self.assertIn("6.6 (0x42)", editor.spins["firmware"].text())
        self.assertEqual(editor.values()["firmware"], 66)
        self.assertEqual(set(editor.checks), {"run_short", "run_clamp", "run_voltage", "run_cutoff",
                                              "run_soc", "run_lcd", "run_timeout", "run_restart", "run_unload"})
        editor.basic_button.click()
        self.assertFalse(any(box.isChecked() for box in editor.checks.values()))
        self.assertFalse(editor.checks["run_restart"].isEnabled())
        self.assertFalse(editor.checks["run_lcd"].isEnabled())
        self.assertIn("9 skipped", editor.optional_status.text())
        self.assertTrue(editor.values()["basic_stop"])
        self.assertFalse(editor.values()["run_timeout"])
        self.assertFalse(editor.checks["run_timeout"].isEnabled())
        for field in ("down1", "down2", "down3"):
            self.assertFalse(editor.spins[field].isEnabled())
        for field in ("down4", "unload_step_a", "down_s", "unload_dip_s"):
            self.assertFalse(editor.spins[field].isEnabled())
        editor.spins["unload_step_a"].setValue(2)
        editor.spins["point1_s"].setValue(85)
        editor.tabs.setCurrentIndex(6)
        editor.section_reset.click()
        self.assertFalse(editor.values()["basic_stop"])
        self.assertTrue(editor.spins["unload_step_a"].isEnabled())
        self.assertEqual(editor.values()["unload_step_a"], 3)
        self.assertEqual(editor.values()["point1_s"], 85)
        self.assertEqual([k for k, box in editor.checks.items() if box.isChecked()], ["run_unload"])
        self.assertTrue(editor.spins["down2"].isEnabled())
        editor.tabs.setCurrentIndex(8)
        editor.section_reset.click()
        self.assertTrue(editor.values()["run_timeout"] and editor.values()["run_restart"])
        self.assertFalse(editor.values()["run_short"])
        self.assertIsNone(editor.saved)
        editor._defaults()
        editor.checks["run_short"].click()
        self.assertFalse(editor.spins["short_can_s"].isEnabled())
        self.assertTrue(editor.spins["clamp_max"].isEnabled())
        editor.point_preset.click()
        self.assertIs(editor.values()["run_short"], False)
        for value in ("53 V, 55 A", "57 V, 50 A", "2,915 W", "2,850 W"):
            self.assertIn(value, editor.power.text())
        editor._defaults()
        self.assertTrue(all(box.isChecked() for box in editor.checks.values()))
        with self.assertRaisesRegex(ValueError, "Review and save"):
            svc.validate_run()
        editor.spins["minimum"].setValue(11)
        editor._save()
        self.assertIsNone(editor.saved)
        editor.spins["minimum"].setValue(9)
        editor.spins["a1_min"].setValue(9)
        editor.spins["a2_min"].setValue(9)
        editor._save()
        self.assertEqual(editor.saved.minimum, 9)
        for index in (0, 1):
            w.tabs.setCurrentWidget(w.home_page)
            w.pdi_variant.setCurrentIndex(index)
            w.gen1_card.click()
            w.pdi_recipes.refresh()
            self.assertEqual(w.pdi_recipes.categories.count(), 9 if index else 0)
            values = w.pdi_controller.service.recipe().to_dict()
            if index:
                self.assertEqual(values["minimum"], 9)
            else:
                self.assertNotIn("minimum", values)

    def test_scan_selection_controls_adjacent_fields_and_clears_old_labels(self):
        from leanwatts_can.pdi_page import RecipeDialog
        w = self.window
        w.pdi_variant.setCurrentIndex(1)
        w.gen1_card.click()
        p = w.pdi_page
        for mode, wo, ak in (("both", True, True), ("akasa", False, True),
                             ("work_order", True, False), ("shared", True, False)):
            editor = RecipeDialog(w.pdi_controller.service)
            self.addCleanup(editor.deleteLater)
            editor.scan_mode.setCurrentIndex(editor.scan_mode.findData(mode))
            editor._save()
            p._load_recipe()
            self.assertFalse(p.oem_serial.isHidden() or p.akasa_serial.isHidden())
            self.assertFalse(p.oem_serial.text() or p.akasa_serial.text())
            p._on_active(True)
            self.assertFalse(p.oem_serial.isEnabled() or p.akasa_serial.isEnabled())
            p._on_active(False)
            self.assertEqual((p.oem_serial.isEnabled(), p.akasa_serial.isEnabled()), (wo, ak))
            p.oem_serial.setText("OLD")
            p.akasa_serial.setText("OLD")

    def test_live_aft_serial_timestamp_and_readings(self):
        from PySide6.QtCore import Qt
        from leanwatts_can.tests.test_pdi_support import OP
        from leanwatts_can.pdi_aft import finished_local
        w = self.window
        w.pdi_variant.setCurrentIndex(1)
        w.gen1_card.click()
        ctl = w.pdi_controller
        ctl.service.save_recipe(ctl.service.operating_preset)
        ctl.open_session(mode="individual", operator=OP)
        p = w.pdi_page
        p._show_scan()
        p._load_recipe()
        stamp = "2026-12-23T07:35:07.551Z"
        rows = [dict(result="PASS", oem="EXAMPLE1", finished_at=stamp)]
        with patch.object(ctl.session, "rows", return_value=rows):
            p.refresh_session()
        self.assertEqual(p.table.item(0, 2).data(Qt.ItemDataRole.UserRole), "EXAMPLE1")
        self.assertIn(finished_local(stamp), p.table.item(0, 2).text())
        self.assertIn("INCOMPLETE", p.table.item(0, 8).text())
        live = p.aft_live
        ctl.dc_preview.emit(53, 55)
        self.assertIn("55.000 A", live.dc.text())
        ctl.aft.emit("point1", "PASS", "55 A")
        ctl.aft.emit("point2", "RUNNING", "Starting")
        self.assertEqual(live.grid.item(live.index["point1"], 2).text(), "55 A")
        self.assertEqual(live.grid.item(live.index["point2"], 3).text(), "RUNNING")
        p._reset_phases()
        self.assertEqual(live.grid.item(live.index["point1"], 3).text(), "WAITING")

    def test_pdi_and_firmware_are_in_separate_workflows(self):
        self.window.gen1_card.click()
        self.assertEqual(self.names(), ["Home", "PDI", "Recipes", "All Sessions Reports", "Test reports", "Settings"])
        self.window.tabs.setCurrentWidget(self.window.home_page)
        self.window.gen2_card.click()
        names = self.names()
        self.assertNotIn("PDI", names)
        self.assertEqual(names[names.index("Test") + 1], "Firmware Programming")

    def test_window_opens_without_creating_the_pdi_store(self):
        self.assertIsNone(self.window.pdi_controller._service)
        self.assertFalse((Path(self.temp.name) / "pdi" / "pdi.sqlite").exists())

    def test_service_factory_points_at_the_station_data_folder_and_opens_no_port(self):
        with patch("leanwatts_can.pdi.service.PdiService") as service:
            self.window._make_pdi_service()
        self.assertEqual(service.call_args.args[0], Path(self.temp.name).resolve() / "pdi")

    def test_other_workspaces_wait_while_pdi_runs_and_pdi_waits_for_them(self):
        self.window.pdi_controller._busy = True
        self.assertIn("PDI", self.window._workspace_busy_reason("test"))
        self.assertIn("PDI", self.window._operator_live_reason("calibration"))
        self.assertTrue(self.window._update_busy())
        self.assertIn("PDI", self.window.operator_page.start_guard())
        self.window.pdi_controller._busy = False
        self.window.test_controller._busy = True
        self.assertIn("test program", self.window._workspace_busy_reason("pdi"))
        self.window.test_controller._busy = False

    def test_running_pdi_disables_the_other_instrument_tabs_but_not_itself(self):
        self.window.pdi_controller._busy = True
        self.window._pdi_active(True)
        tabs = self.window.tabs
        self.assertTrue(tabs.isTabEnabled(tabs.indexOf(self.window.pdi_page)))
        self.assertFalse(tabs.isTabEnabled(tabs.indexOf(self.window.test_page)))
        self.assertFalse(tabs.isTabEnabled(tabs.indexOf(self.window.firmware_page)))
        self.assertFalse(tabs.isTabEnabled(tabs.indexOf(self.window.operator_page)))
        self.window.pdi_controller._busy = False
        self.window._pdi_active(False)
        self.assertTrue(tabs.isTabEnabled(tabs.indexOf(self.window.test_page)))

    def test_pdi_outbox_is_separate_from_the_eol_outbox(self):
        self.assertNotEqual(self.window.pdi_outbox.root, self.window.outbox.root)


if __name__ == "__main__":
    unittest.main()
