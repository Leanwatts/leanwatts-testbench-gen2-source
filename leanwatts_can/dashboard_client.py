"""Bench client for the LeanWatts dashboard EoL API. Standard library only; importing performs no I/O."""
from __future__ import annotations

import hashlib
import json
import re
import socket
from datetime import datetime
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener

from . import tls

MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_REQUEST_BYTES = 2 * 1024 * 1024
MAX_TEST_REPORT_BYTES = 8 * 1024 * 1024   # one work order's report as JSON (a row per serial)
MAX_DOWNLOAD_BYTES = 32 * 1024 * 1024     # one PDF or CSV
MAX_ARCHIVE_REQUEST_BYTES = 12 * 1024 * 1024  # one report file of at most 8 MiB, as base64
ARCHIVE_TIMEOUT = 60
DOWNLOAD_TIMEOUT = 45                     # the PDF of a long work order takes Ops a while
API_PREFIX = "/api/v1/eol"
USER_AGENT = "Leanwatts-Testbench-Gen2-EoL"
LOOPBACK_HOSTS = ("127.0.0.1", "localhost")
_API_KEY = re.compile(r"[A-Za-z0-9_.\-]{16,256}")
NOT_DEPLOYED_MESSAGE = "Ops cannot take debug reports yet. Save the report to a file instead."
REPORTS_NOT_DEPLOYED_MESSAGE = "Ops needs an update for this page."
ARCHIVE_NOT_DEPLOYED_MESSAGE = "Ops cannot take report files yet. They are kept and sent after Ops is updated."
_ERROR_CODE = re.compile(r"[a-z_]{1,64}")


class DashboardError(Exception):
    """kind is one of: auth, not_deployed, not_found, rejected, throttled, too_large, network, server."""

    def __init__(self, kind, status, message, code=""):
        super().__init__(message)
        self.kind = kind
        self.status = status
        self.message = message
        self.code = code  # the dashboard's vetted error code (for example "no_recipe"), or ""


class _NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Returning None makes urllib raise HTTPError for the 3xx status; nothing is followed.
        return None


def checked_base_url(value, *, allow_loopback_http=False):
    """Return scheme://host[:port] for the dashboard. HTTPS only, except loopback when explicitly allowed (tests)."""
    if not isinstance(value, str) or not value.strip() or len(value) > 2048:
        raise ValueError("Enter the dashboard address, for example https://ops.example.com.")
    value = value.strip()
    if any(ord(c) < 33 or ord(c) > 126 for c in value):
        raise ValueError("The dashboard address must not contain spaces or control characters.")
    try:
        parsed = urlsplit(value)
        parsed.port  # rejects malformed ports
    except ValueError:
        raise ValueError("The dashboard address is not valid.") from None
    host = parsed.hostname or ""
    if not host or parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in ("", "/"):
        raise ValueError("Enter only the dashboard address, without a path, query, or sign-in details.")
    scheme = parsed.scheme.lower()
    if scheme == "https":
        pass
    elif scheme == "http" and allow_loopback_http and host in LOOPBACK_HOSTS:
        pass
    else:
        raise ValueError("The dashboard address must use HTTPS.")
    authority = f"[{host}]" if ":" in host else host
    return scheme + "://" + authority + (f":{parsed.port}" if parsed.port else "")


def _error_info(exc, api_key=""):
    """Return (code, text) from a dashboard error body. The code must match a strict pattern; the text is the
    server's own short message, stripped of control characters, with the API key masked and the length capped."""
    try:
        body = exc.read(4096)
    except OSError:
        return "", ""
    try:
        data = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeError):
        return "", ""
    if not isinstance(data, dict):
        return "", ""
    error = data.get("error")
    error = error if isinstance(error, dict) else {}
    code = error.get("code", "")
    code = code if isinstance(code, str) and _ERROR_CODE.fullmatch(code) else ""
    text = ""
    for candidate in (error.get("message"), error.get("detail"), data.get("detail"), data.get("message")):
        if isinstance(candidate, str) and candidate.strip():
            text = candidate
            break
    if api_key:
        text = text.replace(api_key, "***")
    text = " ".join("".join(c if c.isprintable() else " " for c in text).split())
    if len(text) > 200:
        text = text[:199].rstrip() + "\u2026"
    return code, text


KEY_REFUSED = ("Ops did not accept this station's key, so nobody can sign in here. "
               "Ask an admin for a new key and enter it in Settings > Dashboard.")


def _status_error(status, code, text=""):
    suffix = f" ({code})" if code else ""
    text = text.rstrip(".")
    if text and text != code:
        suffix += ": " + text
    if status == 401:
        return DashboardError("auth", status, "The dashboard did not accept this key (check the key in Settings > Dashboard).")
    if status == 403:
        return DashboardError("auth", status, "This key is not allowed to use the EoL API (it needs a Testing-role user with write access).")
    if status == 404:
        return DashboardError("not_found", status, "The dashboard does not have this item" + suffix + ".")
    if status == 413:
        return DashboardError("too_large", status, "The dashboard refused the report because it is too large" + suffix + ".")
    if status == 429:   # too many calls in a minute with this key; the same request is fine a little later, so it is not refused
        return DashboardError("throttled", status, "Ops is busy. Try again in a minute.")
    if 300 <= status < 400:
        return DashboardError("network", status, "The dashboard address redirected the request. Redirects are refused; check the address.")
    if 400 <= status < 500:
        return DashboardError("rejected", status, "The dashboard refused the request" + suffix + ".")
    return DashboardError("server", status, "The dashboard had a server error" + suffix + ".")


class DashboardClient:
    def __init__(self, base_url, api_key, *, timeout=20, opener=None, allow_loopback_http=False):
        self.base_url = checked_base_url(base_url, allow_loopback_http=allow_loopback_http)
        if not isinstance(api_key, str) or not _API_KEY.fullmatch(api_key.strip()):
            raise ValueError("Enter the dashboard API key exactly as the dashboard issued it.")
        if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or not 0 < timeout <= 60:
            raise ValueError("The dashboard timeout must be between 0 and 60 seconds.")
        self._api_key = api_key.strip()
        self._timeout = float(timeout)
        self._opener = opener or build_opener(_NoRedirects, HTTPSHandler(context=tls.context()))

    def __repr__(self):
        return "DashboardClient(" + self.base_url + ", key=<hidden>)"

    def _request(self, method, path, body=None, *, idempotency_key=None, extra_headers=None, status_errors=None,
                 max_bytes=MAX_RESPONSE_BYTES, max_request=MAX_REQUEST_BYTES, timeout=None):
        """status_errors maps an HTTP status to (kind, message or None). None keeps the server's own short text.
        Used by the person sign-in calls, where 401 means a wrong password and not a refused bench key."""
        headers = {"Accept": "application/json", "User-Agent": USER_AGENT, "X-API-Key": self._api_key}
        headers.update(extra_headers or {})
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
            if len(data) > max_request:
                raise DashboardError("too_large", None, "The report is too large to send.")
            headers["Content-Type"] = "application/json"
        if idempotency_key is not None:
            headers["Idempotency-Key"] = idempotency_key
        request = Request(self.base_url + API_PREFIX + path, data=data, headers=headers, method=method)
        status, _headers, raw = self._exchange(request, status_errors=status_errors, max_bytes=max_bytes, timeout=timeout)
        if status not in (200, 201):
            raise DashboardError("server", status, "The dashboard sent an unexpected response.")
        try:
            value = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeError):
            raise DashboardError("server", status, "The dashboard response was not valid JSON.") from None
        if not isinstance(value, dict):
            raise DashboardError("server", status, "The dashboard response was not a JSON object.")
        return value

    def _exchange(self, request, *, status_errors=None, max_bytes=MAX_RESPONSE_BYTES, timeout=None):
        """One HTTP exchange: (status, headers, body). Every call goes through here, so the size cap, the refused
        redirects and the messages without the key are the same for JSON and for file downloads."""
        try:
            with self._opener.open(request, timeout=timeout or self._timeout) as response:
                status = response.status
                headers = getattr(response, "headers", None) or {}
                raw = response.read(max_bytes + 1)
        except HTTPError as exc:
            # Never copy headers or the key into messages; only a vetted error code and the server's short text.
            code, text = _error_info(exc, self._api_key)
            if status_errors and exc.code in status_errors:
                kind, message = status_errors[exc.code]
                raise DashboardError(kind, exc.code, message or text or "The dashboard refused the request.", code) from None
            error = _status_error(exc.code, code, text)
            error.code = code
            raise error from None
        except (URLError, socket.timeout, OSError, HTTPException):
            raise DashboardError("network", None,
                                 "Could not reach the dashboard over HTTPS. Check this laptop's network connection.") from None
        if len(raw) > max_bytes:
            raise DashboardError("server", status, "The dashboard response is too large.")
        return status, headers, raw

    def _download(self, path, content_type):
        """The bytes of one PDF or CSV. The answer must be the kind of file asked for, whole, and within the cap;
        a sign-in page or a cut-off file is refused, never saved."""
        request = Request(self.base_url + API_PREFIX + path, method="GET", headers={
            "Accept": content_type + ", application/json", "User-Agent": USER_AGENT, "X-API-Key": self._api_key})
        status, headers, raw = self._exchange(request, max_bytes=MAX_DOWNLOAD_BYTES,
                                              timeout=max(self._timeout, DOWNLOAD_TIMEOUT))
        if status != 200:
            raise DashboardError("server", status, "The dashboard sent an unexpected response.")
        sent_type = str(headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if sent_type != content_type or (content_type == "application/pdf" and not raw.startswith(b"%PDF-")) or not raw:
            raise DashboardError("server", status, "The dashboard did not send the file that was asked for.")
        length = str(headers.get("Content-Length") or "")
        if length.isdigit() and int(length) != len(raw):
            raise DashboardError("network", status, "The download was cut off. Try again.")
        return raw

    @staticmethod
    def _ref(value, label):
        if not isinstance(value, str) or not 1 <= len(value.strip()) <= 80:
            raise ValueError(f"Enter a {label}.")
        return quote(value.strip(), safe="")

    def ping(self):
        return self._request("GET", "/ping")

    def work_order_serials(self, ref):
        return self._request("GET", "/work-orders/" + self._ref(ref, "work order number") + "/serials")

    def work_orders(self):
        return self._request("GET", "/work-orders")

    def work_order_recipe(self, ref):
        """The PDI recipe an Ops admin assigned to one work order. A work order with none is DashboardError
        kind "not_found" with code "no_recipe"."""
        return self._request("GET", "/work-orders/" + self._ref(ref, "work order number") + "/recipe")

    def sign_off(self, ref, operator, note=None, station=None):
        """Close one work order. The Idempotency-Key depends only on the work order, so a retry (or a second
        press) can never create a second sign-off; the dashboard answers with the first one."""
        quoted = self._ref(ref, "work order number")
        if not isinstance(operator, str) or not 1 <= len(operator.strip()) <= 120:
            raise ValueError("Sign-off needs the operator name and ID.")
        body = {"operator": operator.strip()}
        if note is not None:
            if not isinstance(note, str) or len(note.strip()) > 1000:
                raise ValueError("The sign-off note must be 1000 characters or fewer.")
            if note.strip():
                body["note"] = note.strip()
        if station is not None and str(station).strip():
            body["station"] = str(station).strip()[:120]
        key = "signoff-" + hashlib.sha256(ref.strip().upper().encode("utf-8")).hexdigest()[:40]
        return self._request("POST", "/work-orders/" + quoted + "/signoff", body, idempotency_key=key)

    def serial(self, serial):
        return self._request("GET", "/serials/" + self._ref(serial, "serial number"))

    def post_report(self, body, client_report_id):
        if not isinstance(body, dict):
            raise ValueError("The report body must be an object.")
        if not isinstance(client_report_id, str) or not 1 <= len(client_report_id) <= 80:
            raise ValueError("The report needs a client report id of up to 80 characters.")
        payload = dict(body, client_report_id=client_report_id)
        return self._request("POST", "/reports", payload, idempotency_key=client_report_id)

    # --- operator sign-in (the person, not the bench key; the key only carries the right to ask)
    _SIGN_IN_ERRORS = {
        401: ("credentials", "Employee number or password is incorrect."),
        403: ("not_eligible", None),
        429: ("throttled", "Too many sign-in attempts. Wait a few minutes and try again."),
    }

    def operator_sign_in(self, employee_id, password):
        """Employee number + password. Returns {"person": {"name", "employee_id"}, "method": "password"}.
        A wrong password is DashboardError kind "credentials"; an ineligible login is "not_eligible"; a bench
        key that Ops refuses is "auth"."""
        if not isinstance(employee_id, str) or not 1 <= len(employee_id.strip()) <= 64:
            raise ValueError("Enter your employee number.")
        if not isinstance(password, str) or not 1 <= len(password) <= 256:
            raise ValueError("Enter your password.")
        try:
            return self._request("POST", "/operator/sign-in", {"employee_id": employee_id.strip(), "password": password},
                                 status_errors=self._SIGN_IN_ERRORS)
        except DashboardError as exc:
            if exc.kind == "credentials" and self._key_refused():
                raise DashboardError("auth", exc.status, KEY_REFUSED, exc.code) from None
            raise

    def _key_refused(self):
        """Ops answers 401 both for a wrong password and for a bench key it refuses (revoked, expired). The ping
        carries only the key, so a 401 there means the key. Any other answer leaves the password message as it was."""
        try:
            self.ping()
        except DashboardError as exc:
            return exc.kind == "auth" and exc.status == 401
        return False

    def web_sign_in_start(self):
        """Ask the dashboard for a browser sign-in. Returns {"request_id", "poll_secret", "url", "expires_at"}."""
        return self._request("POST", "/operator/web-sign-in", {})

    def web_sign_in_poll(self, request_id, poll_secret):
        """{"state": "waiting"|"denied"|"expired"} or, once, {"state": "allowed", "person": {...}, "method": "web"}."""
        if not isinstance(poll_secret, str) or not 8 <= len(poll_secret) <= 256 or any(ord(c) < 33 or ord(c) > 126 for c in poll_secret):
            raise ValueError("The sign-in request is not valid.")
        return self._request("GET", "/operator/web-sign-in/" + self._ref(request_id, "sign-in request"),
                             extra_headers={"X-Poll-Secret": poll_secret},
                             status_errors={404: ("not_found", "This sign-in request is no longer valid.")})

    # --- PDI results
    def post_pdi_result(self, body, client_result_id):
        """One PDI attempt of a work-order run. Idempotent by client_result_id (a replay answers 200)."""
        if not isinstance(body, dict):
            raise ValueError("The PDI result must be an object.")
        if not isinstance(client_result_id, str) or not 1 <= len(client_result_id) <= 80:
            raise ValueError("The PDI result needs a client result id of up to 80 characters.")
        payload = dict(body, client_result_id=client_result_id)
        return self._request("POST", "/pdi-results", payload, idempotency_key=client_result_id)

    def pdi_results(self, work_order):
        """Latest PDI result per serial for one work order."""
        return self._request("GET", "/pdi-results?work_order=" + self._ref(work_order, "work order number"))

    # --- test reports: one work order, one serial (asked by the owner, 2026-12-22). Read only.
    @staticmethod
    def _report_call(call, *args, **kwargs):
        """404 has two meanings here. With the route's own code (unknown_work_order, unknown_serial) the item does not
        exist; any other 404 or a 405 means this Ops is older than these pages (kind "not_deployed")."""
        try:
            return call(*args, **kwargs)
        except DashboardError as exc:
            if exc.status == 405 or (exc.status == 404 and not exc.code.startswith("unknown_")):
                raise DashboardError("not_deployed", exc.status, REPORTS_NOT_DEPLOYED_MESSAGE, exc.code) from None
            raise

    def work_order_test_report(self, ref):
        """Every serial of one work order with its result, in the order to show them."""
        path = "/work-orders/" + self._ref(ref, "work order number") + "/report"
        return self._report_call(self._request, "GET", path, max_bytes=MAX_TEST_REPORT_BYTES)

    def work_order_test_report_pdf(self, ref):
        path = "/work-orders/" + self._ref(ref, "work order number") + "/report/pdf"
        return self._report_call(self._download, path, "application/pdf")

    def work_order_test_report_csv(self, ref):
        path = "/work-orders/" + self._ref(ref, "work order number") + "/report/csv"
        return self._report_call(self._download, path, "text/csv")

    def serial_test_report(self, serial):
        """Every attempt of one serial, newest first."""
        return self._report_call(self._request, "GET", "/serials/" + self._ref(serial, "serial number") + "/test-report")

    def serial_test_report_pdf(self, serial):
        path = "/serials/" + self._ref(serial, "serial number") + "/test-report/pdf"
        return self._report_call(self._download, path, "application/pdf")

    # --- the long-term archive (asked by the owner, 2026-12-23). Ops keeps the files in Drive; the bench never does.
    def post_archive_file(self, body, client_file_id):
        """One report file. Idempotent by client_file_id. Any 404 or 405 means this Ops is older than the archive
        (kind "not_deployed"): the file stays queued."""
        if not isinstance(body, dict):
            raise ValueError("The report file must be an object.")
        if not isinstance(client_file_id, str) or not 8 <= len(client_file_id) <= 80:
            raise ValueError("The report file needs a client file id of 8 to 80 characters.")
        older = ("not_deployed", ARCHIVE_NOT_DEPLOYED_MESSAGE)
        return self._request("POST", "/archive-files", dict(body, client_file_id=client_file_id),
                             idempotency_key=client_file_id, status_errors={404: older, 405: older},
                             max_request=MAX_ARCHIVE_REQUEST_BYTES, timeout=max(self._timeout, ARCHIVE_TIMEOUT))

    def work_order_archive(self, ref):
        """Where Ops keeps the report files of one work order: {"connected", "folder_url", "files"}."""
        path = "/work-orders/" + self._ref(ref, "work order number") + "/archive"
        return self._report_call(self._request, "GET", path)

    # --- debug reports
    def send_debug_report(self, bundle):
        """POST /debug-reports with the redacted bundle. Success is 201 {"id": int, "received_at": ISO}.
        404/405 mean the dashboard does not take debug reports yet (kind "not_deployed")."""
        if not isinstance(bundle, dict) or not isinstance(bundle.get("files"), dict):
            raise ValueError("The debug report must be an object with files.")
        return self._request("POST", "/debug-reports", bundle, status_errors={
            404: ("not_deployed", NOT_DEPLOYED_MESSAGE), 405: ("not_deployed", NOT_DEPLOYED_MESSAGE)})

    def get_report(self, report_id):
        return self._request("GET", "/reports/" + self._ref(report_id, "report id"))

    @staticmethod
    def clock_skew_seconds(ping_result, local_now):
        """Server clock minus local clock, in seconds (positive when this laptop runs slow)."""
        if not isinstance(ping_result, dict) or not isinstance(ping_result.get("server_time"), str):
            raise ValueError("The dashboard did not report its time.")
        if not isinstance(local_now, datetime) or local_now.tzinfo is None:
            raise ValueError("The local time must include a timezone.")
        try:
            server = datetime.fromisoformat(ping_result["server_time"])
        except ValueError:
            raise ValueError("The dashboard time is not valid.") from None
        if server.tzinfo is None:
            raise ValueError("The dashboard time must include a timezone.")
        return round((server - local_now).total_seconds(), 1)
