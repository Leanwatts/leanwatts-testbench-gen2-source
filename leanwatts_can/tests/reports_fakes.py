"""Made-up test reports and a fake dashboard client for the Test reports tests. No network, no names of people."""
import threading

from leanwatts_can.dashboard_client import DashboardError

WO = "WO-S00473"
DRIVE = "https://drive.google.com/drive/folders/example"
PDF, CSV = b"%PDF-1.4 fake", b"\xef\xbb\xbfSerial,Result\r\n"


def row(n, result, **kw):
    tested = result is not None
    data = {"serial": f"{WO}-1-{n:03d}", "seq": n, "line_token": "1", "product": "Charger 57 V 25 A", "is_buffer_stock": False,
            "rejected": False, "reworked": False, "replaced_by_serial": None, "result": result,
            "tested_at": f"2026-12-22T05:{n % 60:02d}:00+00:00" if tested else None, "station": "LW-EOL-01" if tested else None,
            "ocv_v": 56.32 + n / 1000 if tested else None, "cutoff_v": 56.9 if tested else None, "peak_a": 24.88 if tested else None,
            "attempts": 1 if tested else 0, "reason": "Cutoff 56.295 V is outside 56.5 to 57.5 V" if result == "fail" else None,
            "eol_report_id": None}
    data.update(kw)
    return data


def report(fail=2, review=3, passed=10, untested=5, number=WO, **kw):
    """In the server's order: fail, review, pass, not tested."""
    rows, n = [], 0
    for count, result in ((fail, "fail"), (review, "review"), (passed, "pass"), (untested, None)):
        for _ in range(count):
            n += 1
            rows.append(row(n, result))
    tested = fail + review + passed
    data = {"wo_number": number, "work_order_id": "wo-1", "order": "S00473", "customer": "Example Customer",
            "products": ["Charger 57 V 25 A"], "as_of": "2026-12-22T05:34:00+00:00", "signoff": None,
            "summary": {"units": n, "tested": tested, "passed": passed, "failed": fail, "review": review, "untested": untested,
                        "first_time_pass": {"passed": passed, "of": tested, "pct": round(100 * passed / tested, 1) if tested else None}},
            "serials": rows}
    data.update(kw)
    return data


def attempt(no, of, result="fail", **kw):
    bad = result != "pass"
    data = {"id": f"id-{no}", "no": no, "of": of, "stage": "pdi", "stage_label": "PDI", "result": result,
            "recorded_at": f"2026-12-22T05:{10 + no}:00+00:00", "station": "LW-EOL-01", "operator": "Test Operator",
            "operator_employee_id": "LW-000", "tool_version": "1.2.15", "session_id": "S1", "attempt_id": f"A{no}", "reading_count": 60,
            "readings": [
                {"key": "ocv", "label": "Open-circuit voltage", "text": "56.320 V", "value": 56.32, "limit": None, "result": None},
                {"key": "v53", "label": "53 V point", "text": "53.000 V, 24.874 A", "value": None, "limit": None, "result": None},
                {"key": "v55", "label": "55 V point", "text": "55.000 V, 24.861 A", "value": None, "limit": None, "result": None},
                {"key": "peak", "label": "Peak current", "text": "24.880 A", "value": 24.88, "limit": "above 24 A", "result": "pass"},
                {"key": "cutoff", "label": "Cutoff voltage", "text": "56.295 V", "value": 56.295, "limit": "56.5 to 57.5 V",
                 "result": "fail" if bad else "pass"},
                {"key": "power", "label": "Max power", "text": "1400.6 W", "value": 1400.6, "limit": None, "result": None},
                {"key": "eff", "label": "Efficiency (unverified)", "text": None, "value": None, "limit": None, "result": None}],
            "reasons": ["Cutoff 56.295 V is outside 56.5 to 57.5 V"] if bad else [],
            "info": ["Output collapse confirmed at 1.1 A"], "warnings": [],
            "suggestion": {"title": "Cutoff voltage was outside the allowed range",
                           "meaning": "The charger stopped charging at a voltage that is too low or too high.",
                           "causes": ["Voltage calibration of the charger", "Loose sense wiring at the load"],
                           "steps": ["Check the output leads and the sense wires.", "Test this charger again.",
                                     "If it fails again, send it for calibration."], "same_in_work_order": 3} if bad else None}
    data.update(kw)
    return data


def serial_report(serial=f"{WO}-1-001", result="fail", attempts=None, **kw):
    data = {"serial": serial, "akasa_serial": "", "wo_number": WO, "customer": "Example Customer", "product": "Charger 57 V 25 A",
            "is_buffer_stock": False, "rejected": False, "reworked": False, "replaced_by_serial": None, "result": result,
            "eol_report_id": None, "log_note": "Readings and log lines are kept on the bench that ran the test.",
            "attempts": [attempt(2, 2), attempt(1, 2, "review")] if attempts is None else attempts}
    data.update(kw)
    return data


class FakeClient:
    """Answers from a dict; an Exception is raised. `gate` holds every answer back until it is set."""

    def __init__(self):
        self.reports = {WO: report()}
        self.serials = {}
        self.archive = {"connected": True, "work_order": WO, "folder_url": DRIVE, "files": []}
        self.error = None
        self.calls = []
        self.threads = set()
        self.gate = threading.Event()
        self.gate.set()

    def _answer(self, name, key, value):
        self.calls.append((name, key))
        self.threads.add(threading.get_ident())
        self.gate.wait(5)
        if self.error is not None:
            raise self.error
        return value

    def work_order_test_report(self, ref):
        if ref.upper() not in self.reports:
            self.calls.append(("report", ref))
            raise DashboardError("not_found", 404, "x", "unknown_work_order")
        return self._answer("report", ref, self.reports[ref.upper()])

    def serial_test_report(self, serial):
        return self._answer("serial", serial, self.serials.get(serial) or serial_report(serial))

    def work_order_test_report_pdf(self, ref):
        return self._answer("pdf", ref, PDF)

    def work_order_test_report_csv(self, ref):
        return self._answer("csv", ref, CSV)

    def serial_test_report_pdf(self, serial):
        return self._answer("serial_pdf", serial, PDF)

    def work_order_archive(self, ref):
        return self._answer("archive", ref, self.archive)
