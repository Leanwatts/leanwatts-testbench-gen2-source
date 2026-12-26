"""PDI additions to the dashboard client, against a local 127.0.0.1 server."""
import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from leanwatts_can.dashboard_client import KEY_REFUSED, DashboardClient, DashboardError
from leanwatts_can.operator_signin import sign_in_with_password

KEY = "lw_test_key_0123456789abcdef"
REVOKED_KEY = "lw_test_key_revoked_0123456789"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _json(self, status, value):
        data = json.dumps(value).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)

    def _handle(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        self.server.hits.append({"method": self.command, "path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()},
                                 "body": json.loads(body) if body else None})
        path = self.path
        if self.headers.get("X-API-Key") == REVOKED_KEY:
            return self._json(401, {"error": {"code": "unauthorized", "message": "That API key is not valid, or was revoked."}})
        if path == "/api/v1/eol/ping":
            if self.server.ping_fails:
                return self._json(500, {"error": {"code": "server"}})
            return self._json(200, {"user": "Bench", "role": "testing"})
        if path == "/api/v1/eol/operator/sign-in":
            who = self.server.hits[-1]["body"]["employee_id"]
            if who == "LW-BAD":
                return self._json(401, {"error": {"code": "invalid_login", "message": "Wrong"}})
            if who == "LW-NO":
                return self._json(403, {"error": {"code": "not_eligible", "message": "This login can't use the testbench."}})
            if who == "LW-SLOW":
                return self._json(429, {"error": {"code": "throttled"}})
            return self._json(200, {"person": {"name": "Asha Rao", "employee_id": who}, "method": "password"})
        if path == "/api/v1/eol/operator/web-sign-in" and self.command == "POST":
            return self._json(201, {"request_id": "r1", "poll_secret": "s" * 20, "url": "https://ops.example/bench-sign-in#r=r1",
                                    "expires_at": "2026-12-15T10:05:00Z"})
        if path.startswith("/api/v1/eol/operator/web-sign-in/"):
            if self.headers.get("X-Poll-Secret") != "s" * 20:
                return self._json(404, {"error": {"code": "not_found"}})
            return self._json(200, {"state": "waiting"})
        if path == "/api/v1/eol/pdi-results":
            if self.server.hits[-1]["body"].get("serial") == "BAD":
                return self._json(422, {"error": {"code": "simulation_rejected"}})
            return self._json(201, {"id": 1, "inspection_id": 2, "work_order": "WO-S00479-1", "serial": "x", "result": "pass", "replayed": False})
        if path.startswith("/api/v1/eol/pdi-results?"):
            return self._json(200, {"work_order": "WO-S00479-1", "results": []})
        self._json(404, {"error": {"code": "not_found"}})

    do_GET = do_POST = _handle


class PdiClientTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.server.hits = []
        cls.server.ping_fails = False
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.client = DashboardClient(f"http://127.0.0.1:{cls.server.server_address[1]}", KEY, allow_loopback_http=True, timeout=5)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def test_operator_sign_in_returns_person_and_sends_key(self):
        answer = self.client.operator_sign_in(" LW-131 ", "pw")
        self.assertEqual(answer["person"]["name"], "Asha Rao")
        hit = self.server.hits[-1]
        self.assertEqual(hit["body"], {"employee_id": "LW-131", "password": "pw"})
        self.assertEqual(hit["headers"]["x-api-key"], KEY)

    def test_sign_in_errors_are_not_blamed_on_the_api_key(self):
        for who, kind, text in (("LW-BAD", "credentials", "incorrect"), ("LW-NO", "not_eligible", "can't use the testbench"),
                                ("LW-SLOW", "throttled", "Too many")):
            with self.assertRaises(DashboardError) as caught:
                self.client.operator_sign_in(who, "pw")
            self.assertEqual(caught.exception.kind, kind)
            self.assertIn(text, caught.exception.message)
            self.assertNotIn("key", caught.exception.message.lower())

    def test_a_refused_bench_key_is_not_blamed_on_the_password(self):
        client = DashboardClient(self.client.base_url, REVOKED_KEY, allow_loopback_http=True)
        with self.assertRaises(DashboardError) as caught:
            client.operator_sign_in("LW-131", "pw")
        self.assertEqual((caught.exception.kind, caught.exception.status), ("auth", 401))
        self.assertIn("station's key", caught.exception.message)
        self.assertIn("Settings > Dashboard", caught.exception.message)
        self.assertNotIn("password", caught.exception.message.lower())
        self.assertNotIn(REVOKED_KEY, caught.exception.message)

    def test_a_refused_bench_key_reaches_the_person_signing_in(self):
        client = DashboardClient(self.client.base_url, REVOKED_KEY, allow_loopback_http=True)
        with self.assertRaises(ValueError) as caught:
            sign_in_with_password(lambda: client, "LW-131", "pw")
        self.assertEqual(str(caught.exception), KEY_REFUSED)

    def test_the_key_check_failing_keeps_the_password_message(self):
        self.server.ping_fails = True
        self.addCleanup(setattr, self.server, "ping_fails", False)
        with self.assertRaises(DashboardError) as caught:
            self.client.operator_sign_in("LW-BAD", "pw")
        self.assertEqual(caught.exception.kind, "credentials")

    def test_the_key_check_never_carries_the_password(self):
        with self.assertRaises(DashboardError):
            self.client.operator_sign_in("LW-BAD", "secret-pw")
        hit = self.server.hits[-1]
        self.assertTrue(hit["path"].endswith("/ping"))
        self.assertFalse(hit.get("body"))

    def test_sign_in_validates_input_locally(self):
        for args in (("", "pw"), ("LW-1", ""), ("x" * 65, "pw")):
            with self.assertRaises(ValueError):
                self.client.operator_sign_in(*args)

    def test_web_sign_in_start_and_poll(self):
        started = self.client.web_sign_in_start()
        self.assertEqual(started["request_id"], "r1")
        self.assertEqual(self.client.web_sign_in_poll("r1", started["poll_secret"]), {"state": "waiting"})
        self.assertEqual(self.server.hits[-1]["headers"]["x-poll-secret"], "s" * 20)

    def test_poll_with_wrong_secret_is_not_found(self):
        with self.assertRaises(DashboardError) as caught:
            self.client.web_sign_in_poll("r1", "t" * 20)
        self.assertEqual(caught.exception.kind, "not_found")

    def test_post_pdi_result_is_idempotent_by_id(self):
        body = {"work_order": "WO-S00479", "serial": "WO-S00479-1-001"}
        answer = self.client.post_pdi_result(body, "cid-0123456789")
        self.assertEqual(answer["inspection_id"], 2)
        hit = self.server.hits[-1]
        self.assertEqual(hit["headers"]["idempotency-key"], "cid-0123456789")
        self.assertEqual(hit["body"]["client_result_id"], "cid-0123456789")

    def test_post_pdi_result_refusal_is_a_dead_letter_kind(self):
        with self.assertRaises(DashboardError) as caught:
            self.client.post_pdi_result({"serial": "BAD"}, "cid-0123456789")
        self.assertEqual(caught.exception.kind, "rejected")

    def test_pdi_results_query_is_quoted(self):
        self.assertEqual(self.client.pdi_results("WO-S00479-1")["work_order"], "WO-S00479-1")
        self.assertTrue(self.server.hits[-1]["path"].endswith("?work_order=WO-S00479-1"))

    def test_existing_calls_unchanged(self):
        with self.assertRaises(DashboardError) as caught:
            self.client.serial("nothing")
        self.assertEqual(caught.exception.kind, "not_found")


if __name__ == "__main__":
    unittest.main()
