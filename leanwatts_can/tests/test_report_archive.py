"""PDI report files on their way to the archive in Ops: what is queued and when, and how it is sent. Fakes only."""
import base64
import hashlib
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication

from leanwatts_can import report_archive as ra
from leanwatts_can.dashboard_client import DashboardClient, DashboardError
from leanwatts_can.outbox_service import ArchiveOutboxService
from leanwatts_can.pdi import report_files
from leanwatts_can.tests.test_pdi_support import PdiTestCase

HOUR = 3600
WO = "WO-S00479-1"


def pair(n):
    return f"25A71226{n:04d}SB50AL", f"{WO}-{n:03d}"


class ArchiverCase(PdiTestCase):
    def setUp(self):
        super().setUp()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.root = self.home / "Reports"
        self.now = 1_800_000_000.0
        self.b = self.bench(real=True)
        self.b.svc.reports_dir = self.root
        self.start()

    def start(self):
        """The app starts (again): everything that is only in memory is gone."""
        self.outbox = ra.ArchiveOutbox(self.home / "outbox", clock=lambda: self.now)
        self.archiver = ra.ReportArchiver(self.root, self.home / "state.json", self.outbox, station_name=lambda: "BENCH-1",
                                          tool_version="9.9.9", clock=lambda: self.now)

    def drain(self):
        before = {i.client_report_id for i in self.outbox.pending_items()}
        while self.archiver.step():
            pass
        return sorted(self.outbox.load_body(i)[0]["filename"] for i in self.outbox.pending_items()
                      if i.client_report_id not in before)

    def bodies(self):
        return [self.outbox.load_body(i)[0] for i in self.outbox.pending_items()]

    def finished_unit(self, n=1, **kw):
        s = self.b.session(first=1, last=100, **kw)
        self.b.run(s, *pair(n))
        return s


class WhatIsQueued(ArchiverCase):
    def test_the_files_of_a_work_order_as_the_contract_says(self):
        self.finished_unit()
        self.assertEqual(len(self.drain()), 4)
        bodies = {b["kind"]: b for b in self.bodies()}
        self.assertEqual(set(bodies), {"pdi_full_csv", "pdi_range_csv", "pdi_akasa_xlsx", "pdi_backup"})
        for b in bodies.values():
            raw = base64.b64decode(b["content_base64"], validate=True)
            self.assertEqual(hashlib.sha256(raw).hexdigest(), b["sha256"])
            self.assertEqual((b["work_order"], b["serial"], b["station"], b["tool_version"]), (WO, None, "BENCH-1", "9.9.9"))
            self.assertTrue(b["created_at"].endswith("+00:00"))
        self.assertEqual(bodies["pdi_full_csv"]["filename"], WO + "_Full.csv")
        self.assertEqual((self.root / WO / (WO + "_Full.csv")).read_bytes(),
                         base64.b64decode(bodies["pdi_full_csv"]["content_base64"]))

    def test_an_individual_session_has_no_work_order(self):
        s = self.b.svc.open_session(mode="individual", operator=self.b.session(first=1, last=2).operator)
        self.b.run(s, *pair(1))
        self.assertTrue(self.drain())
        self.assertEqual({b["work_order"] for b in self.bodies()}, {None})

    def test_attempts_do_not_queue_each_rewrite(self):
        s = self.finished_unit()
        self.assertEqual(len(self.drain()), 4)
        for n in (2, 3):
            self.b.run(s, *pair(n))
            self.now += HOUR / 2
            self.assertEqual(self.drain(), [])
        self.now += HOUR + 1            # two hours after the last snapshot
        self.assertEqual(len(self.drain()), 4)

    def test_the_end_of_a_session_does_not_wait(self):
        s = self.finished_unit()
        self.drain()
        self.b.run(s, *pair(2))
        s.end()
        self.assertEqual(self.drain(), [])
        self.archiver.request(self.b.svc.report_folder(s.id))
        self.assertEqual(len(self.drain()), 4)

    def test_the_same_results_written_again_are_not_queued(self):
        s = self.finished_unit()
        self.drain()
        self.b.clock.sleep(HOUR)
        self.b.svc.save_reports(s.id)       # new times in the backup and inside the xlsx, the same results
        self.archiver.request(self.b.svc.report_folder(s.id))
        self.assertEqual(self.drain(), [])
        self.start()
        self.assertEqual(self.drain(), [])

    def test_a_restart_finds_what_changed_and_nothing_else(self):
        s = self.finished_unit()
        self.drain()
        self.b.run(s, *pair(2))
        self.start()
        self.assertEqual(len(self.drain()), 4)
        self.start()
        self.assertEqual(self.drain(), [])

    def test_a_lost_state_file_does_not_queue_the_same_files_twice(self):
        self.finished_unit()
        self.drain()
        (self.home / "state.json").write_text("{broken")
        self.start()
        self.drain()
        self.assertEqual(len(self.outbox.pending_items()), 4)

    def test_reports_of_older_versions_are_found(self):
        old = self.root / "WO-S00400_20261116093000_0123456789ab"
        old.mkdir(parents=True)
        (old / "Full.csv").write_text("Work order,Result,Simulation\nWO-S00400,PASS,\n")
        (old / "AKASA.xlsx").write_bytes(b"old")
        (old / "notes.txt").write_text("mine")
        nested = self.root / "BAXY-CE-4855" / "WO-S00600"
        nested.mkdir(parents=True)
        (nested / "LW_PDI_BAXY_4855_WO-S00600_Summary.html").write_text("<p>ok</p>")
        self.drain()
        found = {b["filename"]: (b["work_order"], b["kind"]) for b in self.bodies()}
        self.assertEqual(found, {
            old.name + "_Full.csv": ("WO-S00400", "pdi_full_csv"), old.name + "_AKASA.xlsx": ("WO-S00400", "pdi_akasa_xlsx"),
            "LW_PDI_BAXY_4855_WO-S00600_Summary.html": ("WO-S00600", "pdi_summary_html")})

    def test_simulated_results_never_leave(self):
        self.b.real = False
        self.finished_unit()
        self.assertEqual(self.drain(), [])
        self.b.real = True              # a real session in the same folder: only its own backup is clean
        for row in self.b.svc.list_sessions():
            self.b.svc.session_by_id(row["id"]).end()
        self.finished_unit(2)
        self.start()
        self.drain()
        self.assertEqual([b["kind"] for b in self.bodies()], ["pdi_backup"])

    def test_a_simulated_legacy_folder_never_leaves(self):
        old = self.root / "WO-S00400_20261116093000_0123456789ab"
        old.mkdir(parents=True)
        (old / "Full.csv").write_text("Work order,Result,Simulation\nWO-S00400,SIMULATION,YES\n")
        self.assertEqual(self.drain(), [])

    def test_unchanged_simulated_csv_blocks_a_new_summary_even_with_a_real_backup(self):
        folder = self.root / WO
        folder.mkdir(parents=True)
        (folder / "Full.csv").write_text("Work order,Result\n" + WO + ",SIMULATION\n")
        self.assertEqual(self.drain(), [])
        (folder / "LW-PDI-1_real.json").write_text(json.dumps({
            "session": {"mode": "wo", "work_order": WO, "simulation": False, "runs": []}}))
        (folder / "Summary.html").write_text("includes simulated results")
        self.archiver.request(folder)
        self.assertEqual(self.drain(), ["LW-PDI-1_real.json"])

    def test_simulated_attempt_or_previous_result_keeps_mixed_files_local(self):
        folder = self.root / WO
        folder.mkdir(parents=True)
        (folder / "Range.csv").write_text("Latest result,Previous result\nPASS,SIMULATION\n")
        self.assertEqual(self.drain(), [])
        (folder / "LW-PDI-1_test.json").write_text(json.dumps({
            "session": {"simulation": False, "runs": [{"result": "SIMULATION"}]}}))
        self.archiver.request(folder)
        self.assertEqual(self.drain(), [])

    def test_unreadable_backup_defers_summary_until_a_later_scan(self):
        folder = self.root / WO
        folder.mkdir(parents=True)
        (folder / "Summary.html").write_text("result")
        backup = folder / "LW-PDI-1_real.json"
        backup.write_text(json.dumps({"session": {"simulation": False, "runs": []}}))
        original = Path.open
        def locked(path, *args, **kwargs):
            if path == backup:
                raise PermissionError("in use")
            return original(path, *args, **kwargs)
        with patch.object(Path, "open", locked):
            self.assertEqual(self.drain(), [])
        self.now += ra.SCAN_SECONDS
        self.assertEqual(len(self.drain()), 2)

    def test_a_file_over_the_limit_is_counted_and_the_rest_goes(self):
        self.finished_unit()
        # Oversize just the CSV. Shrinking the limit also excluded the backup used to check simulation.
        with (self.root / WO / (WO + "_Full.csv")).open("ab") as stream:
            stream.truncate(ra.MAX_FILE_BYTES + 1)
        self.drain()
        self.assertEqual(self.archiver.too_large(), 1)
        self.assertNotIn("pdi_full_csv", [b["kind"] for b in self.bodies()])
        self.assertEqual([b["kind"] for b in self.bodies()], ["pdi_backup"])

    def test_oversized_backup_cannot_clear_a_cumulative_report(self):
        self.finished_unit()
        with patch.object(ra, "MAX_FILE_BYTES", (self.root / WO / (WO + "_Full.csv")).stat().st_size - 1):
            self.assertEqual(self.drain(), [])
            self.assertGreaterEqual(self.archiver.too_large(), 2)

    def test_the_largest_file_fits_the_queue_and_the_request(self):
        folder = self.root / "WO-S00700"
        folder.mkdir(parents=True)
        (folder / "WO-S00700_Range.csv").write_bytes(os.urandom(ra.MAX_FILE_BYTES))
        self.assertEqual(self.drain(), ["WO-S00700_Range.csv"])
        body = self.bodies()[0]
        client = DashboardClient("https://ops.example.com", "k" * 20)
        with patch.object(client, "_exchange", return_value=(201, {}, b'{"id": 1}')) as sent:
            client.post_archive_file(body, "file-12345678")
        self.assertEqual(sent.call_args.args[0].get_header("Idempotency-key"), "file-12345678")

    def test_a_full_queue_waits_and_loses_nothing(self):
        with patch.object(ra, "MAX_WAITING", 1):
            s = self.finished_unit()
            self.drain()
            waiting = len(self.outbox.pending_items())
            self.assertEqual(waiting, 1)
            self.b.run(s, *pair(2))
            self.archiver.request(self.b.svc.report_folder(s.id))
            self.assertEqual(self.drain(), [])
            for item in self.outbox.pending_items():
                self.outbox.mark_sent(item)
            self.assertEqual(len(self.drain()), waiting)

    def test_one_folder_resumes_across_restart_without_overfilling_the_queue(self):
        self.finished_unit()
        with patch.object(ra, "MAX_WAITING", 2):
            first = set(self.drain())
            self.assertEqual(len(first), 2)
            for item in self.outbox.pending_items():
                self.outbox.mark_sent(item)
            self.start()
            rest = set(self.drain())
            self.assertEqual(len(rest), 2)
            self.assertEqual(len(first | rest), 4)

    def test_a_missing_or_foreign_folder_is_harmless(self):
        self.assertFalse(self.archiver.step())
        self.archiver.request(self.home / "elsewhere")
        self.assertTrue(self.archiver.step())
        self.assertEqual(self.bodies(), [])

    def test_a_stuck_read_does_not_hold_up_a_result(self):
        with patch.object(report_files, "WAIT_SECONDS", 0.05), report_files.FILES_LOCK:
            self.finished_unit()
        self.assertFalse(self.b.svc.report_error)
        self.assertTrue((self.root / WO / (WO + "_Full.csv")).exists())
        self.assertFalse(report_files.FILES_LOCK.locked())


class FakeClient:
    def __init__(self, *answers):
        self.answers, self.calls, self.threads = list(answers), [], set()

    def post_archive_file(self, body, client_file_id):
        self.calls.append((body, client_file_id))
        self.threads.add(threading.get_ident())
        answer = self.answers.pop(0) if self.answers else {"id": 1, "status": "queued"}
        if isinstance(answer, Exception):
            raise answer
        return answer


class HowItIsSent(ArchiverCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.app = QApplication.instance() or QApplication([])

    def service(self, client, busy=lambda: False, provider=None):
        s = ArchiveOutboxService(self.outbox, provider or (lambda: client), self.archiver, busy_check=busy, clock=lambda: self.now)
        s.results = []
        s._finished.disconnect()
        s._finished.connect(s.results.append)
        return s

    def test_one_file_at_a_time_and_the_copy_is_dropped_when_sent(self):
        self.finished_unit()
        client = FakeClient()
        service = self.service(client)
        for count in (1, 2, 3, 4):
            service._work()
            self.assertEqual(len(client.calls), count)
        self.assertEqual((len(self.outbox.pending_items()), len(self.outbox.sent_items())), (0, 4))
        for item in self.outbox.sent_items():
            body, _ = self.outbox.load_body(item)
            self.assertNotIn("content_base64", body)
            self.assertTrue(body["sha256"])
        self.start()
        self.assertEqual(self.drain(), [])

    def test_an_older_ops_keeps_every_file_and_is_not_asked_all_the_time(self):
        self.finished_unit()
        client = FakeClient(*[DashboardError("not_deployed", 404, "older")] * 2)
        service = self.service(client)
        service._work()
        for _ in range(5):
            self.now += 60
            service._work()
        self.assertEqual(len(client.calls), 1)
        self.now += 900
        service._work()
        self.assertEqual(len(client.calls), 2)
        self.assertEqual((len(self.outbox.pending_items()), len(self.outbox.dead_items())), (4, 0))
        self.now += 2000
        for _ in range(4):
            service._work()
        self.assertEqual(len(self.outbox.sent_items()), 4)

    def test_no_connection_keeps_the_file_and_a_refusal_sets_it_aside(self):
        self.finished_unit()
        client = FakeClient(DashboardError("network", None, "down"), DashboardError("rejected", 422, "bad"))
        service = self.service(client)
        service._work()
        self.assertEqual(len(self.outbox.pending_items()), 4)
        self.now += 100
        service._work()
        self.assertEqual((len(self.outbox.pending_items()), len(self.outbox.dead_items())), (3, 1))

    def test_without_a_dashboard_the_files_wait_for_the_settings(self):
        self.finished_unit()
        client, ready = FakeClient(), []

        def provider():
            if not ready:
                raise ValueError("Set up the dashboard.")
            return client
        service = self.service(client, provider=provider)
        service._work()
        self.assertEqual(len(self.outbox.pending_items()), 4)
        ready.append(1)
        service._work()
        self.assertEqual(client.calls, [])
        service.resume()
        service._work()
        self.assertEqual(len(client.calls), 1)

    def test_nothing_is_read_or_sent_while_a_test_runs(self):
        self.finished_unit()
        service = self.service(FakeClient(), busy=lambda: True)
        with patch.object(threading, "Thread", side_effect=AssertionError("no work while busy")):
            service._on_timer()
        self.assertEqual(self.outbox.pending_items(), [])

    def test_test_starting_during_scan_defers_the_send(self):
        self.finished_unit()
        client = FakeClient()
        busy = []
        service = self.service(client, busy=lambda: bool(busy))
        step = self.archiver.step
        def scan(now):
            queued = step(now)
            busy.append(True)
            return queued
        with patch.object(self.archiver, "step", scan):
            service._work()
        self.assertEqual(client.calls, [])
        self.assertEqual(len(self.outbox.pending_items()), 4)
        busy.clear()
        service._work()
        self.assertEqual(len(client.calls), 1)

    def test_the_timer_step_works_off_the_gui_thread(self):
        self.finished_unit()
        client = FakeClient()
        service = self.service(client)
        service._on_timer()
        for _ in range(500):
            self.app.processEvents()
            if service.results:
                break
            threading.Event().wait(0.01)
        self.assertEqual(service.results[0]["sent"], 1)
        self.assertNotIn(threading.get_ident(), client.threads)

    def test_a_full_disk_does_not_stop_the_service(self):
        self.finished_unit()
        service = self.service(FakeClient())
        with patch.object(ra, "_atomic_write", side_effect=OSError("full")):
            service._work()
        self.assertEqual(self.outbox.sent_items(), [])
        self.start()
        self.assertEqual(len(self.drain()), 4)


if __name__ == "__main__":
    unittest.main()
