"""BAXY short phase. The station's timed controller owns the physical release."""
from contextlib import contextmanager
from time import monotonic

from .cycle import CycleAbort
from .protection import Observation, _rated


class ShortStation:
    """Bind a commissioned hardware timer to real Maynuo readback, never to a UI setting."""

    def __init__(self, cycle, controller):
        self.cycle = cycle
        self.controller = controller

    @property
    def independent_release(self):
        return getattr(self.controller, "independent_release", False) is True

    def ready(self, key, recipe):
        return (key == "short" and self.independent_release and
                self.controller.ready(recipe.short_s) is True)

    @contextmanager
    def phase(self, key, recipe, stop):
        if not self.ready(key, recipe):
            raise CycleAbort("Timed short controller unavailable")
        phase = _ShortPhase(self.cycle, self.controller, recipe, stop)
        try:
            yield phase
        finally:
            if phase.armed:
                phase.request_release()
                phase.restored = phase.cv_confirmed and self.controller.released() is True


class _ShortPhase:
    def __init__(self, cycle, controller, recipe, stop):
        self.cycle, self.controller, self.r, self.stop = cycle, controller, recipe, stop
        self.last_unreg = False
        self.armed = self.cv_confirmed = self.restored = False

    def release_armed(self, maximum):
        self.cycle.guard()
        if not 0 < maximum <= 3 or maximum != self.r.short_s:
            return False
        self.armed = True  # request cleanup even after an uncertain arm acknowledgement
        return self.controller.arm(maximum) is True and self.controller.armed(maximum) is True

    def start_short(self, deadline):
        self.cycle.guard()
        if not self.armed or self.stop.is_set() or monotonic() >= deadline:
            return False
        return self.controller.start_short(deadline) is True

    def request_release(self):
        # Must be idempotent, thread-safe and abort a pending start. Never cycle the load input.
        self.controller.request_release()

    def sample(self):
        c = self.cycle
        c.guard()
        q = c.load.read()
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
            raise CycleAbort("Unexpected Short before verified timer")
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
            q = self.sample()
            if not q.short_active:
                break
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
