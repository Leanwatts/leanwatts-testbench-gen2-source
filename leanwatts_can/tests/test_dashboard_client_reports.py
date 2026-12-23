"""Test-report calls of the dashboard client, against a local 127.0.0.1 server. No external network."""
import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from leanwatts_can import dashboard_client as dc
from leanwatts_can.dashboard_client import DashboardClient, DashboardError
from leanwatts_can.test_reports_data import failure_of
from reports_fakes import CSV, PDF, report, serial_report

KEY = "lw_test_key_0123456789abcdef"
P = "/api/v1/eol"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def answer(self, status, body, kind="application/json", length=None, extra=()):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body) if length is None else length))
        for name, value in extra:
            self.send_header(name, value)
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.posts.append((self.path, self.headers.get("Idempotency-Key"), body))
        status = {"file-gone0000": 404, "file-method00": 405, "file-large000": 413, "file-bad00000": 422}.get(body["client_file_id"], 201)
        self.answer(status, json.dumps({"id": 1, "client_file_id": body["client_file_id"], "status": "queued"}).encode())

    def do_GET(self):
        self.server.hits.append((self.path, {k.lower(): v for k, v in self.headers.items()}))
        def err(status, code):
            self.answer(status, json.dumps({"detail": "x", "error": {"code": code, "message": "x"}}).encode())
        path = self.path
        routes = {
            P + "/work-orders/WO-S00473/report": lambda: self.answer(200, json.dumps(report()).encode()),
            P + "/work-orders/WO-S00473/report/pdf": lambda: self.answer(200, PDF, "application/pdf"),
            P + "/work-orders/WO-S00473/report/csv": lambda: self.answer(200, CSV, "text/csv; charset=utf-8"),
            P + "/serials/WO-S00473-1-001/test-report": lambda: self.answer(200, json.dumps(serial_report()).encode()),
            P + "/serials/WO-S00473-1-001/test-report/pdf": lambda: self.answer(200, PDF, "application/pdf"),
            P + "/work-orders/WO-S00473/archive": lambda: self.answer(200, b'{"connected": false, "files": []}'),
            P + "/work-orders/WO-NONE/report": lambda: err(404, "unknown_work_order"),
            P + "/work-orders/WO-NONE/report/pdf": lambda: err(404, "unknown_work_order"),
            P + "/work-orders/WO-405/report": lambda: err(405, "method_not_allowed"),
            P + "/work-orders/WO-BUSY/report": lambda: err(429, "rate_limited"),
            P + "/work-orders/WO-KEY/report": lambda: err(401, "invalid_api_key"),
            P + "/work-orders/WO-HTML/report/pdf": lambda: self.answer(200, b"<html>sign in</html>", "text/html"),
            P + "/work-orders/WO-LIE/report/pdf": lambda: self.answer(200, b"<html>sign in</html>", "application/pdf"),
            P + "/work-orders/WO-CUT/report/pdf": lambda: self.answer(200, PDF, "application/pdf", length=len(PDF) + 50),
            P + "/work-orders/WO-MOVED/report/pdf": lambda: self.answer(302, b"", extra=[("Location", P + "/ping")]),
            P + "/work-orders/WO-EMPTY/report/csv": lambda: self.answer(200, b"", "text/csv"),
        }
        routes.get(path, lambda: err(404, "not_found"))()


class ReportCalls(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.server.hits, cls.server.posts = [], []
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.client = DashboardClient(f"http://127.0.0.1:{cls.server.server_address[1]}", KEY, allow_loopback_http=True, timeout=5)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def refused(self, call, *args):
        with self.assertRaises(DashboardError) as caught:
            call(*args)
        self.assertNotIn(KEY, caught.exception.message)
        return caught.exception

    def test_reports_and_files_come_back_unchanged_with_the_key_in_the_header_only(self):
        self.assertEqual(self.client.work_order_test_report("WO-S00473")["wo_number"], "WO-S00473")
        self.assertEqual(self.client.serial_test_report("WO-S00473-1-001")["attempts"][0]["no"], 2)
        self.assertEqual(self.client.work_order_test_report_pdf("WO-S00473"), PDF)
        self.assertEqual(self.client.work_order_test_report_csv("WO-S00473"), CSV)
        self.assertEqual(self.client.serial_test_report_pdf("WO-S00473-1-001"), PDF)
        path, headers = self.server.hits[-1]
        self.assertEqual(headers["x-api-key"], KEY)
        self.assertNotIn(KEY, path)

    def test_an_archive_file_goes_with_its_id_and_an_old_ops_is_not_a_refusal(self):
        body = {"filename": "a_Full.csv", "content_base64": "A" * (3 * 1024 * 1024)}     # over the cap of the other calls
        self.assertEqual(self.client.post_archive_file(body, "file-ok000000")["status"], "queued")
        path, key, sent = self.server.posts[-1]
        self.assertEqual((path, key, sent["client_file_id"]), (P + "/archive-files", "file-ok000000", "file-ok000000"))
        for name, kind in (("file-gone0000", "not_deployed"), ("file-method00", "not_deployed"), ("file-large000", "too_large"),
                           ("file-bad00000", "rejected")):
            self.assertEqual(self.refused(self.client.post_archive_file, {}, name).kind, kind)
        self.assertEqual(self.refused(self.client.post_report, {"report": "A" * (3 * 1024 * 1024)}, "r-1").kind, "too_large")
        self.assertIs(self.client.work_order_archive("WO-S00473")["connected"], False)
        self.assertEqual(self.refused(self.client.work_order_archive, "WO-OLD").kind, "not_deployed")

    def test_a_missing_item_is_not_taken_for_an_old_ops(self):
        self.assertEqual(self.refused(self.client.work_order_test_report, "WO-NONE").kind, "not_found")
        self.assertEqual(self.refused(self.client.work_order_test_report_pdf, "WO-NONE").kind, "not_found")

    def test_an_ops_without_these_pages_says_it_needs_an_update(self):
        for call, ref in ((self.client.work_order_test_report, "WO-405"), (self.client.work_order_test_report, "WO-OLD"),
                          (self.client.serial_test_report, "WO-OLD-001"), (self.client.serial_test_report_pdf, "WO-OLD-001")):
            error = self.refused(call, ref)
            self.assertEqual((error.kind, error.message), ("not_deployed", "Ops needs an update for this page."))

    def test_a_refused_key_stays_an_auth_error(self):
        self.assertEqual(self.refused(self.client.work_order_test_report, "WO-KEY").kind, "auth")
        busy = self.refused(self.client.work_order_test_report, "WO-BUSY")
        self.assertEqual((busy.kind, failure_of(busy).text), ("throttled", "Ops is busy. Try again in a minute."))

    def test_only_a_whole_file_of_the_right_kind_is_accepted(self):
        for ref in ("WO-HTML", "WO-LIE"):
            self.assertEqual(self.refused(self.client.work_order_test_report_pdf, ref).kind, "server")
        self.assertEqual(self.refused(self.client.work_order_test_report_csv, "WO-EMPTY").kind, "server")
        self.assertEqual(self.refused(self.client.work_order_test_report_pdf, "WO-CUT").kind, "network")

    def test_redirects_are_refused(self):
        before = len(self.server.hits)
        self.assertIn("redirect", self.refused(self.client.work_order_test_report_pdf, "WO-MOVED").message)
        self.assertEqual(len(self.server.hits), before + 1)

    def test_size_caps(self):
        with patch.object(dc, "MAX_DOWNLOAD_BYTES", 5):
            self.assertIn("too large", self.refused(self.client.work_order_test_report_pdf, "WO-S00473").message)
        with patch.object(dc, "MAX_TEST_REPORT_BYTES", 50):
            self.assertIn("too large", self.refused(self.client.work_order_test_report, "WO-S00473").message)

    def test_a_reference_cannot_leave_its_path(self):
        self.refused(self.client.work_order_test_report, "../ping?x=1")
        self.assertEqual(self.server.hits[-1][0], P + "/work-orders/..%2Fping%3Fx%3D1/report")
        with self.assertRaises(ValueError):
            self.client.work_order_test_report("")


if __name__ == "__main__":
    unittest.main()
