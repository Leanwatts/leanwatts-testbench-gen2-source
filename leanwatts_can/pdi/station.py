"""Local, pinned, data-only station profile. No dynamic imports or serial programming."""
import hashlib
import os
from pathlib import Path
import tempfile
from threading import Thread, Event
from time import monotonic

from .cycle import PdiCycle, CycleAbort

# No production profile is enabled in this generic engine.
PIN = None


class Profile:
    def __init__(self, code):
        self.code = code.strip()
        if not PIN or hashlib.sha256(self.code.encode()).hexdigest() != PIN:
            raise ValueError("Incorrect station profile. Import the approved profile in Recipes.")
        fields = self.code.split("-")
        self.ids = tuple(int(x, 16) for x in fields[1:5])
        (self.rate, ms, _, _, _, _, _, self.volt, self.amp, self.flags, self.fault, self.off,
         self.fw, self.temp, self.bias, self.count, self.seq, self.start, self.scale) = map(int, fields[5:])
        self.period = ms / 1000

    @staticmethod
    def path():
        if not PIN:
            raise ValueError("No station profile provisioned.")
        return Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "Leanwatts" / "Protocols" / (PIN[:16] + ".lwp")

    @classmethod
    def read(cls):
        try:
            with cls.path().open(encoding="utf-8") as f:
                return cls(f.read(513))
        except OSError:
            raise ValueError("Install the local CAN profile under Recipes → CAN.") from None

    def install(self):
        dest = self.path()
        dest.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False) as f:
            tmp = Path(f.name)
            f.write(self.code.encode())
        try:
            os.replace(tmp, dest)
        finally:
            tmp.unlink(missing_ok=True)


class Receiver:
    def __init__(self, profile, recipe, serial):
        self.p, self.r, self.serial = profile, recipe, serial
        self.info = dict(verified=False, stopped=False)
        self.seen = {}
        self.parts = []
        self.was_running = False
        self.matches = 0
        self.idle = False
        self.status_time = -1
        self.last_part = -1

    def feed(self, batch, now):
        p = self.p
        if batch["dropped_malformed"] or len(batch["frames"]) >= 256:
            raise CycleAbort("CAN receive data lost or backlogged")
        for f in batch["frames"]:
            ident = f["id"]
            if f["error"]:
                raise CycleAbort("CAN bus error")
            if ident not in p.ids:
                continue
            kind = p.ids.index(ident)
            if not kind or f["remote"] or not f["extended"] or f["dlc"] != 8:
                raise CycleAbort("Conflicting controller or invalid charger frame")
            d = bytes(f["data"])
            if kind == 1:
                flags = d[p.flags]
                v, a = [int.from_bytes(d[i:i+2], "big") / p.scale for i in (p.volt, p.amp)]
                self.idle = bool(flags & p.off) and a == 0
                self.was_running |= self.info["verified"] and not bool(flags & p.off)
                self.status_time = now
                if flags & p.fault or v > self.r.request_v or a > self.r.maximum or v*a > 3100:
                    raise CycleAbort("CAN fault or charger outside approved limits")
            elif kind == 2:
                self.info.update(firmware=d[p.fw], temperature_c=d[p.temp]-p.bias)
                if d[p.fw] != self.r.firmware:
                    raise CycleAbort("Firmware mismatch")
            else:
                number = d[p.seq]
                if number == 1:
                    self.parts.clear()
                if number != len(self.parts)+1 or (self.parts and now-self.last_part > .4):
                    self.parts.clear()
                    self.matches = 0
                    if self.info["verified"]:
                        raise CycleAbort("Incomplete serial sequence")
                    continue
                self.parts.append(d[p.start:])
                self.last_part = now
                if number != p.count:
                    continue
                raw = b"".join(self.parts).rstrip(b"\0\xff ")
                self.parts.clear()
                if not raw or not raw.isascii() or not raw.decode().isprintable():
                    raise CycleAbort("Serial blank or invalid. Programming disabled.")
                self.info["serial"] = raw.decode()
                if self.info["serial"] != self.serial:
                    raise CycleAbort("OEM serial mismatch")
                self.matches += 1
            self.seen[kind] = now
        fresh = all(now-self.seen.get(k, -100) <= timeout for k, timeout in ((1,.9),(2,.9),(3,1.4)))
        if self.info["verified"] and not fresh:
            raise CycleAbort("Charger CAN messages expired")
        if fresh and self.matches >= 2 and self.idle:
            self.info.update(verified=True, ids=" ".join(f"{i:08X}" for i in p.ids[1:]))


class Session(Thread):
    def __init__(self, rx, factory, cancel):
        super().__init__(daemon=True)
        self.rx, self.factory, self.cancel = rx, factory, cancel
        self.done, self.ready = Event(), Event()
        self.error = ""
        self.beat = monotonic()

    def run(self):
        rx = self.rx
        p, r = rx.p, rx.r
        bus = None
        active = False
        try:
            bus = self.factory()
            bus.open(index=r.index, channel=0)
            bus.start(bitrate=p.rate, listen_only=False)
            active = True
            begin = monotonic()
            due = begin
            while not self.done.is_set() and not self.cancel.is_set():
                batch = bus.receive()
                now = monotonic()
                rx.feed(batch, now)
                if now - self.beat > 4 or now - due > .5:
                    raise CycleAbort("Station watchdog timeout")
                if not rx.info["verified"] and now-begin > 12:
                    raise CycleAbort("Waiting for IDs, stopped status, firmware and OEM serial timed out")
                if now >= due:
                    if self.done.is_set() or self.cancel.is_set():
                        break
                    hold = not rx.info["verified"]
                    bus.station_request(p.code, r.request_v, r.current, hold)
                    if not hold:
                        self.ready.set()
                    due = now + p.period
                self.done.wait(max(0, min(.025, due-monotonic())))
        except Exception as exc:
            self.error = str(exc) or "CAN communication lost"
        finally:
            try:
                if active:
                    confirmations = 0
                    for _ in range(8):
                        bus.station_request(p.code, r.request_v, r.current, True)
                        sent = monotonic()
                        Event().wait(p.period)
                        rx.feed(bus.receive(), monotonic())
                        confirmations = confirmations + 1 if rx.idle and rx.status_time > sent else 0
                        if confirmations >= 2:
                            rx.info["stopped"] = True
                            break
            except Exception:
                self.error = self.error or "CAN stop unverified"
            finally:
                if bus:
                    try:
                        bus.close()
                    except Exception:
                        self.error = self.error or "CAN disconnect failed"


class StationCycle(PdiCycle):
    def __init__(self, *args, profile, factory, serial, **kwargs):
        super().__init__(*args, **kwargs)
        self.first_v, self.second_v, self.max_a = self.r.cv1, self.r.cv2, self.r.maximum
        self.worker = Session(Receiver(profile, self.r, serial), factory, self.stop)
        self.out.station = self.worker.rx.info

    def guard(self):
        super().guard()
        w = self.worker
        w.beat = monotonic()
        if w.error or (w.ident is not None and not w.is_alive()):
            raise CycleAbort(w.error or "CAN controller stopped")

    def _read(self):
        self.guard()
        sample = super()._read()
        self.check(0 <= sample.v <= self.r.request_v and -.05 <= sample.i <= self.max_a
                   and sample.v * sample.i <= 3100, "Load outside station limits")
        return sample

    def collect_ocv(self):
        self.log("Checking charger identity, firmware and serial")
        self.worker.start()
        while not self.worker.ready.wait(.05):
            self.guard()
        deadline = monotonic() + 8
        while not self.worker.rx.was_running:
            self.guard()
            self.check(monotonic() < deadline, "Charger did not acknowledge charge")
            self.stop.wait(.04)
        super().collect_ocv()

    def _sequence(self):
        try:
            super()._sequence()
        finally:
            w = self.worker
            if w.ident is not None:
                w.done.set()
                w.join(4)
                if w.is_alive() or not w.rx.info["stopped"]:
                    raise CycleAbort((w.error + " · " if w.error else "") + "CAN stop unverified")
                if w.error or self.stop.is_set():
                    raise CycleAbort(w.error or "Cancelled")
                self.on_phase("cutoff", "done")

    def finish_points(self):
        self.guard()
        self.check(self.worker.rx.was_running, "No active charger status received")
        self.on_phase("cutoff", "running")
