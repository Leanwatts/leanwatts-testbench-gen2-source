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

    def test_pdi_and_firmware_are_in_separate_workflows(self):
        self.window.gen1_card.click()
        self.assertEqual(self.names(), ["Home", "PDI", "Recipes", "All Sessions Reports", "Settings"])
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
