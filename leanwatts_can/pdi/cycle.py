"""PDI measurement cycle (port of the handover reference sequence). No Qt, no I/O of its own.

All timing goes through the injected `clock` (seconds, float) and `sleep`, so tests run on virtual time.
"""
from __future__ import annotations

import math
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Optional

from .eic import EicError
from .load import LoadError, LoadSample

PERIOD = 1.01  # seconds between paired samples, as in the reference
SKEW_LIMIT = 1.1
UNREG_PATIENCE_S = 100  # CV steps: how long a load UNREG flag may last (charger ramping) before the cycle gives up


class CycleAbort(Exception):
    """The cycle stopped for a reason that is shown to the operator (result REVIEW)."""


def iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def flagcode(s: LoadSample) -> int:
    """0 clean, 32 UNREG only, 1 any protection fault (as the reference flag byte)."""
    if s.faults:
        return 1
    return 32 if s.unreg else 0


@dataclass
class CycleOutcome:
    status: str = "blocked"        # complete | blocked | stopped | off_unverified
    why: str = ""
    touched: bool = False
    rows: list = field(default_factory=list)
    ocv: Optional[float] = None
    last_v: Optional[float] = None
    last_stable_a: Optional[float] = None
    last_set_a: Optional[float] = None
    cutoff_set_a: Optional[float] = None
    peak_v: Optional[float] = None
    zero_v: Optional[float] = None
    event: str = ""
    off: bool = False
    local: bool = False
    trace: list = field(default_factory=list)


class PdiCycle:
    first_v, second_v, max_a = 53, 55, 25.5
    ceiling, max_taper, endpoint_min = 59, 1.8, 55
    cv_floor, cc_floor = 45, 50
    ocv_floor = None

    def __init__(self, load, eic, recipe, *, clock: Callable[[], float], sleep: Callable[[float], None],
                 stop: Optional[threading.Event] = None, on_reading=None, on_phase=None, on_prompt=None,
                 on_log=None):
        self.load, self.eic, self.r = load, eic, recipe
        self.clock, self._sleep = clock, sleep
        self.stop = stop or threading.Event()
        self.on_reading = on_reading or (lambda row: None)
        self.on_phase = on_phase or (lambda n, s: None)
        self.on_prompt = on_prompt or (lambda k, t: True)
        self.on_log = on_log or (lambda t: None)
        self.out = CycleOutcome()
        self.until = 0.0
        self.taper = recipe.taper_steps()
        self._rechecked_cv = None
        self._unreg_since = None

    # ------------------------------------------------------------ helpers
    def log(self, text):
        self.on_log(text)

    def sleep(self, s):
        self._sleep(s)

    def guard(self):
        if self.stop.is_set():
            raise CycleAbort("Stopped by the operator")
        if self.clock() > self.until:
            raise CycleAbort("Time limit reached")

    @staticmethod
    def check(ok, why):
        if not ok:
            raise CycleAbort(why)

    def _read(self) -> LoadSample:
        try:
            return self.load.read()
        except LoadError as exc:
            raise CycleAbort(f"Load communication: {exc}") from exc

    def measure(self, step, emit: bool = True) -> dict:
        s = self._read()
        t = self.clock()
        row = {"step": step, "at": iso(t), "t": t, "v": s.v, "i": s.i, "on": 1 if s.input_on else 0,
               "mode": s.mode, "cc": s.cc_set, "cv": s.cv_set, "flags": flagcode(s), "remote": s.remote,
               "faults": list(s.faults), "power": s.v * s.i if math.isfinite(s.v * s.i) else None}
        self.out.rows.append(row)
        if emit:
            self.on_reading(row)
        return row

    def eic_read(self):
        try:
            return self.eic.read()
        except EicError as exc:
            raise CycleAbort(f"Analyzer communication: {exc}") from exc

    # ---------------------------------------------------------------- OCV
    on_final = None  # optional hook set by the caller: on_final(stage, accepted value)

    def _announce(self, stage, value):
        hook = self.on_final
        if hook is not None:
            try:
                hook(stage, value)
            except Exception:
                pass  # a display hook must never stop a test

    def _ocv_sample(self, w, t) -> Optional[float]:
        r = self.r
        self.check(t["on"] == 0 and abs(t["i"]) < 0.05, "OCV requires input OFF and less than 0.05 A")
        self.check(t["flags"] in (0, 32), "OCV: protection fault on the load")
        self.check(0 <= t["v"] <= self.ceiling, "OCV outside test window")
        prev = w[-1]["t"] if w else None
        minimum = self.ocv_floor if self.ocv_floor is not None else self.first_v
        if t["v"] < minimum or (prev is not None and (t["t"] <= prev or t["t"] - prev > 2.5)):
            w.clear()
        if t["v"] < minimum:
            return None
        w.append(t)
        if len(w) > r.count:
            w.pop(0)
        volts = [q["v"] for q in w]
        span = t["t"] - w[0]["t"]
        t["ocv_spread"] = max(volts) - min(volts)
        if len(w) != r.count or span < (r.count - 1) - 1e-9 or t["ocv_spread"] > r.band + 1e-9:
            return None
        return sum(volts) / len(volts)

    def collect_ocv(self):
        r = self.r
        end = self.clock() + r.timeout
        self.until = end + 10
        w = []
        self.on_phase("ocv", "running")
        while self.clock() < end:
            self.guard()
            t = self.measure("OCV (load OFF)")
            self.guard()
            self.check(t["remote"] and t["mode"] == "CV" and abs(t["cv"] - self.first_v) < 0.005, "OCV mode or setpoint changed")
            mean = self._ocv_sample(w, t)
            if mean is not None and self.clock() <= end:
                self.out.ocv = round(mean, 3)
                for q in w:
                    q["ocv_accepted"] = True
                self._announce("ocv", self.out.ocv)  # the accepted average, so the screen shows it and not the last sample
                self.on_phase("ocv", "done")
                return
            self.sleep(PERIOD)
        raise CycleAbort(f"OCV did not stabilize in {r.timeout:g} s; no load applied")

    # ------------------------------------------------------------ enabling
    def _enable(self, cv: bool):
        r = self.r
        p = self.measure("Before ON")
        idle_unreg = p["flags"] == 32 and p["on"] == 0 and abs(p["i"]) < 0.05
        self.check(p["flags"] == 0 or idle_unreg, "Before ON: protection fault on the load")
        want_mode = "CV" if cv else "CC"
        self.check(p["on"] == 0 and abs(p["i"]) < 0.05 and (self.first_v if cv else self.cc_floor) <= p["v"] <= self.ceiling and p["mode"] == want_mode
                   and abs((p["cv"] - self.first_v) if cv else (p["cc"] - self.taper[0])) < 0.005 and p["remote"],
                   "Check voltage, mode and remote state")
        if cv:
            self.check(abs(p["v"] - self.out.ocv) <= r.band + 0.001, "OCV changed before input ON; retest")
        self.load.set_input(True)
        self.sleep(0.35)
        live = self.measure(f"{self.first_v:g} V start" if cv else f"{self.taper[0]:.1f} A start")
        self.check(live["on"] == 1, "Load did not turn ON")
        if not cv and live["flags"] == 32:
            self._cc_regulation(live, self.taper[0])
        else:
            self.check(live["flags"] == 0, "Input ON: protection or regulation fault")
        self.check(live["mode"] == want_mode and abs((live["cv"] - self.first_v) if cv else (live["cc"] - self.taper[0])) < 0.005,
                   "Mode or target changed")
        self.check((self.cv_floor if cv else self.cc_floor) <= live["v"] <= self.ceiling and -0.05 <= live["i"] <= (self.max_a if cv else self.max_taper),
                   f"Startup outside test window: {live['v']:.2f} V / {live['i']:.2f} A")

    # ------------------------------------------------------- paired reading
    def _pair_eic(self, m):
        a = self.eic.read() if getattr(self, "log_eic_quality", False) else self.eic_read()
        skew = abs(a.t - m["t"])
        from .summary import power_factor
        pf = power_factor(a.ac_v, a.ac_a, a.ac_w)
        m.update({"ac": a.ac_v, "amps": a.ac_a, "input": a.ac_w, "pf": a.pf, "hz": a.hz, "di": a.dc_a,
                  "dv": a.dc_v, "eat": iso(a.t)})
        valid = (pf is not None and pf > 0 and m["power"] is not None and 0 <= m["power"] <= abs(a.ac_w)
                 and skew < SKEW_LIMIT)
        m["eff"] = 100 * m["power"] / abs(a.ac_w) if valid else None
        m["note"] = "" if valid else "AC power data not consistent"
        self.check((getattr(self, "log_eic_quality", False) or skew < SKEW_LIMIT) and 180 <= a.ac_v <= 265 and 45 <= a.hz <= 55,
                   "Check AC voltage, frequency or sample timing")

    def take(self, cv: bool, v: float) -> dict:
        step = f"CV {v:g} V" if cv else f"CC {v:g} A"
        self.guard()
        m = self.measure(step, emit=False)  # emitted (and stored) only after the analyzer read, so a slow disk can't skew the pair
        try:
            self._pair_eic(m)
        finally:
            self.on_reading(dict(m))
        f = m["flags"]
        # A CV step can show UNREG for a long time while the charger ramps its current up. That is not a fault:
        # keep sampling (UNREG samples are never counted as stable) and give up only after UNREG_PATIENCE_S.
        unreg_cv = cv and f == 32
        if unreg_cv:
            if self._unreg_since is None:
                self._unreg_since = self.clock()
            waited = self.clock() - self._unreg_since
        else:
            self._unreg_since = None
            waited = 0.0
        self.check(f == 0 or (not cv and f == 32) or (unreg_cv and m["i"] >= 0 and waited <= UNREG_PATIENCE_S),
                   f"{step}: {'protection fault' if f == 1 else f'UNREG not cleared after {waited:.0f} s'} · {m['v']:.3f} V / {m['i']:.3f} A")
        self.check(m["on"] and m["mode"] == ("CV" if cv else "CC")
                   and abs((m["cv"] if cv else m["cc"]) - v) < 0.005 and m["remote"], "Mode, input or setting changed")
        self.check(m["v"] <= self.ceiling and m["v"] >= 0 and m["i"] >= -0.05 and m["i"] <= (self.max_a if cv else self.max_taper),
                   "Reading outside test window")
        if not cv and self._low_endpoint(m, v):
            m["low_endpoint"] = True
            m["note"] = "Output near zero under positive demand"
            m["eff"] = None
            return m
        if not cv and f == 32:
            self._cc_regulation(m, v)
            return m
        if not cv and v > 0 and m["v"] < 5:
            raise CycleAbort("Output lost without a valid taper baseline")
        if f == 32:
            m["stable"] = False
            m["eff"] = None
            m["note"] += " UNREG excluded (waiting for regulation)"
        return m

    def _low_endpoint(self, t, amp) -> bool:
        o = self.out
        return bool(amp > 0 and o.last_stable_a and o.last_stable_a > 0 and o.last_v is not None and o.last_v >= self.endpoint_min
                    and o.peak_v is not None and self.endpoint_min <= o.peak_v <= self.ceiling and t["flags"] in (0, 32) and t["on"] == 1
                    and t["mode"] == "CC" and abs(t["cc"] - amp) < 0.005 and 0 <= t["v"] < 5
                    and abs(t["i"]) <= self.r.zero)

    def _cc_regulation(self, m, v):
        """Isolated UNREG at a CC step: bounded three-second recheck."""
        end = self.clock() + 3.0

        def validate(q):
            self.check(q["flags"] in (0, 32), "CC: protection fault")
            self.check(q["on"] == 1 and q["mode"] == "CC" and abs(q["cc"] - v) < 0.005, "CC mode, input or target changed")
            self.check(self.cc_floor <= q["v"] <= self.ceiling and -0.03 <= q["i"] <= self.max_taper and q["i"] <= v + 0.15,
                       f"CC outside regulation window: {q['v']:.3f} V / {q['i']:.3f} A")
        validate(m)
        m["note"] = "UNREG excluded"
        m["eff"] = None
        while self.clock() < end:
            self.sleep(0.25)
            self.guard()
            q = self.measure(f"CC {v:g} A recheck")
            if self._low_endpoint(q, v):
                q["note"] = "Possible cutoff; awaiting confirmation"
                return True
            validate(q)
            q["note"] = "UNREG excluded" if q["flags"] else "Regulation restored; verification only"
            if not q["flags"] and self.clock() <= end:
                return True
        raise CycleAbort(f"CC {v:g} A persistent UNREG; cutoff unconfirmed")

    # ---------------------------------------------------------- CV windows
    @staticmethod
    def cv_window(samples, t, v, maximum=25.5, voltage_band=0.5, *, count=5, span_min=4,
                  spread_max=0.1, slope_max=0.01):
        t["stable"] = False
        prev = samples[-1]["t"] if samples else None
        if not (t["flags"] == 0 and abs(t["v"] - v) <= voltage_band and 0 < t["i"] <= maximum):
            samples.clear()
            return {"ok": False}
        if samples and (t["t"] <= prev or t["t"] - prev > 2.5):
            samples.clear()
        samples.append(t)
        if len(samples) > count:
            samples.pop(0)
        a = [p["i"] for p in samples]
        x = [p["t"] - samples[0]["t"] for p in samples]
        n = len(a)
        mean = sum(a) / n
        mid = sum(x) / n
        spread = max(a) - min(a)
        span = x[-1]
        den = sum((u - mid) ** 2 for u in x)
        slope = sum((u - mid) * (aj - mean) for u, aj in zip(x, a)) / den if n > 1 and den else None
        ok = (n == count and span >= span_min and spread <= spread_max + 1e-9
              and slope is not None and abs(slope) <= slope_max + 1e-9)
        return {"ok": ok, "mean": mean, "spread": spread, "slope": slope}

    def _transition55(self, *, voltage_band=0.5):
        # AKASA keeps its fixed band. BAXY supplies the saved transition
        # tolerance, independently of the five-sample Point 2 grade.
        self.load.live_cv(self.second_v)
        start = self.clock()
        for j in range(10):
            self.guard()
            self.check(self.clock() - start < 5, f"{self.second_v:g} V transition timed out")
            m = self.measure(f"{self.first_v:g} to {self.second_v:g} V transition")
            self.guard()
            self.check(m["flags"] in (0, 32), "Transition: protection fault")
            self.check(m["on"] == 1 and m["mode"] == "CV" and abs(m["cv"] - self.second_v) < 0.005 and m["remote"], f"{self.second_v:g} V setup changed")
            low, high = self.first_v - voltage_band, self.second_v + voltage_band
            self.check(low <= m["v"] <= high and -0.05 <= m["i"] <= self.max_a,
                       f"Transition outside range: {m['v']:.3f} V / {m['i']:.3f} A "
                       f"(ramp {low:g}–{high:g} V, current -0.05–{self.max_a:g} A)")
            self.check(self.clock() - start < 5, f"{self.second_v:g} V transition timed out")
            if m["flags"] == 0 and self.second_v - voltage_band <= m["v"] <= high:
                return
            if j == 9 or self.clock() - start >= 4.1:
                raise CycleAbort(f"{self.second_v:g} V did not settle: {m['v']:.3f} V")
            self.sleep(0.25)

    # --------------------------------------------------------------- taper
    def _settling(self, w, t, amp, start):
        r = self.r
        zero = abs(t["i"]) <= r.zero
        match = amp > 0 and abs(t["i"] - amp) <= 0.05 and t["v"] >= self.cc_floor
        if (t["flags"] and not t.get("low_endpoint")) or (not zero and not match):
            w.clear()
            return "waiting"
        if w:
            prev = w[-1]
            if (t["t"] <= prev["t"] or t["t"] - prev["t"] > 3 or bool(prev.get("low_endpoint")) != bool(t.get("low_endpoint"))
                    or zero != (abs(prev["i"]) <= r.zero)):
                w.clear()
        w.append(t)
        if len(w) > 4:
            w.pop(0)
        if len(w) < 4 or t["t"] - w[0]["t"] < 3 or t["t"] - start < r.hold:
            return "waiting"
        if zero:
            return "cutoff" if amp > 0 else "commanded"
        sp = lambda k: max(q[k] for q in w) - min(q[k] for q in w)
        return "stable" if sp("i") <= r.iband + 1e-9 and sp("v") <= r.vband + 1e-9 else "waiting"

    def _stable_point(self, w, amp):
        o, r = self.out, self.r
        self.check(len(w) == 4 and all(q["on"] == 1 and not q["flags"] and q["i"] > r.zero and self.cc_floor <= q["v"] <= self.ceiling
                                       and abs(q["i"] - amp) <= 0.050001 for q in w), "Invalid loaded taper window")
        o.last_v = sum(q["v"] for q in w) / 4
        o.last_stable_a = sum(q["i"] for q in w) / 4
        o.last_set_a = amp
        for q in w:
            q["taper_accepted"] = True

    # ----------------------------------------------------------------- run
    def run(self) -> CycleOutcome:
        o, r = self.out, self.r
        self.until = self.clock() + 600
        try:
            self._sequence()
        except CycleAbort as exc:
            o.why = str(exc)
        except (LoadError, EicError) as exc:
            o.why = f"Instrument communication: {exc}"
        finally:
            if o.touched:
                try:
                    res = self.load.shutdown()
                except Exception as exc:  # comm loss during shutdown: unverified
                    res = {"off": False, "local": False}
                    o.trace.append(f"shutdown error: {exc}")
                o.off, o.local = bool(res.get("off")), bool(res.get("local"))
                o.trace.append(f"shutdown off={o.off} local={o.local}")
            for ph in ("ocv", "cv53", "cv55", "cutoff"):
                pass
            o.status = ("blocked" if not o.touched else "off_unverified" if not o.off
                        else "stopped" if (o.why or not o.local) else "complete")
        return o

    def _sequence(self):
        o, r = self.out, self.r
        self.guard()
        self.check(self.load.identify(), "Load identity not confirmed")
        m = self.measure("Initial")
        self.check(not m["on"] and abs(m["i"]) < 0.05, "Start with load input OFF")
        self.check(m["flags"] in (0, 32), "Status: protection fault on the load")
        self.check(0 <= m["v"] < 5, "Keep the charger OFF until the voltage falls below 5 V")
        self.check(not m["remote"], "Remote control already active")
        self.check(self.load.limits_ok(), "Insufficient configured load limits")
        self.eic_read()  # analyzer must answer before any load command
        o.touched = True
        self.guard()
        self.log(f"Taking remote control of Maynuo and verifying CV {self.first_v:g} V with input OFF")
        self.load.remote_enable()
        self.guard()
        self.load.configure("CV", self.first_v)
        pre = self.measure("CV setup")
        self.check(not pre["on"] and abs(pre["i"]) < 0.05 and pre["mode"] == "CV" and abs(pre["cv"] - self.first_v) < 0.005
                   and pre["remote"], "Setup mismatch")
        self.check(pre["v"] < 5, "Charger voltage present before prompt")
        self.log("Waiting for the operator to switch the charger on")
        if not self.on_prompt("charger_on", "Switch ON the charger now. The load stays OFF while open-circuit voltage settles."):
            raise CycleAbort("Stopped by the operator at the charger prompt")
        self.collect_ocv()
        self.guard()
        self.until = self.clock() + 2 * getattr(r, "point_s", r.timeout) + 65 + len(self.taper) * (r.limit + 3)
        self._enable(True)
        for k, v in enumerate((self.first_v, self.second_v)):
            name = ("cv53", "cv55")[k]
            self.on_phase(name, "running")
            if k:
                self._transition55()
            stable, peak, result = [], 0.0, None
            timeout = getattr(r, f"point{k+1}_s", 120)
            end = self.clock() + timeout
            while self.clock() < end:
                t = self.take(True, v)
                self.check(t["v"] >= self.cv_floor, "Low voltage during CV")
                peak = max(peak, t["i"])
                result = self.cv_window(stable, t, v, self.max_a)
                if result["ok"] and self.clock() <= end and (result["mean"] > r.peak_min or end - self.clock() <= 5):
                    break
                self.sleep(self.point_delay(t, PERIOD))
            self.check(bool(result and result["ok"]) and self.clock() <= end,
                       f"No stable current at {v} V in {timeout:g} s; peak {peak:.2f} A")
            for q in stable:
                q["stable"] = True
                q["point"] = k + 1
                q["accepted_mean"] = result["mean"]
            self.on_phase(name, "done")
            self.point_accepted(k + 1, stable)
        self.finish_points()

    def point_delay(self, row, period):
        return period

    def point_accepted(self, number, stable):
        """Called after the five stable rows have been marked, before changing the load."""

    def finish_points(self):
        o, r = self.out, self.r
        self.on_phase("cutoff", "running")
        self.load.set_input(False)
        self.sleep(0.35)
        chk = self.measure("Transition OFF check")
        self.check(not chk["on"] and abs(chk["i"]) < 0.05, "Transition OFF unverified")
        self.guard()
        self.log(f"Verifying Maynuo CC {self.taper[0]:g} A with input OFF")
        self.load.configure("CC", self.taper[0])
        pre = self.measure("CC setup")
        self.check(not pre["on"] and abs(pre["i"]) < 0.05 and pre["mode"] == "CC" and abs(pre["cc"] - self.taper[0]) < 0.005,
                   "Setup mismatch")
        self._enable(False)
        limit = r.limit
        for curr in self.taper:
            self.guard()
            if curr != self.taper[0]:
                self.load.live_cc(curr)
                self.sleep(0.3)
            start = self.clock()
            w, settled = [], False
            self.log(f"CC {curr:.1f} A: holding")
            while self.clock() - start < limit:
                self.guard()
                t = self.take(False, curr)
                self.guard()
                if self.clock() - start >= limit:
                    break
                if t["flags"] and not t.get("low_endpoint"):
                    w.clear()
                    self.sleep(PERIOD)
                    continue
                state = self._settling(w, t, curr, start)
                t["taper_state"] = state
                if t["v"] >= self.cc_floor and -0.03 <= t["i"] <= curr + 0.15:
                    o.peak_v = max(o.peak_v or 0.0, t["v"])
                if state == "waiting":
                    self.sleep(PERIOD)
                    continue
                if state == "stable":
                    self._stable_point(w, curr)
                    settled = True
                    break
                o.zero_v = t["v"]
                o.cutoff_set_a = curr
                if state == "commanded":
                    o.event = "Commanded zero"
                    raise CycleAbort("No independent cutoff observed before 0 A")
                self.check(bool(o.last_stable_a and o.last_stable_a > 0) and (o.peak_v or 0) >= self.endpoint_min,
                           "Output lost before a valid taper baseline")
                o.event = ("Output collapse confirmed at " if t.get("low_endpoint") else "Zero with positive demand at ") + f"{curr:.1f} A"
                settled = True
                break
            self.check(settled, f"CC {curr:.1f} A did not settle in {limit:g} s")
            if o.event:
                break
        self.check((o.peak_v or 0) >= self.cc_floor, "Missing taper voltage")
        self.check(bool(o.event), "Zero unconfirmed")
        self.guard()
        self.on_phase("cutoff", "done")
