"""PDI results ride the same outbox queue: idempotent, retried with backoff, auth pause, dead letters."""
import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QCoreApplication

from leanwatts_can.dashboard_client import DashboardError
from leanwatts_can.outbox import Outbox
from leanwatts_can.outbox_service import OutboxService, PdiOutboxService
from leanwatts_can.pdi_controller import pdi_client_result_id


def payload(attempt=1, serial="WO-S00479-1-001"):
    return {"work_order": "WO-S00479", "serial": serial, "akasa_serial": "25A712260001", "stage": "pre_potting",
            "attempt": attempt, "result": "pass", "recorded_at": "2026-12-15T10:00:00Z", "report": {"a": 1}}


class FakeClient:
    def __init__(self, *answers):
        self.answers, self.pdi_calls, self.report_calls = list(answers), [], []

    def post_pdi_result(self, body, client_result_id):
        self.pdi_calls.append((body, client_result_id))
        answer = self.answers.pop(0) if self.answers else {"id": 1}
        if isinstance(answer, Exception):
            raise answer
        return answer

    def post_report(self, *a, **k):
        self.report_calls.append(a)
        raise AssertionError("a PDI result must never go to the EoL report endpoint")


class PdiOutboxTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QCoreApplication.instance() or QCoreApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.outbox = Outbox(Path(self.temp.name) / "outbox_pdi")

    def tearDown(self):
        self.temp.cleanup()

    def queue(self, attempt=1):
        body = payload(attempt)
        cid = pdi_client_result_id(body)
        body["client_result_id"] = cid
        self.outbox.write_pending(body, None, cid, session_id="S1", now=100.0)
        return cid

    def service(self, client):
        return PdiOutboxService(self.outbox, lambda: client)

    def test_client_result_id_is_stable_and_per_attempt(self):
        self.assertEqual(pdi_client_result_id(payload()), pdi_client_result_id(payload()))
        self.assertNotEqual(pdi_client_result_id(payload(1)), pdi_client_result_id(payload(2)))
        self.assertNotEqual(pdi_client_result_id(payload()), pdi_client_result_id(payload(serial="WO-S00479-1-002")))

    def test_sent_through_the_pdi_endpoint_with_the_idempotency_id(self):
        cid = self.queue()
        client = FakeClient({"id": 7, "replayed": False})
        summary = self.service(client).tick(200.0)
        self.assertEqual(summary["sent"], 1)
        self.assertEqual(client.pdi_calls[0][1], cid)
        self.assertEqual(client.report_calls, [])
        self.assertEqual(len(self.outbox.sent_items()), 1)

    def test_queueing_the_same_attempt_twice_keeps_one_item(self):
        self.queue()
        self.queue()
        self.assertEqual(len(self.outbox.pending_items()), 1)

    def test_network_failure_backs_off_and_retries_later(self):
        self.queue()
        client = FakeClient(DashboardError("network", None, "down"))
        service = self.service(client)
        self.assertEqual(service.tick(200.0)["stopped"], "backoff")
        self.assertEqual(len(self.outbox.pending_items()), 1)
        self.assertEqual(service.tick(201.0)["sent"], 0)  # not due yet
        self.assertEqual(service.tick(5000.0)["sent"], 1)

    def test_refusal_is_dead_lettered_and_can_be_requeued(self):
        cid = self.queue()
        self.service(FakeClient(DashboardError("rejected", 422, "no"))).tick(200.0)
        self.assertEqual(len(self.outbox.dead_items()), 1)
        self.outbox.requeue(cid, now=300.0)
        self.assertEqual(len(self.outbox.pending_items()), 1)

    def test_auth_error_pauses_without_losing_the_result(self):
        self.queue()
        service = self.service(FakeClient(DashboardError("auth", 401, "bad key")))
        self.assertEqual(service.tick(200.0)["stopped"], "paused")
        self.assertEqual(len(self.outbox.pending_items()), 1)

    def test_busy_check_pauses_sending_while_a_test_runs(self):
        self.queue()
        client = FakeClient()
        service = PdiOutboxService(self.outbox, lambda: client, busy_check=lambda: True)
        self.assertEqual(service.tick(200.0)["stopped"], "busy")
        self.assertEqual(client.pdi_calls, [])

    def test_eol_outbox_service_still_posts_reports(self):
        class ReportClient:
            def __init__(self):
                self.calls = []

            def post_report(self, body, client_report_id):
                self.calls.append(client_report_id)
                return {"id": 1}
        outbox = Outbox(Path(self.temp.name) / "eol")
        cid = "6f1c2a9e-1111-4a2b-8c3d-0123456789ab"
        outbox.write_pending({"serial": "WO-S00429-1-045", "report": {}}, "<html></html>", cid, now=1.0)
        client = ReportClient()
        self.assertEqual(OutboxService(outbox, lambda: client).tick(10.0)["sent"], 1)
        self.assertEqual(client.calls, [cid])


if __name__ == "__main__":
    unittest.main()
