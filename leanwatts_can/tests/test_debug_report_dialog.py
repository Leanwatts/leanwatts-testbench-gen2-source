"""The debug report dialog: preview, send, save. Fake client, no network."""
import os
import tempfile
import time
import unittest
import zipfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication

from leanwatts_can import debug_report as dr
from leanwatts_can.dashboard_client import DashboardError, NOT_DEPLOYED_MESSAGE
from leanwatts_can.dashboard_settings import DashboardSettings
from leanwatts_can.debug_report_dialog import DebugReportDialog, PRIVACY

KEY = "lw_live_looking_test_key_9f8e7d6c5b4a"


class FakeClient:
    def __init__(self, result=None, error=None):
        self.result, self.error, self.sent = result or {"id": 12, "received_at": "x"}, error, []

    def send_debug_report(self, bundle):
        self.sent.append(bundle)
        if self.error:
            raise self.error
        return self.result


def wait_for(app, condition, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        app.processEvents()
        if condition():
            return True
        time.sleep(0.01)
    return False


class DialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.data = Path(self.temp.name)
        self.settings = DashboardSettings(self.data, protect=lambda d: d, unprotect=lambda d: d)
        self.settings.save(base_url="https://ops.example.com", station_name="LW-EOL-01")
        self.settings.save_api_key(KEY)
        self.client = FakeClient()
        self.sources = dr.DebugSources(data_dir=self.data, dashboard_settings=self.settings,
                                       onscreen=lambda: "log line " + KEY, client=lambda: self.client)

    def tearDown(self):
        self.temp.cleanup()

    def dialog(self, **kw):
        d = DebugReportDialog(self.sources, **kw)
        self.addCleanup(d.close)
        return d

    def test_opens_with_summary_and_privacy(self):
        d = self.dialog(context={"serial": "AK-9", "work_order": "WO-S1"})
        self.assertIn("system.json", d.summary.text())
        self.assertIn("KB", d.summary.text())
        self.assertEqual(d.privacy.text(), PRIVACY)
        self.assertIn("AK-9", d.scope.text())

    def test_preview_shows_redacted_text(self):
        d = self.dialog()
        d.note.setPlainText("it stopped at OCV")
        text = d.preview_text()
        self.assertIn("it stopped at OCV", text)
        self.assertIn("log line", text)
        self.assertNotIn(KEY, text)
        d.show_preview()
        self.assertIsNotNone(d.preview_dialog)
        d.preview_dialog.close()

    def test_send_success(self):
        d = self.dialog(context={"serial": "AK-9"})
        d.note.setPlainText("wrong value")
        d.send()
        self.assertTrue(wait_for(self.app, lambda: d.status.text().startswith("Sent")))
        self.assertIn("12", d.status.text())
        sent = self.client.sent[0]
        self.assertEqual(sent["note"], "wrong value")
        self.assertEqual(sent["context"]["serial"], "AK-9")
        self.assertNotIn(KEY, str(sent))
        self.assertTrue(d.send_button.isEnabled())

    def test_send_not_deployed(self):
        self.client.error = DashboardError("not_deployed", 404, NOT_DEPLOYED_MESSAGE)
        d = self.dialog()
        d.send()
        self.assertTrue(wait_for(self.app, lambda: d.status.text() == NOT_DEPLOYED_MESSAGE))

    def test_send_network_failure(self):
        self.client.error = DashboardError("network", None, "Could not reach the dashboard over HTTPS.")
        d = self.dialog()
        d.send()
        self.assertTrue(wait_for(self.app, lambda: d.status.text().startswith("Not sent.")))
        self.assertIn("Could not reach", d.status.text())

    def test_send_not_configured(self):
        def no_client():
            raise ValueError("Set the dashboard address in Settings > Dashboard first.")
        self.sources.client = no_client
        d = self.dialog()
        d.send()
        self.assertIn("Settings > Dashboard", d.status.text())

    def test_save_to_file(self):
        out = self.data / "chosen"
        d = self.dialog()
        d.choose_folder = lambda: str(out)
        d.note.setPlainText("save me")
        d.save()
        zips = list(out.glob("debug-report-*.zip"))
        self.assertEqual(len(zips), 1)
        with zipfile.ZipFile(zips[0]) as z:
            self.assertIn("report.json", z.namelist())
            self.assertIn("system.json", z.namelist())
            self.assertIn("save me", z.read("report.json").decode())
            self.assertNotIn(KEY, " ".join(z.read(n).decode() for n in z.namelist()))
        self.assertIn("Saved", d.status.text())

    def test_pdi_page_sources_and_buttons(self):
        from types import SimpleNamespace
        from leanwatts_can.debug_report_dialog import pdi_sources
        from leanwatts_can.dashboard_settings_page import DashboardSettingsPage
        session = SimpleNamespace(id="S9", work_order="WO-S9")
        service = SimpleNamespace(store=None, instrument_ports=lambda: ("COM3", "COM4"),
                                  recipe=lambda: SimpleNamespace(to_dict=lambda: {"ocv_min": 50}))
        page = SimpleNamespace(controller=SimpleNamespace(service=service, session=session),
                               log=SimpleNamespace(toPlainText=lambda: "screen text"))
        src = pdi_sources(page)
        self.assertEqual(src.context(), {"session_id": "S9", "work_order": "WO-S9"})
        self.assertEqual(src.ports(), {"load_port": "COM3", "analyzer_port": "COM4"})
        self.assertEqual(src.onscreen(), "screen text")
        settings_page = DashboardSettingsPage(self.settings)
        self.addCleanup(settings_page.dispose)
        self.assertEqual(settings_page.report_button.text(), "Send debug report")

    def test_save_cancelled(self):
        d = self.dialog()
        d.choose_folder = lambda: ""
        d.save()
        self.assertEqual(d.status.text(), "")


if __name__ == "__main__":
    unittest.main()
