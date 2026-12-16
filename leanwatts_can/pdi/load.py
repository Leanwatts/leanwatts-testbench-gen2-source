"""Load adapter for the PDI (over leanwatts_can.maynuo) and a scriptable FakeLoad. No Qt."""
from __future__ import annotations

import math
import struct
from dataclasses import dataclass, field
from typing import Optional

from .. import maynuo


class LoadError(RuntimeError):
    pass


@dataclass(frozen=True)
class LoadSample:
    t: float
    v: float
    i: float
    input_on: bool
    mode: str          # "CC" | "CV" | "UNKNOWN"
    cc_set: float
    cv_set: float
    faults: tuple = ()  # protection flags other than UNREG
    unreg: bool = False
    remote: bool = False


class SimClock:
    """Virtual time for tests: sleep() advances now()."""

    def __init__(self, start=1_800_000_000.0):
        self._t = float(start)

    def now(self):
        return self._t

    def sleep(self, seconds):
        self._t += max(0.0, float(seconds))


# ---------------------------------------------------------------- real adapter
class MaynuoPdiLoad:
    """PDI view of maynuo.MaynuoLoad. Construction does no I/O; open happens in identify()."""
    simulation = False

    # 0x3B01 / 0x3B02 are the codes the load reports at 0x0B04 (bench-verified, same as Load Setup); 1 / 2 are only the
    # command codes, and commissioning with them makes the mode read back UNKNOWN.
    def __init__(self, load: "maynuo.MaynuoLoad", *, cc_mode_code: int = 0x3B01, cv_mode_code: int = 0x3B02):
        self._m, self._cc, self._cv = load, cc_mode_code, cv_mode_code

    @classmethod
    def for_port(cls, port: str, **kw):
        # Bench limits: 25 A, 59 V, 1475 W (handover section 4).
        return cls(maynuo.MaynuoLoad(maynuo.SerialSettings(port=port), 59.0, 25.5, 1475.0), **kw)

    def identify(self) -> str:
        try:
            self._m.open()
            ident = self._m.probe()
            if (ident.model_code, ident.firmware_code) != (140, 42):
                raise LoadError("Wrong Maynuo signature (expected 140 / 42)")
            self._m.commission(ident, self._cc, self._cv)
            return ident.label
        except maynuo.MaynuoError as exc:
            raise LoadError(str(exc)) from exc

    def _sample(self, r) -> LoadSample:
        mode = r.mode  # Use the driver's commissioned 16-bit mapping for every sample.
        return LoadSample(r.acquired_at, r.voltage, r.current, r.input_on, mode,
                          r.setpoint if mode == "CC" else 0.0, r.setpoint if mode == "CV" else 0.0,
                          tuple(r.faults), bool(r.unregulated), bool(r.remote))

    def read(self) -> LoadSample:
        try:
            return self._sample(self._m.read())
        except maynuo.MaynuoError as exc:
            raise LoadError(str(exc)) from exc

    def limits_ok(self) -> bool:
        try:
            lim = [struct.unpack(">f", self._m._registers(a, 2))[0] for a in (0x0A34, 0x0A36, 0x0A38)]
        except maynuo.MaynuoError as exc:
            raise LoadError(str(exc)) from exc
        return all(math.isfinite(x) and x >= minimum for x, minimum in zip(lim, getattr(self, "required", (25, 59, 1475))))

    def remote_enable(self):
        self._wrap(self._m.enable_remote)

    def configure(self, mode, setpoint):
        self._wrap(lambda: self._m.configure(mode, setpoint, pdi=True))

    def set_input(self, on: bool):
        self._wrap(self._m.set_input, on)

    def live_cc(self, amps):
        self._wrap(self._m.set_load_current, amps)

    def live_cv(self, volts):
        def go():
            m = self._m
            with m._lock:
                before = m.read()
                m._limits(before)
                if not before.input_on or not before.remote or before.mode != "CV":
                    raise maynuo.MaynuoError("Live CV change requires CV input ON.")
                m._write(0x0A03, struct.pack(">f", float(volts)))
                if not m._matches(struct.unpack(">f", m._registers(0x0A03, 2))[0], float(volts)):
                    raise maynuo.MaynuoError("CV setpoint readback mismatch.")
                m._command(2)
                after = m.read()
                if after.mode != "CV" or not after.input_on or not m._matches(after.setpoint, float(volts)):
                    raise maynuo.MaynuoError("Live CV change was not confirmed.")
        self._wrap(go)

    def shutdown(self) -> dict:
        """Request OFF, verify twice, one recovery attempt, then return to local control."""
        off = local = False
        for _ in range(2):
            try:
                self._m.set_input(False)
                if all((not (s := self._m.read()).input_on) and abs(s.current) <= 0.05 for _ in range(2)):
                    off = True
                    break
            except Exception:
                continue
        try:
            local = bool(self._m.disable_remote()) if off else False
        except Exception:
            local = False
        return {"off": off, "local": local}

    def close(self):
        try:
            self._m.close()
        except Exception:
            pass

    @staticmethod
    def _wrap(fn, *a):
        try:
            return fn(*a)
        except maynuo.MaynuoError as exc:
            raise LoadError(str(exc)) from exc


# ---------------------------------------------------------------------- fake
@dataclass
class Fault:
    """Inject a fault on reads taken with input ON at (mode, setpoint). skip reads first, then count reads.

    kind: "unreg" (UNREG flag), "zero" (current reads 0 A), "comm" (read raises), "overcurrent".
    """
    kind: str
    mode: str = "CV"
    setpoint: Optional[float] = None
    skip: int = 0
    count: int = 1
    _seen: int = 0


class FakeLoad:
    """Clock-driven load + charger model. Never touches a port.

    charger: off until switch_charger_on(); OCV `ocv_v`; as a CC source of `i_cv` amps while the load holds a CV
    below `cutoff_v`; as a CV source at `taper_v(I)` for CC loads; collapses (0 V / 0 A) once the CC setpoint is at
    or below `collapse_a` (None = never, i.e. only a commanded zero).
    """
    simulation = True

    def __init__(self, clock: SimClock, *, ocv_v=57.3, i_cv53=24.6, i_cv55=24.5, cutoff_v=57.1,
                 early_peak_v=None, collapse_a=0.5, faults=(), shutdown_fails=False, local_fails=False,
                 signature=(140, 42), limits_ok=True, remote_at_start=False, input_on_at_start=False,
                 charger_on=False, ocv_script=None, off_fails_in_shutdown=False):
        self.clock = clock
        self.ocv_v, self.i_cv53, self.i_cv55, self.cutoff_v = ocv_v, i_cv53, i_cv55, cutoff_v
        self.early_peak_v, self.collapse_a = early_peak_v, collapse_a
        self.faults = list(faults)
        self.shutdown_fails, self.local_fails = shutdown_fails, local_fails
        self.signature, self._limits_ok = signature, limits_ok
        self.remote, self.input_on = remote_at_start, input_on_at_start
        self.charger_on, self.mode, self.cc_set, self.cv_set = charger_on, "CV", 0.0, 0.0
        self.ocv_script = ocv_script  # callable(t) -> volts, overrides the no-load voltage
        self.off_fails_in_shutdown = off_fails_in_shutdown
        self.dead = False
        self.commands = []   # every state-changing call, for safety assertions
        self.closed = False
        self.read_count = 0
        self.comm_lost = False
        self._ocv_t0 = None

    # -- test helpers
    def switch_charger_on(self):
        self.charger_on = True
        self._ocv_t0 = self.clock.now()

    def lose_comm(self):
        self.comm_lost = True

    def _no_load_v(self):
        if not self.charger_on or self.dead:
            return 0.05
        if self.ocv_script:
            return self.ocv_script(self.clock.now() - (self._ocv_t0 or 0.0))
        return self.ocv_v

    def _physics(self):
        t = self.clock.now()
        if not self.input_on:
            return self._no_load_v(), 0.0
        if not self.charger_on or self.dead:
            return 0.05, 0.0
        if self.mode == "CV":
            if self.cv_set < self.cutoff_v:
                return self.cv_set, (self.i_cv53 if self.cv_set < 54 else self.i_cv55)
            return self.cutoff_v, 0.5
        # CC taper
        i = self.cc_set
        if self.collapse_a is not None and i <= self.collapse_a:
            self.dead = True
            return 0.05, 0.0
        v = self.cutoff_v
        if self.early_peak_v is not None and i >= 1.45:
            v = self.early_peak_v
        return v, i

    def peek(self) -> LoadSample:
        v, i = self._physics()
        return LoadSample(self.clock.now(), v, i, self.input_on, self.mode, self.cc_set, self.cv_set,
                          (), False, self.remote)

    def _match(self, f: Fault):
        return (self.input_on and self.mode == f.mode
                and (f.setpoint is None or abs((self.cv_set if f.mode == "CV" else self.cc_set) - f.setpoint) < 1e-6))

    # -- PdiLoad API
    def identify(self) -> str:
        if self.signature != (140, 42):
            raise LoadError("Wrong Maynuo signature (expected 140 / 42)")
        return "Fake Maynuo (simulation)"

    def read(self) -> LoadSample:
        self.read_count += 1
        if self.comm_lost:
            raise LoadError("Load communication lost")
        v, i = self._physics()
        faults, unreg = [], False
        for f in self.faults:
            if self._match(f):
                f._seen += 1
                if f.skip < f._seen <= f.skip + f.count:
                    if f.kind == "unreg":
                        unreg = True
                    elif f.kind == "zero":
                        i = 0.0
                    elif f.kind == "overcurrent":
                        faults.append("Over-current")
                    elif f.kind == "comm":
                        self.comm_lost = True
                        raise LoadError("Load communication lost")
        return LoadSample(self.clock.now(), v, i, self.input_on, self.mode, self.cc_set, self.cv_set,
                          tuple(faults), unreg, self.remote)

    def limits_ok(self) -> bool:
        return self._limits_ok

    def remote_enable(self):
        self.commands.append("remote")
        self.remote = True

    def configure(self, mode, setpoint):
        if self.input_on:
            raise LoadError("Load must be OFF before changing mode.")
        self.commands.append(f"configure {mode} {setpoint}")
        self.mode = mode
        if mode == "CV":
            self.cv_set = float(setpoint)
        else:
            self.cc_set = float(setpoint)

    def set_input(self, on):
        self.commands.append("on" if on else "off")
        if on:
            self.input_on = True
        elif not self.shutdown_fails:
            self.input_on = False

    def live_cc(self, amps):
        if not self.input_on or self.mode != "CC":
            raise LoadError("Continuous-current adjustment requires healthy CC input ON.")
        self.commands.append(f"cc {amps}")
        self.cc_set = float(amps)

    def live_cv(self, volts):
        if not self.input_on or self.mode != "CV":
            raise LoadError("Live CV change requires CV input ON.")
        self.commands.append(f"cv {volts}")
        self.cv_set = float(volts)

    def shutdown(self) -> dict:
        self.commands.append("shutdown")
        if not (self.shutdown_fails or self.off_fails_in_shutdown):
            self.input_on = False
        off = not self.input_on
        local = off and not self.local_fails
        if local:
            self.remote = False
        return {"off": off, "local": local}

    def close(self):
        self.closed = True
