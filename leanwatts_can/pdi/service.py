"""PDI facade used by the UI. No Qt imports.

Usage (UI):  svc = PdiService(data_dir, load_factory=..., eic_factory=..., tool_version="1.2.0")
             check = svc.check_instruments(load_port, eic_port)          # read-only; load input stays OFF
             sess = svc.open_session(mode="wo", work_order="WO-S00479-1", first=1, last=100, stage="pre_potting",
                                     operator=Operator("Name", "LW-131", "password"), worklist=worklist_dict)
             sess.scan(akasa, oem) -> ScanResult;  sess.start_attempt(...) BLOCKS (run it on a worker thread)

`data_dir` is the PDI folder itself (e.g. calibration_data/pdi): it holds pdi.sqlite and the optional akasa_logo.png.
`load_factory(port)` / `eic_factory(port)` return objects with the PdiLoad / Eic API (see load.py, eic.py); the ports
last given to a successful check_instruments() (or set_ports()) are what start_attempt() opens.
A run with fake instruments (obj.simulation True) is marked simulation, graded SIMULATION, never sent to Ops.
"""
from __future__ import annotations

import json
import hashlib
import re
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from . import eic as eic_mod
from . import exports, report_files, serials as sr, wo_recipe
from .cycle import PdiCycle, iso
from .grading import grade
from .load import LoadError
from .recipe import DEFAULTS, Recipe, validate
from .store import Store
from .summary import summarise

# One PDI, not two potting stages (2026-12-16). "pdi" is what every new session carries; the two old values stay
# accepted so a session saved by an earlier version still opens, resumes and exports.
DEFAULT_STAGE = "pdi"
STAGES = ("pdi", "pre_potting", "post_potting")
RESULT_TO_DASH = {"PASS": "pass", "FAIL": "fail", "REVIEW": "review"}


@dataclass
class Operator:
    name: str
    employee_id: Optional[str] = None
    method: str = "local"  # "password" | "web" | "local"

    def label(self) -> str:
        return f"{self.name} ({self.employee_id})" if self.employee_id else self.name

    def to_dict(self) -> dict:
        return {"name": self.name, "employee_id": self.employee_id, "method": self.method}


@dataclass
class InstrumentCheck:
    ok: bool
    load_ok: bool
    eic_ok: bool
    messages: list = field(default_factory=list)
    load_identity: str = ""
    eic_identity: str = ""


@dataclass
class ScanResult:
    status: str  # ok|retest_needs_confirm|oem_required|oem_not_in_work_order|out_of_range|wrong_prefix
    message: str = ""
    akasa_serial: str = ""
    oem_serial: Optional[str] = None
    attempts: int = 0
    previous_result: Optional[str] = None


@dataclass
class Callbacks:
    on_phase: Callable[[str, str], None] = lambda name, state: None   # name: ocv|cv53|cv55|cutoff; state: running|done
    on_reading: Callable[[dict], None] = lambda reading: None
    on_prompt: Callable[[str, str], bool] = lambda kind, text: True    # "charger_on" blocks until confirmed
    on_log: Callable[[str], None] = lambda text: None
    on_final: Callable[[str, float], None] = lambda stage, value: None  # the accepted value of a finished stage
    on_dc: Callable[[float, float], None] = lambda v, a: None
    on_aft: Callable[[str, str, str], None] = lambda key, state, value: None


@dataclass
class AttemptResult:
    result: str
    reasons: list
    warnings: list
    measurements: dict
    simulation: bool
    shutdown_verified: bool
    attempt_no: int
    attempt_id: str = ""
    serial: str = ""
    oem: Optional[str] = None
    details: dict = field(default_factory=dict)
    _payload: Optional[dict] = field(default=None, repr=False)

    def to_dashboard_payload(self) -> Optional[dict]:
        """Contract A2 body, or None for simulation / individual mode / interrupted attempts."""
        return dict(self._payload) if self._payload else None


def _now_iso(clock) -> str:
    return iso(clock())


class PdiSession:
    def __init__(self, svc: "PdiService", row: dict):
        self._svc = svc
        self._row = row

    # ---- identity
    id = property(lambda s: s._row["id"])
    mode = property(lambda s: s._row["mode"])
    worklist = property(lambda s: s._row.get("worklist"))
    work_order = property(lambda s: s._row.get("work_order"))
    stage = property(lambda s: s._row["stage"])
    ended = property(lambda s: bool(s._row.get("ended_at")))

    @property
    def wo_recipe(self):
        """The Ops recipe this session's attempts run with (None when the station setting is off or none is loaded)."""
        return self._svc.session_wo_recipe(self.id)

    def set_wo_recipe(self, found):
        self._svc.set_session_wo_recipe(self.id, found)

    @property
    def operator(self) -> Operator:
        o = self._row["operator"]
        return Operator(o.get("name", ""), o.get("employee_id"), o.get("method", "local"))

    def set_operator(self, op: Operator):
        """Change the signed-in operator for attempts from now on (e.g. after resume)."""
        self._svc.store.update_session(self.id, operator=op.to_dict())
        self._row["operator"] = op.to_dict()

    def take_over(self, op: Operator):
        """Shift handover: another operator carries on this session. The change is written into the session history with
        both names; attempts already run keep the operator who ran them, new ones carry `op`."""
        if self.ended:
            raise ValueError("The session is closed.")
        before = self.operator
        if (before.employee_id or None) == (op.employee_id or None) and before.name == op.name:
            return
        ch = list(self._row.get("changes") or [])
        ch.append({"at": _now_iso(self._svc.clock),
                   "handover": {"from": {"name": before.name, "employee_id": before.employee_id},
                                "to": {"name": op.name, "employee_id": op.employee_id}}})
        self._svc.store.update_session(self.id, operator=op.to_dict(), changes=ch)
        self._refresh()

    @property
    def range(self):
        r = self._row
        return None if r.get("range_first") is None else (r["range_first"], r["range_last"])

    def _refresh(self):
        self._row = self._svc.store.session(self.id)

    def attempts(self) -> list:
        return self._svc.store.attempts(self.id)

    # ---- range
    def edit_range(self, first, last):
        if self.ended:
            raise ValueError("The session is closed.")
        if self.mode != "wo":
            raise ValueError("An individual test has no range.")
        a, b = sr.validate_range(first, last)
        for t in self.attempts():
            if (t.get("recipe") or {}).get("scan_mode") == "akasa":
                continue
            n = sr.position(t, self.worklist)
            if n is None or not a <= n <= b:
                raise ValueError(f"Keep already tested serial {t.get('oem') or t['serial']} inside the range.")
        ch = list(self._row.get("changes") or [])
        ch.append({"at": _now_iso(self._svc.clock), "from": {"first": self.range[0], "last": self.range[1]},
                   "to": {"first": a, "last": b}})
        self._svc.store.update_session(self.id, range_first=a, range_last=b, changes=ch)
        self._refresh()

    def adopt_worklist(self, worklist, oem=None):
        """Take Ops' newer serial list into this session (units added after it started, such as the replacement for a
        written-off charger). The range grows to take in `oem`, the unit being scanned, when the new list holds it;
        nothing already tested can leave the range. Returns True when `oem` is on the new list."""
        if self.ended:
            raise ValueError("The session is closed.")
        if hasattr(worklist, "to_dict"):
            worklist = worklist.to_dict()
        fields = {"worklist": worklist}
        known = sr.worklist_serials(worklist)
        found = bool(oem) and known is not None and sr.normalise(oem) in known
        if found and self.mode == "wo" and self.range:
            n = sr.position({"oem": sr.normalise(oem), "serial": ""}, worklist)
            lo, hi = self.range
            if n is not None and not lo <= n <= hi:
                new = (min(lo, n), max(hi, n))
                ch = list(self._row.get("changes") or [])
                ch.append({"at": _now_iso(self._svc.clock), "from": {"first": lo, "last": hi},
                           "to": {"first": new[0], "last": new[1]}, "why": f"{oem} added on Ops after the session started"})
                fields.update(range_first=new[0], range_last=new[1], changes=ch)
        self._svc.store.update_session(self.id, **fields)
        self._refresh()
        return found

    # ---- scanning
    def _seed(self):
        for t in self.attempts():
            p = sr.parse(t["serial"])
            if p:
                return p
        return None

    def scan(self, akasa_serial, oem_serial=None) -> ScanResult:
        full = sr.normalise(akasa_serial)
        oem = sr.normalise(oem_serial) or None
        mode = self._svc.recipe().scan_mode if self._svc.variant == "baxy" else None
        if self._svc.variant == "standard":
            mode = "work_order"
        if mode == "akasa":
            oem = None
        elif mode in ("work_order", "shared"):
            full = ""
        res = lambda st, msg, **k: ScanResult(st, msg, full, oem, **k)
        if not oem and mode != "akasa":
            return res("oem_required", "Scan the OEM serial for this unit.")
        if mode in ("akasa", "both") and not full:
            return res("akasa_required", "Scan the AKASA serial for CAN verification.")
        if self.mode == "wo" and full and mode is None:
            p = sr.parse(full)
            if not p or not p.prefix:
                return res("wrong_prefix", "Scan the full charger serial with four ending digits, with or without SB50AL.")
            lo, hi = self.range
            if not lo <= p.n <= hi:
                return res("out_of_range", f"{sr.pad(p.n)} is outside {sr.pad(lo)} – {sr.pad(hi)}. Edit the range to include it.")
            seed = self._seed()
            if seed and (p.prefix != seed.prefix or p.suffix != seed.suffix):
                return res("wrong_prefix", f"Wrong work-order format. Expected {seed.prefix}####{seed.suffix}. "
                                           "Check the label or switch work orders.")
        if self.mode == "wo" and mode != "akasa":
            known = sr.worklist_serials(self._row.get("worklist"))
            if mode in ("both", "work_order") and known is None:
                from ..serial_numbers import split_serial_parts
                parts = split_serial_parts(oem)
                if not parts or parts[0] != sr.normalise(self.work_order):
                    return res("oem_not_in_work_order", "Scan a serial for the selected work order.")
            if known is not None and oem not in known:
                return res("oem_not_in_work_order", f"{oem} is not a unit of {self.work_order}.")
            n = sr.position({"oem": oem, "serial": "" if mode else full}, self.worklist)
            lo, hi = self.range
            if n is None or not lo <= n <= hi:
                return res("out_of_range", "Check the OEM serial against the selected work-order range.")
        same = [t for t in self.attempts() if sr.identity(t) == sr.identity({"oem": oem,"serial": full})]
        if full and oem and any(t["serial"] == full and t.get("oem") and t["oem"] != oem for t in self.attempts()):
            return res("label_conflict", "This AKASA serial is already assigned to a different OEM serial.")
        prev = same[-1] if same else self._svc.store.last_for_oem(oem)
        if full and not prev:
            prev = self._svc.store.last_for_serial(full)
        if prev:
            where = f"Attempt {len(same) + 1} in this session" if same else "Previously tested on this PC"
            return res("retest_needs_confirm", f"RETEST · Previous result {prev.get('result') or 'REVIEW'} · {where} · "
                                              "Earlier results retained.", attempts=len(same), previous_result=prev.get("result"))
        return res("ok", "Within work-order range" if self.mode == "wo" and oem else "Ready", attempts=0)

    # ---- the attempt
    def start_attempt(self, akasa_serial, oem_serial, *, confirm_retest: bool = False, callbacks: Optional[Callbacks] = None,
                      stop: Optional[threading.Event] = None) -> AttemptResult:
        """BLOCKING. Run on a worker thread. Raises ValueError for a scan the operator must fix."""
        if self.ended:
            raise ValueError("The session is closed.")
        sc = self.scan(akasa_serial, oem_serial)
        if sc.status == "retest_needs_confirm":
            if not confirm_retest:
                raise ValueError("Retest needs confirmation. " + sc.message)
        elif sc.status != "ok":
            raise ValueError(sc.message)
        return self._svc._run_attempt(self, sc, callbacks or Callbacks(), stop or threading.Event())

    # ---- views
    def rows(self) -> list:
        atts = self.attempts()
        count = {}
        for a in atts:
            k = sr.identity(a)
            count[k] = count.get(k, 0) + 1
        out = []
        for a in exports.latest_per_serial(atts):
            m, d = a["measurements"] or {}, a["details"] or {}
            number = sr.position(a, self.worklist)
            out.append({"id": a["id"], "serial": a["serial"], "oem": a.get("oem"), "number": number,
                        "attempt_no": a["attempt_no"], "attempts": count[sr.identity(a)], "result": a["result"],
                        "retest": a["retest"], "previous_result": a["previous_result"], "ocv_v": m.get("ocv_v"),
                        "cutoff_v": m.get("cutoff_v"), "peak_a": m.get("peak_a"), "v53": m.get("v53"), "v55": m.get("v55"),
                        "efficiency_pct": m.get("efficiency_pct"), "efficiency_validated": False,
                        "pf": (m.get("v55") or {}).get("pf"), "reasons": a["reasons"], "warnings": a["warnings"],
                        "interrupted": a["interrupted"], "simulation": a["simulation"], "details": d,
                        "finished_at": a["finished_at"]})
        return out

    def coverage(self) -> dict:
        atts = self.attempts()
        latest = exports.latest_per_serial(atts)
        if self.mode != "wo":
            return {"total": 0, "tested": len(latest), "pending": [], "gaps": [], "counts": _counts(latest),
                    "extra_attempts": len(atts) - len(latest), "original_total": 0}
        lo, hi = self.range
        nums = {}
        for t in latest:
            n = sr.position(t, self.worklist)
            if n is not None:
                nums[n] = t
        pending = sr.pending_positions(lo, hi, nums.keys())
        io, ih = self._row.get("initial_first"), self._row.get("initial_last")
        return {"total": hi - lo + 1, "tested": hi - lo + 1 - len(pending), "pending": [sr.pad(n) for n in pending],
                "gaps": sr.gaps(pending), "counts": _counts(nums.values()), "extra_attempts": len(atts) - len(nums),
                "original_total": (ih - io + 1) if io is not None else hi - lo + 1}

    def pause(self):
        """Save & exit: the session stays open."""
        return None

    def end(self) -> None:
        if not self.ended:
            self._svc.store.update_session(self.id, ended_at=_now_iso(self._svc.clock))
            self._refresh()
            self._svc.save_reports(self.id)


def _counts(latest):
    c = {"PASS": 0, "FAIL": 0, "REVIEW": 0}
    for a in latest:
        c[a["result"] if a["result"] in c else "REVIEW"] += 1
    return c


class PdiService:
    variant = "akasa"

    def __init__(self, data_dir, *, load_factory, eic_factory, clock=time.time, tool_version="",
                 sleep=time.sleep, port_lister=None, station=None, reports_dir=None, work_order_recipes=None):
        self.data_dir = Path(data_dir)
        self.reports_dir = Path(reports_dir) if reports_dir else None
        self.report_error = ""
        self.load_factory, self.eic_factory = load_factory, eic_factory
        self.clock, self.sleep, self.tool_version, self.station = clock, sleep, tool_version, station
        self._port_lister = port_lister
        self.work_order_recipes = work_order_recipes or (lambda: False)  # station setting, off unless switched on
        self.store = Store(self.data_dir / "pdi.sqlite")
        self._ports = (None, None)
        self._busy = threading.Lock()
        self.store.recover_open(_now_iso(clock))

    # ---- instruments
    def find_eic_ports(self) -> list:
        return eic_mod.find_eic_ports(self._port_lister)

    def find_load_ports(self) -> list:
        """All serial ports, Maynuo adapter (1A86:55D3) first and marked `likely`."""
        ports = eic_mod.list_serial_ports(self._port_lister)
        for p in ports:
            p["likely"] = p["vid"] == 0x1A86 and p["pid"] == 0x55D3
        return sorted(ports, key=lambda p: not p["likely"])

    def set_ports(self, load_port, eic_port):
        self._ports = (load_port, eic_port)

    def instrument_ports(self):
        return self._ports

    def check_instruments(self, load_port, eic_port) -> InstrumentCheck:
        """Read-only check; the load input stays OFF and no command is written."""
        chk = InstrumentCheck(False, False, False)
        if load_port and load_port == eic_port:
            chk.messages.append("Use two different ports: one for the load and one for the analyzer.")
            return chk
        load = eic = None
        try:
            load = self.load_factory(load_port)
            chk.load_identity = load.identify()
            s = load.read()
            if s.input_on:
                chk.messages.append("Load input is ON. Switch it OFF before testing.")
            elif abs(s.i) >= 0.05:
                chk.messages.append("Load shows current while input is OFF.")
            else:
                chk.load_ok = True
        except Exception as exc:
            chk.messages.append(f"Load: {exc}")
        finally:
            _close(load)
        try:
            eic = self.eic_factory(eic_port)
            a = eic.read()
            chk.eic_identity = f"EIC analyzer · {a.ac_v:.1f} V · {a.hz:.1f} Hz"
            chk.eic_ok = True
        except Exception as exc:
            chk.messages.append(f"Analyzer: {exc}")
        finally:
            _close(eic)
        chk.ok = chk.load_ok and chk.eic_ok
        if chk.ok:
            self._ports = (load_port, eic_port)
        return chk

    def close(self):
        """Release the station database after the final worker has finished."""
        self.store.close()

    # ---- recipe
    def recipe(self) -> Recipe:
        row = self.store.db.execute("SELECT value FROM meta WHERE key='recipe'").fetchone()
        if not row:
            return DEFAULTS
        try:
            return Recipe.from_dict(json.loads(row["value"]))
        except ValueError:
            return DEFAULTS

    def save_recipe(self, values: dict) -> Recipe:
        """Validate and save the station recipe (future attempts only). Raises ValueError with a clear message."""
        merged = self.recipe().to_dict()
        merged.update(values or {})
        r = Recipe.from_dict(merged)
        self.store.db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('recipe',?)", (json.dumps(r.to_dict()),))
        return r

    # ---- work-order recipe from Ops (station setting `work_order_recipes`; AKASA PDI only)
    def work_order_recipes_enabled(self) -> bool:
        return self.variant == "akasa" and bool(self.work_order_recipes())

    def resolve_work_order_recipe(self, work_order, fetch):
        """Blocking (run it on a worker). The Ops recipe of `work_order`, or the saved copy when Ops cannot be reached.
        Raises wo_recipe.RecipeUnavailable with a plain message."""
        return wo_recipe.resolve(self.store, work_order, fetch, _now_iso(self.clock))

    def session_wo_recipe(self, session_id):
        text = self.store.get_meta(wo_recipe.SESSION_PREFIX + session_id)
        return wo_recipe.WorkOrderRecipe.from_meta(text) if text else None

    def set_session_wo_recipe(self, session_id, found):
        if found is not None and not hasattr(found, "recipe"):
            raise ValueError("Not a work-order recipe.")
        if self.store.session(session_id) is None:
            raise ValueError("Session not found.")
        self.store.set_meta(wo_recipe.SESSION_PREFIX + session_id, found.to_meta() if found is not None else "")

    # ---- sessions
    def list_sessions(self) -> list:
        out = []
        for s in self.store.sessions():
            atts = self.store.attempts(s["id"])
            latest = exports.latest_per_serial(atts)
            out.append({"id": s["id"], "mode": s["mode"], "work_order": s["work_order"], "stage": s["stage"],
                        "operator": s["operator"], "range": None if s["range_first"] is None else (s["range_first"], s["range_last"]),
                        "created_at": s["created_at"], "ended": bool(s["ended_at"]), "attempts": len(atts),
                        "tested": len(latest), "simulation": s["simulation"]})
        return out

    def open_session(self, *, mode, work_order=None, first=None, last=None, stage=DEFAULT_STAGE, operator: Operator, worklist=None,
                     wo_recipe=None) -> PdiSession:
        if mode not in ("wo", "individual"):
            raise ValueError("Choose Work order or Individual test.")
        if stage not in STAGES:
            raise ValueError("Unknown PDI stage.")
        if not operator or not operator.name:
            raise ValueError("Sign in an operator first.")
        rf = rl = None
        wo = None
        if mode == "wo":
            wo = (work_order or "").strip()
            if not wo:
                raise ValueError("Enter the work order.")
            rf, rl = sr.validate_range(first, last)
            existing = self.store.open_wo_session(wo)
            if existing:
                raise ValueError(f"A session for {wo} is already open. Resume it.")
            if self.work_order_recipes_enabled() and wo_recipe is None:
                raise ValueError("Load this work order's recipe from Ops first.")
        sid = self._unique_id()
        if hasattr(worklist, "to_dict"):
            worklist = worklist.to_dict()
        self.store.insert_session({"id": sid, "mode": mode, "work_order": wo, "stage": stage, "operator": operator.to_dict(),
                                   "range_first": rf, "range_last": rl, "initial_first": rf, "initial_last": rl,
                                   "changes": [], "worklist": worklist, "created_at": sid})
        if mode == "wo" and wo_recipe is not None and self.work_order_recipes_enabled():
            self.set_session_wo_recipe(sid, wo_recipe)
        return PdiSession(self, self.store.session(sid))

    def _unique_id(self) -> str:
        t = self.clock()
        while True:
            sid = iso(t)
            if not self.store.session(sid) and not self.store.attempt(sid):
                return sid
            t += 0.001

    def resume_session(self, session_id) -> PdiSession:
        row = self.store.session(session_id)
        if not row:
            raise ValueError("Session not found.")
        if row["ended_at"]:
            raise ValueError("That session is closed.")
        return PdiSession(self, row)

    def serial_history(self, session_id, serial) -> dict:
        """Read-only data for the per-serial detail window: attempts, readings, log and hints of one serial."""
        from ..serial_detail import build_serial_detail
        return build_serial_detail(self.store.session(session_id), self.store.attempts(session_id), self.store.readings, serial)

    def has_attempt(self, session_id, attempt_id) -> bool:
        """Whether this bench's own records hold that attempt (the Test reports tab asks before offering its readings)."""
        attempt = self.store.attempt(attempt_id) if session_id and attempt_id else None
        return attempt is not None and attempt["session_id"] == session_id

    def session_by_id(self, session_id) -> PdiSession:
        row = self.store.session(session_id)
        if not row:
            raise ValueError("Session not found.")
        return PdiSession(self, row)

    def interrupted_attempts(self) -> list:
        return [{"id": a["id"], "session_id": a["session_id"], "serial": a.get("oem") or a["serial"], "started_at": a["started_at"],
                 "result": a["result"], "reasons": a["reasons"]} for a in self.store.interrupted()]

    # ---- backup / restore
    def export_backup(self, session_id, path):
        s = self.store.session(session_id)
        if not s:
            raise ValueError("Session not found.")
        doc = exports.backup_dict(s, self.store.attempts(session_id), self.store.readings, _now_iso(self.clock))
        doc["variant"] = getattr(self, "backup_variant", self.variant)
        text = json.dumps(doc, indent=1, allow_nan=False)
        path = Path(path)
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, prefix=".", suffix=".tmp") as handle:
            temp = Path(handle.name)
        try:
            temp.write_text(text, encoding="utf-8")
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)

    def import_backup(self, path) -> str:
        """Restore a LW-PDI-1 backup. Never overwrites: an existing session id with all its attempts is a no-op."""
        try:
            doc = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise ValueError("Choose a session JSON from this application.") from None
        sess, runs = exports.validate_backup(doc)
        if doc.get("variant", "akasa") != getattr(self, "backup_variant", self.variant):
            raise ValueError("This backup belongs to another charger. Select its variant on Home.")
        have = self.store.session(sess["id"])
        if have:
            mine = {a["id"] for a in self.store.attempts(sess["id"])}
            if {r["id"] for r in runs} <= mine:
                return sess["id"]
            raise ValueError("Session already present with different attempts. Open the existing session.")
        if sess["mode"] == "wo" and not sess.get("ended_at") and self.store.open_wo_session(sess["work_order"]):
            raise ValueError("Session already present. Open the existing session.")
        for r in runs:
            r.setdefault("status", "done")
            r["session_id"] = sess["id"]
        try:
            self.store.import_session(sess, [dict(r) for r in runs])
        except Exception:
            raise ValueError("Restore cancelled. Check for an existing session or attempt. No records replaced.") from None
        return sess["id"]

    # ---- exports
    def _logo(self) -> Optional[bytes]:
        p = self.data_dir / "akasa_logo.png"
        return p.read_bytes() if p.is_file() else None

    def _sess_atts(self, session_id):
        s = self.store.session(session_id)
        if not s:
            raise ValueError("Session not found.")
        return s, self.store.attempts(session_id)

    # One folder per work order, one per date for individual tests. Every session of that scope feeds the same files.
    @staticmethod
    def _label(session) -> str:
        return re.sub(r"[^A-Za-z0-9_-]", "_", str(session.get("work_order") or "Individual"))[:40]

    def _scope(self, session_id) -> tuple:
        """(sessions, key) for the folder `session_id` reports into: every session of the same work order (matched on the
        folder name, case-blind like Windows), or every individual session started on the same local date."""
        session = self.store.session(session_id)
        if not session:
            raise ValueError("Session not found.")
        if session["mode"] == "wo":
            key = ("wo", self._label(session).lower())
            same = lambda x: x["mode"] == "wo" and self._label(x).lower() == key[1]
        else:
            key = ("individual", exports.session_local_date(session["created_at"]))
            same = lambda x: x["mode"] != "wo" and exports.session_local_date(x["created_at"]) == key[1]
        members = [x for x in self.store.sessions() if same(x)]
        members.sort(key=lambda x: x["created_at"])
        return members, key

    def _scope_data(self, session_id) -> tuple:
        """(this session, all attempts of the scope in order, session id -> session)."""
        session = self.store.session(session_id)
        members, _ = self._scope(session_id)
        attempts = []
        for member in members:
            attempts.extend(self.store.attempts(member["id"]))
        attempts.sort(key=lambda a: a["seq"])
        return session, attempts, {m["id"]: m for m in members}

    def report_basename(self, session_id):
        """Work order (or Individual plus its date) for export file names."""
        session = self.store.session(session_id) or {}
        label = self._label(session)
        if session.get("mode") == "wo":
            return label
        return f"{label}_{exports.session_local_date(session.get('created_at'))}"

    def report_folder(self, session_id):
        """`<reports>/<work order>/` or `<reports>/Individual/<date>/`."""
        session = self.store.session(session_id)
        if not session or self.reports_dir is None:
            raise ValueError("Report folder unavailable.")
        if session["mode"] == "wo":
            return self.reports_dir / self._label(session)
        return self.reports_dir / "Individual" / exports.session_local_date(session["created_at"])

    def legacy_report_folder(self, session_id):
        """The per-session folder earlier versions wrote (`<WO>_<timestamp>_<token>`). Never written any more."""
        session = self.store.session(session_id)
        if not session or self.reports_dir is None:
            raise ValueError("Report folder unavailable.")
        stamp = re.sub(r"[^0-9]", "", session["created_at"])[:14]
        token = hashlib.sha256(session_id.encode()).hexdigest()[:12]
        return self.reports_dir / f"{self._label(session)}_{stamp}_{token}"

    def report_location(self, session_id):
        """Where to look for a session's reports: the shared folder, or the old per-session folder for a session that
        only has that one."""
        folder = self.report_folder(session_id)
        if not folder.exists():
            old = self.legacy_report_folder(session_id)
            if old.exists():
                return old
        return folder

    @staticmethod
    def _backup_name(session_id) -> str:
        return "LW-PDI-1_" + re.sub(r"[^0-9A-Za-z]", "", session_id) + ".json"

    def _publish(self, folder: Path, name: str, write) -> None:
        """Write `name` atomically: a temp file in the same folder, then replace. A failed export leaves the previous file
        untouched; a complete temp file whose replace failed (Excel holding the file) is kept in `_backup/` as
        `<name>.pending` so the data is not lost."""
        with tempfile.NamedTemporaryFile(dir=folder, delete=False, prefix=".", suffix=".tmp") as handle:
            temp = Path(handle.name)
        pending = folder / "_backup" / (name + ".pending")
        try:
            write(temp)
            try:
                with report_files.replacing():
                    temp.replace(folder / name)
            except OSError:
                pending.parent.mkdir(parents=True, exist_ok=True)
                temp.replace(pending)
                raise
            pending.unlink(missing_ok=True)
        finally:
            temp.unlink(missing_ok=True)

    def save_reports(self, session_id):
        """Rewrite the single set of files for this session's folder (all its sessions) and its rolling backups.
        Complete files only: a locked Excel file must not invalidate the test."""
        if self.reports_dir is None:
            return
        self.report_error = ""
        failures = []
        try:
            folder = self.report_folder(session_id)
            backups = folder / "_backup"
            backups.mkdir(parents=True, exist_ok=True)
            members, _ = self._scope(session_id)
            # Backups first, so session data survives whatever happens to the spreadsheets.
            for member in members:
                target = backups / self._backup_name(member["id"])
                if member["id"] == session_id or not target.exists():
                    try:
                        self._publish(backups, target.name, lambda temp, sid=member["id"]: self.export_backup(sid, temp))
                    except Exception as exc:
                        failures.append(exc)
            base = self.report_basename(session_id)
            jobs = [(f"{base}_Full.csv", self.export_full_csv)]
            if self.variant == "baxy":
                jobs.append((f"{base}_AFT.xlsx", self.export_summary))
            if self.variant == "standard":
                jobs.append((f"{base}_ATF.xlsx", self.export_summary))
            if self.store.session(session_id)["mode"] == "wo":
                jobs.append((f"{base}_Range.csv", self.export_range_csv))
            if self.variant == "akasa":
                jobs.append((f"{base}_AKASA.xlsx", lambda sid, path: self.export_akasa_xlsx(sid, path, None)))
            for name, export in jobs:
                try:
                    self._publish(folder, name, lambda temp, export=export: export(session_id, temp))
                except Exception as exc:
                    failures.append(exc)
        except Exception as exc:
            failures.append(exc)
        if failures:
            self.report_error = f"Result saved in station history. Report export failed: {failures[0]}"

    def export_akasa_xlsx(self, session_id, dest, dispatch_date):
        if self.variant != "akasa":
            raise ValueError("AKASA export is only available for AKASA sessions.")
        s, a, by_id = self._scope_data(session_id)
        Path(dest).write_bytes(exports.akasa_workbook(s, a, dispatch_date, self._logo(), by_id))

    def export_full_csv(self, session_id, dest):
        s, a, by_id = self._scope_data(session_id)
        Path(dest).write_text(exports.full_csv(s, a, by_id), encoding="utf-8", newline="")

    def export_range_csv(self, session_id, dest):
        s, a, by_id = self._scope_data(session_id)
        Path(dest).write_text(exports.range_csv(s, a, by_id), encoding="utf-8", newline="")

    # ---- the attempt runner
    def _run_attempt(self, sess: PdiSession, sc: ScanResult, cb: Callbacks, stop: threading.Event) -> AttemptResult:
        if not self._busy.acquire(blocking=False):
            raise RuntimeError("Another PDI attempt is already running.")
        try:
            return self._run_locked(sess, sc, cb, stop)
        finally:
            self._busy.release()

    def make_cycle(self, oem, load, eic, recipe, **kwargs):
        return PdiCycle(load, eic, recipe, **kwargs)

    def _run_locked(self, sess, sc, cb, stop):
        st = self.store
        recipe = self.recipe()
        ops = None
        if sess.mode == "wo" and self.work_order_recipes_enabled():
            ops = sess.wo_recipe
            if ops is None:
                raise ValueError("This work order's recipe from Ops is not loaded. Load it before testing.")
            recipe = ops.recipe  # exactly the recipe from Ops; the station recipe is not used for a work-order run
        snapshot = recipe.snapshot()
        if ops is not None:
            snapshot.update(ops.snapshot_extras())
        key = sr.identity({"oem": sc.oem_serial, "serial": sc.akasa_serial})
        same = [t for t in sess.attempts() if sr.identity(t) == key]
        prev = same[-1] if same else st.last_for_oem(sc.oem_serial)
        if sc.akasa_serial and not prev:
            prev = st.last_for_serial(sc.akasa_serial)
        aid = self._unique_id()
        started = _now_iso(self.clock)
        st.insert_attempt({"id": aid, "session_id": sess.id, "seq": st.next_seq(), "serial": sc.akasa_serial,
                           "oem": sc.oem_serial, "attempt_no": len(same) + 1, "retest": bool(prev),
                           "previous_result": prev["result"] if prev else None, "previous_attempt_id": prev["id"] if prev else None,
                           "status": "open", "recipe": snapshot, "started_at": started,
                           "operator": sess.operator.to_dict()})   # committed before any load command
        counter = [0]
        simulation = False
        load = eic = None
        outcome = None
        err = ""

        def safe(fn, *a, default=None):
            try:
                return fn(*a)
            except Exception:
                return default

        def on_reading(row):
            st.add_reading(aid, counter[0], row)
            counter[0] += 1
            safe(cb.on_reading, row)

        try:
            lp, ep = self._ports
            try:
                load = self.load_factory(lp)
                eic = self.eic_factory(ep)
            except Exception as exc:
                err = f"Instrument error: {exc}"
            if not err:
                simulation = bool(getattr(load, "simulation", False) or getattr(eic, "simulation", False))
                expected = sc.akasa_serial if getattr(recipe, "scan_mode", None) in ("both", "akasa") else sc.oem_serial
                cyc = self.make_cycle(expected, load, eic, recipe, clock=self.clock, sleep=self.sleep, stop=stop, on_reading=on_reading,
                               on_phase=lambda n, s: safe(cb.on_phase, n, s),
                               on_prompt=lambda k, t: bool(safe(cb.on_prompt, k, t, default=False)),
                               on_log=lambda t: safe(cb.on_log, t))
                try:
                    cyc.on_final = lambda k, v: safe(cb.on_final, k, v)
                    if self.variant == "baxy":
                        cyc.on_dc = lambda v, a: safe(cb.on_dc, v, a)
                        cyc.on_aft = lambda k, state, value: safe(cb.on_aft, k, state, value)
                except Exception:
                    pass  # an engine without the hook simply shows live values
                try:
                    outcome = cyc.run()
                except Exception as exc:  # the cycle's own finally has already switched the load OFF
                    from .cycle import CycleOutcome
                    outcome = CycleOutcome(status="blocked", why=f"Unexpected error: {exc.__class__.__name__}: {exc}")
        finally:
            _close(load)
            _close(eic)
        if outcome is None:
            from .cycle import CycleOutcome
            outcome = CycleOutcome(status="blocked", why=err)
        for i, row in enumerate(outcome.rows):  # final rewrite carries the acceptance flags set after each reading
            st.add_reading(aid, i, row)
        complete = outcome.status == "complete"
        meas, det = summarise(outcome.rows, outcome, complete, point_count=getattr(recipe, "point_count", 5))
        pf = det.get("analyzer_pf55")  # retain sign warning for the raw analyzer register
        v = grade(recipe=recipe, completed=complete, shutdown_verified=outcome.off, local_verified=outcome.local,
                  ocv_v=meas["ocv_v"], cutoff_v=meas["cutoff_v"], peak_a=meas["peak_a"], last_stable_a=outcome.last_stable_a,
                  endpoint_confirmed=bool(outcome.event) and complete, simulation=simulation,
                  efficiency_pct=meas["efficiency_pct"], pf=pf, ac_consistent=det["pf_ok"] or meas["v55"] is None,
                  extra_reasons=[outcome.why] if outcome.why else [])
        if self.variant == "baxy":
            v = self.grade_can(recipe, meas, det, outcome, simulation)
        if outcome.event and not outcome.why:
            v.reasons.append(outcome.event)
        if outcome.status == "blocked":
            v.reasons.append("No load commands were sent")
        if ops is not None:
            det.update(recipe_source=ops.source, recipe_version=ops.version)
        shutdown_verified = bool(outcome.off and outcome.local)
        if self.variant == "baxy":
            shutdown_verified = shutdown_verified and bool(det["can"].get("stopped") and det["can"].get("output_low"))
        finished = _now_iso(self.clock)
        st.finish_attempt(aid, status="done", result=v.result, reasons=v.reasons, warnings=v.warnings, measurements=meas,
                          details=det, simulation=simulation, shutdown_verified=shutdown_verified, finished_at=finished)
        if simulation and not sess._row["simulation"]:
            st.update_session(sess.id, simulation=1)
            sess._refresh()
        self.save_reports(sess.id)
        payload = None
        if self.variant == "akasa" and not simulation and sess.mode == "wo" and v.result in RESULT_TO_DASH:
            payload = self._payload(sess, aid, sc, v, meas, det, recipe, started, finished, outcome, len(same) + 1, prev)
        return AttemptResult(v.result, v.reasons, v.warnings, meas, simulation, shutdown_verified, len(same) + 1, aid,
                             sc.akasa_serial, sc.oem_serial, det, payload)

    def _payload(self, sess, aid, sc, v, meas, det, recipe, started, finished, outcome, attempt_no, prev) -> dict:
        op = sess.operator
        return {"client_result_id": aid, "work_order": sess.work_order, "serial": sc.oem_serial, "akasa_serial": sc.akasa_serial,
                "stage": sess.stage, "attempt": attempt_no, "result": RESULT_TO_DASH[v.result], "operator": op.to_dict(),
                "station": self.station, "tool_version": self.tool_version, "recorded_at": finished,
                "measurements": {k: meas[k] for k in ("ocv_v", "v53", "v55", "cutoff_v", "peak_a", "max_power_w",
                                                      "efficiency_pct")} | {"efficiency_validated": False},
                "warnings": list(v.warnings), "reasons": list(v.reasons), "recipe": recipe.snapshot(),
                "report": {"attempt_id": aid, "session_id": sess.id, "mode": sess.mode, "stage": sess.stage,
                           "started_at": started, "finished_at": finished, "retest": bool(prev),
                           "previous_result": prev["result"] if prev else None, "details": det,
                           "shutdown_verified": bool(outcome.off and outcome.local), "event": outcome.event,
                           "efficiency_note": "Calculated PF from measured AC watts and RMS volts and amps"}}


def _close(obj):
    try:
        if obj is not None:
            obj.close()
    except Exception:
        pass
