"""BAXY short phase with Maynuo mode readback and a PC-timed return to CV."""
from contextlib import contextmanager
from threading import Event
from time import monotonic

from .cycle import CycleAbort
from .protection import Observation, _rated


class ShortStation:
    """Use the station load directly unless a separate controller was supplied."""

    def __init__(self, cycle, controller):
        self.cycle = cycle
        self.controller = controller

    @property
    def independent_release(self):
        return getattr(self.controller, "independent_release", False) is True

    @property
    def direct_maynuo(self):
        return (self.controller is None
                and self.cycle.load._m.baxy_short_available() is True
                and self.cycle.worker.rx.p.soc_id is not None
                and self.cycle.explicit_prompt)

    def ready(self, key, recipe):
        return key == "short" and (self.direct_maynuo or (
            self.independent_release and self.controller.ready(recipe.short_s) is True))

    @contextmanager
    def phase(self, key, recipe, stop):
        if not self.ready(key, recipe):
            raise CycleAbort("Short control unavailable")
        phase = _ShortPhase(self.cycle, self.controller, recipe, stop)
        try:
            yield phase
        finally:
            self.cycle.worker.rx.short_until = 0.0
            self.cycle.worker.rx.short_check.clear()
            if phase.armed:
                phase.request_release()
                phase.restored = phase.cv_confirmed and (
                    phase.cv_sent.is_set() if self.controller is None else self.controller.released() is True)


class _ShortPhase:
    def __init__(self, cycle, controller, recipe, stop):
        self.cycle, self.controller, self.r, self.stop = cycle, controller, recipe, stop
        self.last_unreg = False
        self.armed = self.cv_confirmed = self.restored = False
        self.start_attempted = False
        self.release_requested = Event()
        self.cv_sent = Event()
        self.read_time = 0

    def release_armed(self, maximum):
        self.cycle.guard()
        if not 0 < maximum <= 3 or maximum != self.r.short_s:
            return False
        self.armed = True  # request cleanup even after an uncertain arm acknowledgement
        if self.controller is None:
            return self.cycle.load._m.baxy_short_available()
        return self.controller.arm(maximum) is True and self.controller.armed(maximum) is True

    def release_delay(self, maximum):
        if self.controller is not None:
            return maximum
        # Budget one observed Modbus read plus scheduling margin for CV return.
        # Never extend the configured maximum to accommodate communication.
        delay = maximum - self.read_time - .05
        if delay <= self.read_time + .05:
            raise CycleAbort("Short duration too brief for measured Maynuo read and release")
        return delay

    def start_short(self, deadline):
        self.cycle.guard()
        if not self.armed or self.stop.is_set() or monotonic() >= deadline:
            return False
        if self.controller is not None:
            self.cycle.worker.rx.short_check.set()
            self.cycle.worker.rx.short_until = deadline
            return self.controller.start_short(deadline) is True
        m = self.cycle.load._m
        with m._lock:
            self.cycle.guard()
            if self.release_requested.is_set() or self.start_attempted or monotonic() >= deadline:
                return False
            self.deadline = deadline
            self.start_attempted = True  # a lost acknowledgement still requires CV
            self.cycle.worker.rx.short_check.set()
            self.cycle.worker.rx.short_until = deadline
            m._command(26)
            return True

    def request_release(self):
        if self.controller is not None:
            self.cycle.worker.rx.short_until = 0.0
            self.controller.request_release()
            return
        # Serialize with the Modbus reader. Never toggle Short, cycle input, or retry a write.
        m = self.cycle.load._m
        if not m._lock.acquire(blocking=False):
            # A stalled serial transaction must not keep the CAN demand alive.
            self.cycle.worker.done.set()
            m._lock.acquire()
        try:
            self.cycle.worker.rx.short_until = 0.0
            if self.release_requested.is_set():
                return
            self.release_requested.set()
            if self.start_attempted:
                try:
                    m._command(2)
                except Exception:
                    self.cycle.worker.done.set()  # stop the charger even if the load link is down
                    raise
                self.cv_sent.set()
        finally:
            m._lock.release()

    def sample(self):
        c = self.cycle
        c.guard()
        started = monotonic()
        q = c.load.read()
        self.read_time = max(self.read_time, monotonic() - started)
        c.guard()
        w = c.worker
        if (not w.rx.info.get("verified") or not w.sent_target or w.sent_target[0] != self.r.current
                or w.target != self.r.current or not w.rx.was_running):
            raise CycleAbort("CAN baseline or demand changed during short check")
        if not q.input_on:
            raise CycleAbort("Load input OFF during short check")
        if q.faults or not q.remote:
            raise CycleAbort("Maynuo fault or local control during short check")
        self.last_unreg = q.unreg
        if q.mode not in ("CV", "SHORT") or (q.mode == "CV" and abs(q.cv_set-self.r.cv1) >= .005):
            raise CycleAbort("Unexpected Maynuo mode or changed CV setting")
        if q.mode == "SHORT" and not self.armed:
            raise CycleAbort("Unexpected Short before start")
        if not (0 <= q.v < self.r.trip_v and -.05 <= q.i <= self.r.maximum and q.v*q.i <= self.r.max_w):
            raise CycleAbort("Load outside station limits during short")
        if c.on_dc is not None:
            c.on_dc(q.v, q.i)
        return Observation(q.t, q.v, q.i, self.r.request_v, w.sent_target[0],
                           q.cv_set if q.mode == "CV" else self.r.cv1, short_active=q.mode == "SHORT",
                           valid=not q.unreg or self.armed)

    def __iter__(self):
        # Five full baseline readings over at least four seconds.
        for index in range(5):
            if index:
                self.stop.wait(1.01)
            yield self.sample()
        if not self.armed:
            raise CycleAbort("Release unarmed")
        first = self.sample()
        if not first.short_active:
            raise CycleAbort("Short mode not observed")
        yield first
        while True:
            self.stop.wait(.02)
            if self.controller is None:
                # A full read holds the Modbus lock across multiple transactions.
                # Leave it free for CV near the deadline and stay responsive to Stop.
                while not self.cv_sent.is_set() and self.deadline - monotonic() <= self.read_time + .05:
                    self.cycle.guard()
                    if monotonic() > self.deadline + .5:
                        self.cycle.worker.done.set()
                        raise CycleAbort("Maynuo CV command unconfirmed")
                    self.cv_sent.wait(.01)
            q = self.sample()
            if not q.short_active:
                if self.controller is None and not self.cv_sent.is_set():
                    raise CycleAbort("Unexpected CV before release")
                break
            if self.controller is None and self.cv_sent.is_set():
                self.cycle.worker.done.set()
                raise CycleAbort("Maynuo still in Short after CV command")
            yield q
        yield q
        # Keep observing through the confirmation window, even after current first rises.
        released = q.t
        until = monotonic() + self.r.recovery_s + 8
        settled = []
        while monotonic() < until:
            self.stop.wait(1.01)
            q = self.sample()
            if q.short_active:
                raise CycleAbort("Short returned during CV recovery")
            yield q
            if self.last_unreg:
                settled.clear()
            else:
                settled.append(q)
            if _rated(settled[-5:], 55):
                self.cv_confirmed = True
                return
            if q.t - released >= self.r.recovery_s + 6:
                raise CycleAbort("Rated CV recovery not confirmed")
        raise CycleAbort("Recovery sampling deadline expired")
