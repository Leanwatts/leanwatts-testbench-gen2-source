"""Fake PdiService for the UI tests. Mirrors the facade in the contract; opens no port and no database."""
import threading

from leanwatts_can.pdi.service import AttemptResult, InstrumentCheck, ScanResult


class FakeAttemptResult(AttemptResult):
    def __init__(self, result="PASS", attempt_no=1, simulation=False, payload=None, shutdown_verified=True,
                 reasons=(), warnings=()):
        measurements = {"ocv_v": 57.31, "v53": {"v": 53.0, "a": 24.6, "ac_v": 230.1, "ac_a": 6.9, "pf": 0.99},
                        "v55": {"v": 55.0, "a": 24.5, "ac_v": 230.0, "ac_a": 7.0, "pf": 0.99},
                        "cutoff_v": 57.1, "peak_a": 24.7, "max_power_w": 1410.0, "efficiency_pct": 92.1,
                        "efficiency_validated": False}
        super().__init__(result, list(reasons), list(warnings), measurements, simulation, shutdown_verified, attempt_no)
        self._payload = payload

    def to_dashboard_payload(self):
        return None if self.simulation else self._payload


class FakeSession:
    def __init__(self, service, mode, work_order, first, last, stage, operator, worklist):
        self.service, self.id = service, "S-2026-12-15T10-00-00Z"
        self.mode, self.work_order, self.stage, self.operator = mode, work_order, stage, operator
        self.range, self.worklist = ((first, last) if mode == "wo" else None), worklist
        self.attempts = {}
        self.calls = []
        self.ended = self.paused = False

    def edit_range(self, first, last):
        if self.mode != "wo":
            raise ValueError("An individual test has no range.")
        if first > last:
            raise ValueError("The first position must not be above the last.")
        self.range = (first, last)

    def scan(self, akasa_serial, oem_serial=None):
        if self.mode == "wo" and not oem_serial:
            return ScanResult("oem_required", "Enter the OEM serial.", akasa_serial, None, 0)
        listed = {item["serial"] for item in ((self.worklist or {}).get("serials") or [])}
        if self.mode == "wo" and listed and oem_serial not in listed:
            return ScanResult("oem_not_in_work_order", f"{oem_serial} is not a unit of {self.work_order}.", akasa_serial, oem_serial, 0)
        if akasa_serial in self.attempts:
            return ScanResult("retest_needs_confirm", f"{akasa_serial} was tested {self.attempts[akasa_serial]} time(s).",
                              akasa_serial, oem_serial, self.attempts[akasa_serial])
        return ScanResult("ok", "", akasa_serial, oem_serial, 0)

    def take_over(self, operator):
        self.handed_over_to = operator
        self.operator = operator

    def adopt_worklist(self, worklist, oem=None):
        self.worklist = worklist.to_dict() if hasattr(worklist, "to_dict") else worklist
        return oem in {item["serial"] for item in self.worklist["serials"]}

    def start_attempt(self, akasa_serial, oem_serial, *, confirm_retest, callbacks, stop):
        self.calls.append((akasa_serial, oem_serial, confirm_retest))
        outcome = self.service.outcome
        callbacks.on_phase("ocv", "running")  # real names: ocv, cv53, cv55, cutoff
        callbacks.on_reading({"v": 57.3, "a": 0.0})
        if self.service.prompt_charger:
            if not callbacks.on_prompt("charger_on", "Switch the charger on now."):
                self.service.prompted_declined = True
                raise RuntimeError("Cancelled at the charger prompt.")
        callbacks.on_phase("ocv", "done")
        callbacks.on_phase("cv53", "running")
        callbacks.on_reading({"v": 53.0, "a": 24.6, "ac_v": 230.0, "ac_a": 6.9, "pf": 0.99})
        callbacks.on_phase("cv53", "done")
        if self.service.block.is_set():
            stop.wait(5)
        self.attempts[akasa_serial] = self.attempts.get(akasa_serial, 0) + 1
        result = FakeAttemptResult(outcome, self.attempts[akasa_serial], simulation=self.service.simulation,
                                   payload=self.service.payload_for(self, akasa_serial, oem_serial, self.attempts[akasa_serial]))
        self.last = result
        return result

    def coverage(self):
        if self.mode != "wo":
            return {"total": 0, "tested": len(self.attempts), "pending": []}
        first, last = self.range
        tested = len(self.attempts)
        return {"total": last - first + 1, "tested": tested, "pending": [f"{n:04d}" for n in range(first, last + 1)][tested:]}

    def rows(self):
        return [{"number": index + 1, "serial": serial, "oem": None, "result": "PASS", "attempts": count,
                 "ocv_v": 57.31, "cutoff_v": 57.1, "peak_a": 24.7, "v55": {"v": 55.0, "a": 24.5}}
                for index, (serial, count) in enumerate(self.attempts.items())]

    def pause(self):
        self.paused = True

    def end(self):
        self.ended = True


class FakePdiService:
    def __init__(self, *, outcome="PASS", simulation=False, prompt_charger=False):
        self.outcome, self.simulation, self.prompt_charger = outcome, simulation, prompt_charger
        self.block = threading.Event()
        self.prompted_declined = False
        self.sessions = []
        self.saved_recipes = []
        self.checks = []
        self.exports = []
        self.interrupted = []
        self._recipe = None

    def payload_for(self, session, akasa, oem, attempt):
        if session.mode != "wo":
            return None
        return {"work_order": session.work_order, "serial": oem, "akasa_serial": akasa, "stage": session.stage,
                "attempt": attempt, "result": self.outcome.lower(), "recorded_at": "2026-12-15T10:00:00Z",
                "operator": {"name": session.operator.name, "employee_id": session.operator.employee_id,
                             "method": session.operator.method},
                "tool_version": "1.2.0", "measurements": {"efficiency_validated": False}, "warnings": [], "reasons": [],
                "recipe": {}, "report": {}}

    def find_eic_ports(self):
        return [{"port": "COM7", "description": "USB Serial Converter 0403:6001"}]

    def find_load_ports(self):
        return [{"port": "COM4", "description": "USB-SERIAL CH340 1A86:55D3"}]

    def check_instruments(self, load_port, eic_port):
        self.checks.append((load_port, eic_port))
        return InstrumentCheck(True, True, True, ["Load input is OFF."], "M8437B", "EIC analyzer")

    def recipe(self):
        from leanwatts_can.pdi.recipe import Recipe
        return self._recipe or Recipe()

    def save_recipe(self, values):
        from leanwatts_can.pdi.recipe import validate
        self._recipe = validate(values)
        self.saved_recipes.append(values)
        return self._recipe

    def list_sessions(self):
        return [{"id": s.id, "mode": s.mode, "work_order": s.work_order, "stage": s.stage, "ended": s.ended,
                 "created_at": "2026-12-15T10:00:00Z", "attempts": len(s.attempts), "tested": len(s.attempts)}
                for s in self.sessions]

    def open_session(self, *, mode, work_order, first, last, operator, worklist, stage="pdi"):
        session = FakeSession(self, mode, work_order, first, last, stage, operator, worklist)
        self.sessions.append(session)
        return session

    def resume_session(self, session_id):
        session = next(s for s in self.sessions if s.id == session_id)
        if session.ended:
            raise ValueError("That session is closed.")
        return session

    def interrupted_attempts(self):
        return self.interrupted

    def import_backup(self, path):
        self.exports.append(("import", path))
        return "S-restored"

    def export_backup(self, session_id, path):
        self.exports.append(("backup", session_id, path))

    def export_akasa_xlsx(self, session_id, dest, dispatch_date):
        self.exports.append(("xlsx", session_id, dest, dispatch_date))

    def export_full_csv(self, session_id, dest):
        self.exports.append(("full_csv", session_id, dest))

    def export_range_csv(self, session_id, dest):
        self.exports.append(("range_csv", session_id, dest))


def worklist_payload(wo="WO-S00479", count=3):
    return {"wo_number": wo, "work_order_id": 1, "as_of": "2026-12-15T09:00:00Z",
            "serials": [{"serial": f"{wo}-1-{n:03d}"} for n in range(1, count + 1)]}
