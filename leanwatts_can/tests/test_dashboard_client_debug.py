"""DashboardClient.send_debug_report against a local server."""
import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from leanwatts_can.dashboard_client import DashboardClient, DashboardError, NOT_DEPLOYED_MESSAGE

KEY = "lw_test_key_0123456789abcdef"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length)
        self.server.hits.append({"path": self.path, "key": self.headers.get("X-API-Key"), "body": json.loads(body)})
        status, value = self.server.reply
        data = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)


class DebugClientTests(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.hits = []
        self.server.reply = (201, {"id": 7, "received_at": "2026-12-18T09:30:00Z"})
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.client = DashboardClient(f"http://127.0.0.1:{self.server.server_address[1]}", KEY, allow_loopback_http=True)
        self.bundle = {"station": "S", "app_version": "1", "note": "n", "context": {}, "files": {"app.log": "x"}}

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def test_path_body_auth(self):
        result = self.client.send_debug_report(self.bundle)
        self.assertEqual(result["id"], 7)
        hit = self.server.hits[0]
        self.assertEqual(hit["path"], "/api/v1/eol/debug-reports")
        self.assertEqual(hit["key"], KEY)
        self.assertEqual(hit["body"], self.bundle)

    def test_404_and_405_mean_not_deployed(self):
        for status in (404, 405):
            self.server.reply = (status, {"error": {"code": "not_found"}})
            with self.assertRaises(DashboardError) as ctx:
                self.client.send_debug_report(self.bundle)
            self.assertEqual(ctx.exception.kind, "not_deployed")
            self.assertEqual(ctx.exception.message, NOT_DEPLOYED_MESSAGE)

    def test_other_errors(self):
        self.server.reply = (413, {"error": {"code": "too_large"}})
        with self.assertRaises(DashboardError) as ctx:
            self.client.send_debug_report(self.bundle)
        self.assertEqual(ctx.exception.kind, "too_large")
        self.assertEqual(ctx.exception.code, "too_large")
        self.server.reply = (401, {})
        with self.assertRaises(DashboardError) as ctx:
            self.client.send_debug_report(self.bundle)
        self.assertEqual(ctx.exception.kind, "auth")

    def test_bad_input(self):
        with self.assertRaises(ValueError):
            self.client.send_debug_report({"note": "x"})


if __name__ == "__main__":
    unittest.main()
