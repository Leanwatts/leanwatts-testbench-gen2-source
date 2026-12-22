"""Offscreen application integration checks; no hardware drivers are loaded."""
import json
import os
import tempfile
import unittest
import sys
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication, QScrollArea
from leanwatts_can import current_operator as _co; _co.allow_station_fallback(True)  # tests may use the station identity
from leanwatts_can.station_identity import station_operator
from leanwatts_can import theme
from leanwatts_can.automation import AutomationEngine
from leanwatts_can.core import Recipe
from leanwatts_can.gui import CalibrationWindow
from leanwatts_can.recipe_page import RAMP_DEFAULTS


def fixture_recipe(name="Variant A"):
    return Recipe(name=name, cc_current=15, end_voltage=58.4, end_current=1.1,
                  max_voltage=65, max_current=20, max_power=1300,
                  programmed_cc_current=15, programmed_end_voltage=58.4, programmed_end_current=1.5,
                  termination_test={"enabled": True, **RAMP_DEFAULTS},
                  device_settings=dict(batteryType=2, ratedVoltage=48, startVoltage=40,
                      temperatureLimit=70, maxChargeMinutes=480, derating110=50, derating220=100,
                      blindCharge=0, rechargeVoltage=52, adjustCurrentMin=0, adjustCurrentMax=0,
                      adjustVoltageMin=0, adjustVoltageMax=0))


class FastDemoEngine(AutomationEngine):
    """The real simulated engine with deterministic time, so a demo run takes no wall time."""
    def start_calibration(self, now=None):
        return super().start_calibration(now=1000.0)

    def start_test(self, now=None):
        return super().start_test(now=1000.0)

    def tick(self, now=None):
        return super().tick(now=self._now + .25)


class StationLockTests(unittest.TestCase):
    def test_partial_lock_released_before_retry(self):
        from leanwatts_can.gui import _station_locks, QMessageBox
        from PySide6.QtCore import QLockFile

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            existing = QLockFile(str(root / ".station-running.lock"))
            self.assertTrue(existing.tryLock(0))

            def retry(*args):
                probe = QLockFile(str(root / ".app-running.lock"))
                self.assertTrue(probe.tryLock(0))
                probe.unlock()
                self.assertTrue(existing.isLocked())
                existing.unlock()
                return QMessageBox.StandardButton.Retry

            with patch.object(QMessageBox, "warning", side_effect=retry) as warning:
                held = _station_locks(root, root)
            warning.assert_called_once()
            self.assertEqual(len(held), 2)
            for lock in reversed(held):
                lock.unlock()

    def test_cancel_never_steals_an_active_lock(self):
        from leanwatts_can.gui import _station_locks, QMessageBox
        from PySide6.QtCore import QLockFile

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            existing = QLockFile(str(root / ".app-running.lock"))
            self.assertTrue(existing.tryLock(0))
            with patch.object(QMessageBox, "warning", return_value=QMessageBox.StandardButton.Cancel):
                self.assertEqual(_station_locks(root, root), [])
            self.assertTrue(existing.isLocked())
            self.assertTrue((root / ".app-running.lock").exists())
            existing.unlock()


class GuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        theme.load_fonts()
        cls.app.setFont(theme.ui_font(14))
        cls.app.setStyleSheet(theme.STYLESHEET)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.guards = [patch("leanwatts_can.maynuo.MaynuoLoad.open", side_effect=AssertionError("Hardware forbidden")),
                       patch("leanwatts_can.can_monitor.MonitorClient.open", side_effect=AssertionError("Hardware forbidden"))]
        for guard in self.guards:
            guard.start()
        self.window = CalibrationWindow(Path(self.temp.name))
        self.window.operator_page.timer.stop()

    def tearDown(self):
        self.window.close()
        self.window.deleteLater()
        self.app.processEvents()
        for guard in self.guards:
            guard.stop()
        self.temp.cleanup()

    def login(self, page):
        operator = station_operator()
        page._session = page.store.start(operator)
        page._authenticated_operator = operator

    def run_simulated_unit(self, serial="WO-S00430-1-001"):
        w = self.window
        page = w.operator_page
        page.serial.setText(serial)
        with patch("leanwatts_can.production_flow.AutomationEngine", FastDemoEngine), \
             patch("leanwatts_can.gui.BenchSession", side_effect=AssertionError("Simulation must not build a bench")):
            page.start("calibration")
            self.assertTrue(page.busy, page.detail.text())
            for _ in range(2000):
                if page._future is not None:
                    page._future.result(timeout=5)
                page.refresh()
                if not page.busy:
                    break
        self.assertFalse(page.busy)
        return page.snapshot

    def save_variant(self):
        recipes = self.window.recipes
        recipes._show_recipe(fixture_recipe())
        recipes.save_variant()
        self.assertIn("saved", recipes.status.text())
        return recipes

    def test_auto_profile_history_and_reload(self):
        w = self.window
        recipes = self.save_variant()
        self.assertEqual(len(recipes.records), 1)
        self.assertEqual(w.operator_page.variant.count(), 1)
        w.legacy_page.mode_select.setCurrentIndex(0)
        w.operator_page.set_mode("simulation")
        self.login(w.operator_page)
        snapshot = self.run_simulated_unit()
        self.assertEqual(snapshot["unit_result"]["outcome"], "SIMULATION")
        self.assertTrue(snapshot["unit_result"]["simulation"])
        self.assertEqual(w.legacy_page.frame_log, [])
        unit = w.session_store.active()["units"][-1]
        self.assertEqual(unit["serial"], "WO-S00430-1-001")
        self.assertEqual(unit["recipe"]["device_settings"]["batteryType"], 2)
        self.assertTrue(unit["simulation"])
        w.history_page.refresh()
        self.assertEqual(w.history_page.table.rowCount(), 1)
        second = CalibrationWindow(Path(self.temp.name))
        try:
            second.operator_page.timer.stop()
            self.assertEqual(second.operator_page.variant.count(), 1)
            self.assertEqual(second.recipes.records[0]["recipe"]["device_settings"]["batteryType"], 2)
            self.assertEqual(second.history_page.table.rowCount(), 1)
        finally:
            second.close()
            second.deleteLater()

    def test_identity_change_prevents_cross_unit_results(self):
        w = self.window
        self.save_variant()
        w.legacy_page.mode_select.setCurrentIndex(0)
        w.operator_page.set_mode("simulation")
        self.login(w.operator_page)
        self.run_simulated_unit()
        page = w.operator_page
        self.assertIsNotNone(page.snapshot)
        page.serial.setText("WO-S00430-1-002")
        self.assertIsNone(page.snapshot)
        self.assertIsNone(page.flow)
        self.assertEqual(page.stage.text(), "Ready for the next charger")
        self.assertEqual(page.current.value.text(), "—")
        self.assertEqual(page.voltage.value.text(), "—")
        for row in range(page.results.rowCount()):
            self.assertIn(page.results.item(row, 4).text(), ("Pending", "NOT RUN"))

    def other_number_unit(self, serial="1235"):
        w = self.window
        self.save_variant()
        w.operator_page.set_mode("simulation")
        self.login(w.operator_page)
        w.operator_page.other_number.setChecked(True)
        self.run_simulated_unit(serial)
        return w.operator_page

    def test_other_number_choice_survives_the_run_for_the_same_serial(self):
        # Operators calibrate a unit with Other number, then press Test on the same
        # charger: the choice belongs to that serial and must not be dropped by the run.
        page = self.other_number_unit()
        self.assertEqual(page.serial.text(), "1235")
        self.assertTrue(page.other_number.isChecked())
        self.assertEqual(page.other_number.text(), "Other number ✓")
        self.assertEqual(page.test_only.toolTip(), "")
        self.assertTrue(page.test_only.isEnabled())

    def test_other_number_choice_does_not_carry_to_a_different_serial(self):
        page = self.other_number_unit()
        page.serial.setText("1236")
        self.assertFalse(page.other_number.isChecked())
        self.assertEqual(page.other_number.text(), "Other number")
        self.assertIn("Other number", page.test_only.toolTip())
        page.serial.setText("1235")  # back to the original text: the choice is not resurrected
        self.assertFalse(page.other_number.isChecked())

    def test_explicit_other_number_toggle_after_a_run_is_respected(self):
        page = self.other_number_unit()
        page.other_number.setChecked(False)
        page.serial.setText("1235")
        self.assertFalse(page.other_number.isChecked())
        self.assertIn("Other number", page.test_only.toolTip())

    def test_dashboard_key_and_update_source_changes_need_no_login(self):
        page = self.window.dashboard_page
        with patch("leanwatts_can.account_settings.LoginDialog") as login:
            page._forget()
            self.assertEqual(page.status.text(), "Saved API key removed.")
        login.assert_not_called()
        # 1.1.17: the update source is open to everyone too; no administrator gate remains
        self.assertFalse(hasattr(self.window.update_page, "can_configure"))
        self.assertFalse(hasattr(self.window, "_authorize_update_config"))
        titles = [self.window.settings_page.tabText(i) for i in range(self.window.settings_page.count())]
        self.assertNotIn("Operator accounts", titles)

    def test_home_separates_pdi_recipes_from_calibration(self):
        w = self.window
        w.show()
        self.app.processEvents()

        def visible():
            return [w.tabs.tabText(i) for i in range(w.tabs.count()) if w.tabs.isTabVisible(i)]

        self.assertEqual(visible(), ["Home", "Settings"])
        w.tabs.setCurrentWidget(w.settings_page)
        w.tabs.setCurrentWidget(w.home_page)
        w.gen1_card.click()
        self.assertIs(w.tabs.currentWidget(), w.pdi_page)
        self.assertEqual(visible(), ["Home", "PDI", "Recipes", "All Sessions Reports", "Test reports", "Settings"])
        w._scan_shortcut()
        self.assertIs(w.tabs.currentWidget(), w.pdi_page)
        w.tabs.setCurrentWidget(w.pdi_recipes)
        self.app.processEvents()
        self.assertEqual(w.pdi_recipes.table.item(0, 1).text(), "5")
        w.tabs.setCurrentWidget(w.pdi_page)
        w._pdi_active(True)
        try:
            self.assertFalse(w.home_page.isEnabled())
            self.assertFalse(w.pdi_recipes.isEnabled())
            w.tabs.setCurrentWidget(w.settings_page)
            self.assertIs(w.tabs.currentWidget(), w.settings_page)
            self.assertFalse(w.dashboard_page.isEnabled())
            self.assertTrue(w.run_stop.isVisible())
        finally:
            w._pdi_active(False)
        self.assertTrue(w.dashboard_page.isEnabled())
        w.tabs.setCurrentWidget(w.home_page)
        w.gen2_card.click()
        self.assertIs(w.tabs.currentWidget(), w.operator_page)
        self.assertNotIn("PDI", visible())
        self.assertNotIn("Recipes", visible())
        self.assertIn("Variant Recipes", visible())
        self.assertIn("Settings", visible())
        self.assertEqual(len(visible()), w.tabs.count() - 3)

    def test_no_outer_scroll_and_laptop_layout(self):
        w = self.window
        minimum = w.minimumSize()
        # The shell's supported minimum (formerly 1024 x 650) must not grow.
        self.assertLessEqual((minimum.width(), minimum.height()), (1040, 680))
        w.resize(minimum)
        w.show()
        self.app.processEvents()
        for tab in range(w.tabs.count()):
            page = w.tabs.widget(tab)
            w._select_workspace("pdi" if page in (w.pdi_page, w.pdi_recipes, w.pdi_reports) else "eol")
            w.tabs.setCurrentIndex(tab)
            self.app.processEvents()
            self.assertNotIsInstance(w.tabs.widget(tab), QScrollArea)
            self.assertLessEqual(w.height(), minimum.height(), f"tab {tab} grew beyond the supported height")
            self.assertLessEqual(w.width(), minimum.width(), f"tab {tab} grew beyond the supported width")
        w.tabs.setCurrentWidget(w.operator_page)
        self.app.processEvents()
        p = w.operator_page
        for control in (p.calibrate, p.test_only, p.stop_button, p.variant, p.serial, p.results, p.open_report):
            point = control.mapTo(w, control.rect().bottomRight())
            self.assertLess(point.y(), w.height(), control.objectName())
            self.assertLess(point.x(), w.width(), control.objectName())

    def test_unstarted_export_and_malformed_history(self):
        w = self.window
        w.operator_page._open_report()
        self.assertIn("not available yet", w.operator_page.report_status.text())
        folder = Path(self.temp.name) / "reports"
        folder.mkdir()
        (folder / "stray.json").write_text("[]", encoding="utf-8")
        (folder / "null.json").write_text('{"recipe": null}', encoding="utf-8")
        (Path(self.temp.name) / "sessions" / "broken.json").write_text("{not json", encoding="utf-8")
        w.history_page.refresh()
        self.assertEqual(w.history_page.table.rowCount(), 0)
        w.history_page.kind.setCurrentIndex(w.history_page.kind.findData("legacy"))
        self.assertEqual(w.history_page.table.rowCount(), 0)
        self.assertEqual(w.history_page.status.text(), "")
        w.history_page._export()
        self.assertIn("Select a report first", w.history_page.status.text())

    def test_no_original_app_or_hardware_transports_imported(self):
        for prefix in ("lw_eol", "serial", "can", "pyvisa"):
            self.assertFalse(any(name == prefix or name.startswith(prefix + ".") for name in sys.modules), prefix)
        self.assertIsNone(self.window.legacy_page._live_client)
        self.assertEqual(self.window.legacy_page.frame_log, [])
        self.assertFalse(self.window.load_setup.busy)


if __name__ == "__main__":
    unittest.main()
