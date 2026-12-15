"""Automatic report upload: eligibility, idempotency, never-raises, outbox content. Fakes only, no network, no hardware."""
import ast
import copy
import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from leanwatts_can import current_operator as _co; _co.allow_station_fallback(True)  # tests may use the station identity
from leanwatts_can import auto_report
from leanwatts_can.auto_report import maybe_queue_report
from leanwatts_can.outbox import Outbox, report_client_id
from leanwatts_can.session_store import SessionStore
from leanwatts_can.station_identity import station_operator

from test_session_evidence_equivalence import RECIPE, cal_result, run, test_only_result

NOW = datetime(2026, 11, 13, 10, 20, tzinfo=timezone.utc)
STATION = "LW-EOL-01"
S1 = "WO-S00430-1-001"


class Settings:
    def __init__(self, configured=True):
        self.configured = configured

    def is_configured(self):
        return self.configured


class AutoReportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name)
        self.store = SessionStore(self.data)
        self.store.start(station_operator(), mode="independent")
        self.outbox = Outbox(self.data / "outbox")

    def tearDown(self):
        self.tmp.cleanup()

    def queue(self, serial=S1, station=STATION, settings=None, outbox="default"):
        return maybe_queue_report(self.store.active(), serial, station, NOW,
                                  self.outbox if outbox == "default" else outbox,
                                  Settings() if settings is None else settings)

    def files(self):
        return sorted(p for p in (self.data / "outbox" / "pending").glob("*.json") if not p.name.endswith(".state.json"))

    def payload(self):
        files = self.files()
        self.assertEqual(len(files), 1)
        return json.loads(files[0].read_text(encoding="utf-8"))

    # --- verdict sequences -------------------------------------------------
    def test_calibration_pass_then_test_pass_queues_one_pass_report(self):
        run(self.store, S1, "cal", cal_result("a"))
        first = self.queue()
        self.assertEqual(first.status, "skipped")
        self.assertEqual(self.files(), [])
        run(self.store, S1, "test", test_only_result("b"))
        second = self.queue()
        self.assertTrue(second.queued, second.message)
        data = self.payload()
        self.assertEqual(data["body"]["result"], "pass")
        self.assertEqual(data["body"]["serial"], S1)
        self.assertEqual(data["body"]["station"], STATION)
        self.assertEqual(data["body"]["operator"], "Station operator (STATION)")
        self.assertEqual(data["client_report_id"], second.client_report_id)

    def test_calibration_fail_queues_a_fail_report(self):
        run(self.store, S1, "cal", cal_result("a", outcome="FAIL", ok=False))
        result = self.queue()
        self.assertTrue(result.queued, result.message)
        data = self.payload()
        self.assertEqual(data["body"]["result"], "fail")
        self.assertEqual(data["body"]["operator"], "Station operator (STATION)")
        self.assertIn("FAIL", data["html"])

    def test_test_fail_after_calibration_pass_queues_fail(self):
        run(self.store, S1, "cal", cal_result("a"))
        run(self.store, S1, "test", test_only_result("b", outcome="FAIL"))
        self.assertTrue(self.queue().queued)
        self.assertEqual(self.payload()["body"]["result"], "fail")

    def test_calibration_only_is_incomplete_nothing_queued(self):
        run(self.store, S1, "cal", cal_result("a"))
        self.assertEqual(self.queue().status, "skipped")
        self.assertEqual(self.files(), [])

    def test_interrupted_nothing_queued(self):
        self.store.begin_unit(S1, copy.deepcopy(RECIPE), 3, run_tests=False, run_calibration=True)
        self.store = SessionStore(self.data)  # restart: marks the running attempt INTERRUPTED
        self.assertEqual(self.queue().status, "skipped")
        self.assertEqual(self.files(), [])

    def test_running_nothing_queued(self):
        self.store.begin_unit(S1, copy.deepcopy(RECIPE), 3, run_tests=False, run_calibration=True)
        self.assertEqual(self.queue().status, "skipped")
        self.assertEqual(self.files(), [])

    def test_running_retry_after_a_fail_queues_nothing(self):
        run(self.store, S1, "cal", cal_result("a", outcome="FAIL", ok=False))
        self.store.begin_unit(S1, copy.deepcopy(RECIPE), 3, run_tests=False, run_calibration=True)
        self.assertEqual(self.queue().status, "skipped")
        self.assertEqual(self.files(), [])

    def test_simulation_nothing_queued(self):
        run(self.store, S1, "cal", cal_result("a", outcome="SIMULATION", simulation=True))
        self.assertEqual(self.queue().status, "skipped")
        self.assertEqual(self.files(), [])

    def test_other_number_serial_nothing_queued(self):
        run(self.store, "CUSTOM-1", "cal", cal_result("a", outcome="FAIL", ok=False), serial_override=True)
        self.assertEqual(self.queue("CUSTOM-1").status, "skipped")
        self.assertEqual(self.files(), [])

    def test_diagnostic_only_nothing_queued(self):
        run(self.store, S1, "cal", cal_result("a", outcome="FAIL", ok=False))
        session = self.store.active()
        session["units"][0]["diagnostic_only"] = True
        result = maybe_queue_report(session, S1, STATION, NOW, self.outbox, Settings())
        self.assertEqual(result.status, "skipped")
        self.assertEqual(self.files(), [])

    # --- configuration -----------------------------------------------------
    def test_no_station_name_queues_nothing_and_says_so(self):
        run(self.store, S1, "cal", cal_result("a", outcome="FAIL", ok=False))
        for station in ("", "   ", None):
            result = self.queue(station=station)
            self.assertEqual(result.status, "not_configured")
            self.assertIn("dashboard not set up", result.message)
        self.assertEqual(self.files(), [])

    def test_dashboard_not_configured_still_queues_locally_with_a_status(self):
        run(self.store, S1, "cal", cal_result("a", outcome="FAIL", ok=False))
        result = self.queue(settings=Settings(False))
        self.assertTrue(result.queued)
        self.assertIn("once the dashboard is set up", result.message)
        self.assertEqual(len(self.files()), 1)

    def test_settings_none_is_treated_as_not_configured(self):
        run(self.store, S1, "cal", cal_result("a", outcome="FAIL", ok=False))
        result = maybe_queue_report(self.store.active(), S1, STATION, NOW, self.outbox, None)
        self.assertTrue(result.queued)
        self.assertIn("once the dashboard is set up", result.message)

    # --- idempotency and newer attempts -----------------------------------
    def test_finishing_the_same_attempt_twice_queues_one_file(self):
        run(self.store, S1, "cal", cal_result("a", outcome="FAIL", ok=False))
        first, second = self.queue(), self.queue()
        self.assertEqual(first.client_report_id, second.client_report_id)
        self.assertEqual(len(self.files()), 1)

    def test_matches_the_manual_button_client_id(self):
        run(self.store, S1, "cal", cal_result("a", outcome="FAIL", ok=False))
        session = self.store.active()
        expected = report_client_id(STATION, session["session_id"], S1, session["units"][-1]["attempt_id"])
        self.assertEqual(self.queue().client_report_id, expected)

    def test_later_attempt_queues_a_newer_report(self):
        run(self.store, S1, "cal", cal_result("a", outcome="FAIL", ok=False))
        first = self.queue()
        run(self.store, S1, "cal", cal_result("b"))
        self.assertEqual(self.queue().status, "skipped")  # retry is calibration-only: INCOMPLETE
        run(self.store, S1, "test", test_only_result("c"))
        second = self.queue()
        self.assertTrue(second.queued)
        self.assertNotEqual(first.client_report_id, second.client_report_id)
        self.assertEqual(len(self.files()), 2)

    def test_sent_report_is_not_requeued(self):
        run(self.store, S1, "cal", cal_result("a", outcome="FAIL", ok=False))
        result = self.queue()
        item = self.outbox.status_for(self.store.active()["session_id"], S1)
        self.outbox.mark_sent(item, {"id": "x"}, 1.0)
        again = self.queue()
        self.assertEqual(again.status, "existing")
        self.assertEqual(again.client_report_id, result.client_report_id)
        self.assertEqual(self.files(), [])

    def test_dead_report_is_left_for_the_explicit_resend(self):
        run(self.store, S1, "cal", cal_result("a", outcome="FAIL", ok=False))
        self.queue()
        item = self.outbox.status_for(self.store.active()["session_id"], S1)
        self.outbox.mark_dead(item, "refused", 1.0)
        again = self.queue()
        self.assertEqual(again.status, "existing")
        self.assertIn("Generate report", again.message)
        self.assertEqual(self.files(), [])

    # --- robustness --------------------------------------------------------
    def test_never_raises(self):
        run(self.store, S1, "cal", cal_result("a", outcome="FAIL", ok=False))
        session = self.store.active()
        with mock.patch.object(Outbox, "write_pending", side_effect=OSError("disk full")):
            result = maybe_queue_report(session, S1, STATION, NOW, self.outbox, Settings())
        self.assertEqual(result.status, "error")
        self.assertIn("disk full", result.message)
        with mock.patch("leanwatts_can.eol_report.build_report", side_effect=RuntimeError("boom")):
            self.assertEqual(maybe_queue_report(session, S1, STATION, NOW, self.outbox, Settings()).status, "error")
        for bad in (None, "x", {}, {"units": "nope"}, {"units": [None]}):
            self.assertIn(maybe_queue_report(bad, S1, STATION, NOW, self.outbox, Settings()).status, ("skipped", "error"))
        self.assertEqual(maybe_queue_report(session, S1, STATION, NOW, None, Settings()).status, "error")

    def test_oversize_report_is_refused_not_raised(self):
        run(self.store, S1, "cal", cal_result("a", outcome="FAIL", ok=False))
        with mock.patch("leanwatts_can.outbox.MAX_PAYLOAD_BYTES", 100):
            result = self.queue()
        self.assertEqual(result.status, "error")
        self.assertIn("too large", result.message)
        self.assertEqual(self.files(), [])

    def test_payload_fits_the_outbox_caps(self):
        from leanwatts_can import outbox
        run(self.store, S1, "cal", cal_result("a"))
        run(self.store, S1, "test", test_only_result("b"))
        self.assertTrue(self.queue().queued)
        path = self.files()[0]
        self.assertLessEqual(path.stat().st_size, outbox.MAX_PAYLOAD_BYTES)
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertLessEqual(len(data["html"].encode()), outbox.MAX_HTML_BYTES)
        self.assertLessEqual(len(json.dumps(data["body"]["report"]).encode()), outbox.MAX_REPORT_JSON_BYTES)

    def test_building_does_not_change_the_session(self):
        run(self.store, S1, "cal", cal_result("a", outcome="FAIL", ok=False))
        before = json.dumps(self.store.active(), sort_keys=True, default=str)
        self.queue()
        self.assertEqual(json.dumps(self.store.active(), sort_keys=True, default=str), before)

    def test_module_has_no_hardware_or_network_imports(self):
        tree = ast.parse(Path(auto_report.__file__).read_text(encoding="utf-8"))
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                names.add((node.module or "").split(".")[0] or "." + ",".join(a.name for a in node.names))
        banned = {"serial", "can", "socket", "urllib", "http", "requests", "ssl", "threading", "time"}
        self.assertFalse(names & banned, names & banned)
        text = Path(auto_report.__file__).read_text(encoding="utf-8")
        for word in ("dashboard_client", "bench_session", "automation", "maynuo", "gdlink"):
            self.assertNotIn(word, text.lower())


class PageHookTests(unittest.TestCase):
    """The SessionPage finish handling calls the hook once, on the GUI thread, and survives a failing hook."""

    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        from concurrent.futures import Future
        from leanwatts_can.session_page import SessionPage
        self.Future = Future
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name)
        self.page = SessionPage(self.data, None, SessionStore(self.data))
        self.page.timer.stop()
        operator = station_operator()
        self.page._session = self.page.store.start(operator, mode="independent")
        self.page._authenticated_operator = operator
        run(self.page.store, S1, "cal", cal_result("a", outcome="FAIL", ok=False))
        self.page._attempt_recorded = True
        self.page._attempt_report_serial = S1

    def tearDown(self):
        self.page.dispose()
        self.page.close()
        self.tmp.cleanup()

    def finish(self):
        future = self.Future()
        future.set_result({"is_running": False, "unit_result": {"outcome": "FAIL"}})
        self.page._future = future
        self.page.refresh()

    def test_hook_runs_once_and_its_text_is_shown(self):
        calls = []
        self.page.auto_report = lambda session, serial: calls.append((session["session_id"], serial)) or "queued-text"
        self.finish()
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1], S1)
        self.assertIn("queued-text", self.page.report_status.text())
        self.assertIn("FAIL", self.page.report_status.text())
        self.page.refresh()
        self.assertEqual(len(calls), 1)

    def test_a_raising_hook_does_not_break_the_finish(self):
        def boom(session, serial):
            raise RuntimeError("hook exploded")
        self.page.auto_report = boom
        self.finish()
        self.assertIn("Report not queued: hook exploded", self.page.report_status.text())
        self.assertIsNone(self.page._future)
        self.assertFalse(self.page.busy)

    def test_no_hook_changes_nothing(self):
        self.page.auto_report = None
        self.finish()
        self.assertNotIn("Report not queued", self.page.report_status.text())

    def test_window_hook_queues_a_report_into_the_outbox(self):
        outbox = Outbox(self.data / "outbox")
        station = {"station_name": STATION}
        settings = mock.Mock(settings=lambda: station, is_configured=lambda: True)
        self.page.auto_report = lambda session, serial: maybe_queue_report(
            session, serial, settings.settings()["station_name"], NOW, outbox, settings).message
        self.finish()
        self.assertIn("FAIL report queued for the dashboard", self.page.report_status.text())
        self.assertEqual(len(list((self.data / "outbox" / "pending").glob("*.json"))) - 1, 1)


class HistoryTextTests(unittest.TestCase):
    def test_history_page_no_longer_claims_nothing_is_sent(self):
        text = (Path(__file__).parents[1] / "session_history.py").read_text(encoding="utf-8")
        self.assertNotIn("Nothing is sent automatically", text)
        self.assertIn("queued automatically", text)


if __name__ == "__main__":
    unittest.main()
