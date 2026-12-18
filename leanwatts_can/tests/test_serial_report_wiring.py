import unittest
from unittest import mock

from leanwatts_can.tests.test_pdi_live_layout import LiveLayoutTests


class SerialReportWiringTests(LiveLayoutTests):
    def test_the_serial_windows_report_button_opens_the_debug_report_scoped_to_that_serial(self):
        context = {"work_order": "WO-S00479", "serial": "WO-S00479-1-001", "session_id": "s1", "attempt_id": "a1"}
        with mock.patch("leanwatts_can.pdi_page.debug_report_dialog.open_from_pdi") as opened:
            self.page.serial_report_requested.emit(context)
        opened.assert_called_once()
        self.assertIs(opened.call_args.args[0], self.page)
        self.assertEqual(opened.call_args.kwargs["context"], context)

    def test_the_header_button_opens_the_unscoped_report(self):
        with mock.patch("leanwatts_can.pdi_page.debug_report_dialog.open_from_pdi") as opened:
            self.page._report_problem()
        opened.assert_called_once_with(self.page)


if __name__ == "__main__":
    unittest.main()
