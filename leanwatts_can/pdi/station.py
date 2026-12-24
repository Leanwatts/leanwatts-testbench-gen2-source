"""Local, pinned, data-only station profile. No dynamic imports or serial programming."""
import hashlib
import os
from pathlib import Path
import tempfile
from threading import Thread, Event
from time import monotonic

from .cycle import PdiCycle, CycleAbort
from .eic import EicError
from .summary import firmware_label, firmware_hex, unity_estimate
from .aft import TEST_NAMES, point_result, protection_step
from ..can_monitor import MonitorClient

PIN = "448f51c5e85f6543c02c03e039bf78b13a13f1679982f4ad937b1943b9c8189c"

PIN_16S = "7e27b1fc661aaf87a4e66918317042a4ec732af777afa0839d4fa44e2d444f81"


def verify_station_driver():
    dll = MonitorClient(adapter="waveshare").sdk_dir / "ControlCAN.dll"
    try:
        digest = hashlib.sha256(dll.read_bytes()).hexdigest()
    except OSError:
        raise ValueError("BAXY 16S requires the private station driver in " + str(dll.parent)) from None
    if digest != "7c267a7fe105b880a50c710af141a5fb769638aea6ac952b42e525462e1df023":
        raise ValueError("BAXY 16S driver does not match the approved station version.")


class Profile:
    def __init__(self, code):
        self.code = code.strip()
        digest = hashlib.sha256(self.code.encode()).hexdigest()
        if digest not in (PIN, PIN_16S):
            raise ValueError("Incorrect station profile. Import the approved profile in Recipes.")
        fields = self.code.split("-")
        self.ids = tuple(int(x, 16) for x in fields[1:5])
        (self.rate, ms, _, _, _, _, _, self.volt, self.amp, self.flags, self.fault, self.off,
         self.fw, self.temp, self.bias, self.count, self.seq, self.start, self.scale) = map(int, fields[5:24])
        self.soc_id = int(fields[24], 16) if digest == PIN_16S else None
        self.period = ms / 1000

    @staticmethod
    def path(pin=PIN):
        return Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "Leanwatts" / "Protocols" / (pin[:16] + ".lwp")

    @classmethod
    def read(cls):
        try:
            path = cls.path(PIN_16S)
            with (path if path.exists() else cls.path()).open(encoding="utf-8") as f:
                return cls(f.read(513))
        except OSError:
            raise ValueError("Install the local CAN profile under Recipes → CAN.") from None

    def install(self):
        dest = self.path(PIN_16S) if self.soc_id is not None else self.path()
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
        self.device_serial = None
        self.info = dict(verified=False, stopped=False)
        self.info["adapter"] = recipe.adapter
        self.limit = min(5, recipe.current)
        self.short_check = Event()
        self.short_until = 0.0
        self.reset_identity()

    def reset_identity(self):
        self.info["verified"] = False
        self.seen = {}
        self.parts = {}
        self.was_running = False
        self.matches = 0
        self.idle = False
        self.status_time = -1
        self.last_part = -1

    def feed(self, batch, now, *, stopping=False, paused=False):
        p = self.p
        if batch["dropped_malformed"] or len(batch["frames"]) >= 256:
            raise CycleAbort("CAN receive data lost or backlogged")
        for f in batch["frames"]:
            ident = f["id"]
            if f["error"]:
                raise CycleAbort("CAN bus error")
            if ident == p.soc_id:
                raise CycleAbort("Conflicting SOC controller")
            if ident not in p.ids:
                continue
            kind = p.ids.index(ident)
            if not kind or f["remote"] or not f["extended"] or f["dlc"] != 8:
                raise CycleAbort("Conflicting controller or invalid charger frame")
            d = bytes(f["data"])
            if kind == 1:
                flags = d[p.flags]
                self.info["soc_echo"] = d[5]
                v, a = [int.from_bytes(d[i:i+2], "big") / p.scale for i in (p.volt, p.amp)]
                self.idle = bool(flags & p.off) and a == 0
                self.was_running = not bool(flags & p.off)
                if not (stopping or paused) and self.info["verified"] and not self.was_running:
                    raise CycleAbort("Unexpected stopped status")
                self.status_time = now
                self.info.update(dc_v=v, dc_a=a, flags=flags)
                self.info["peak_v"] = max(v, self.info.get("peak_v", 0))
                fault_mask = p.fault & ~0x10 if paused else p.fault
                limit_a = min(self.r.maximum, self.limit)
                trips = []
                if flags & fault_mask:
                    trips.append(f"fault bits 0x{flags & fault_mask:02X}")
                if v >= self.r.trip_v:
                    trips.append(f"{v:g} V >= {self.r.trip_v:g} V")
                # Charger telemetry during the intentional short is diagnostic.
                # The independently measured load current still trips immediately.
                if (now < self.short_until and self.short_check.is_set() and self.info["verified"]
                        and not (stopping or paused)):
                    self.info["short_can_peak_a"] = max(a, self.info.get("short_can_peak_a", 0))
                elif a > limit_a:
                    trips.append(f"{a:g} A > {limit_a:g} A")
                if v*a > self.r.max_w:
                    trips.append(f"{v*a:g} W > {self.r.max_w:g} W")
                if trips:
                    # STOP frames can replace the last live readings in info.
                    raise CycleAbort(f"CAN status {ident:08X} trip · " + ", ".join(trips))
            elif kind == 2:
                self.info.update(firmware=d[p.fw], temperature_c=d[p.temp]-p.bias)
                if d[p.fw] != self.r.firmware:
                    raise CycleAbort("Firmware mismatch")
            else:
                number = d[p.seq]
                if number == 1 and self.parts:
                    self.parts.clear()
                    self.matches = 0
                    if self.info["verified"]:
                        raise CycleAbort("Interrupted serial sequence")
                # Waveshare captured complete bursts with out-of-order fragment numbers.
                # Require a fresh first frame and one of each number within a single burst.
                if (not 1 <= number <= p.count or number in self.parts
                        or (number != 1 and not self.parts)
                        or (self.parts and now-self.last_part > .4)
                        or (self.r.adapter == "zlg" and p.soc_id is None and number != len(self.parts)+1)):
                    self.parts.clear()
                    self.matches = 0
                    if self.info["verified"]:
                        raise CycleAbort("Incomplete serial sequence")
                    continue
                self.parts[number] = d[p.start:]
                self.last_part = now
                if len(self.parts) != p.count:
                    continue
                raw = b"".join(self.parts[n] for n in range(1, p.count+1)).rstrip(b"\0\xff ")
                self.parts.clear()
                if not raw or not raw.isascii() or not raw.decode().isprintable():
                    raise CycleAbort("Serial blank or invalid. Programming disabled.")
                self.info["serial"] = raw.decode()
                if getattr(self.r, "scan_mode", "shared") == "work_order":
                    self.info["serial_check"] = "SKIPPED"
                elif self.info["serial"] != self.serial:
                    self.info["serial_check"] = "MISMATCH"
                    raise CycleAbort("AKASA serial mismatch" if getattr(self.r, "scan_mode", "shared") != "shared" else "OEM serial mismatch")
                else:
                    self.info["serial_check"] = "MATCH"
                if self.device_serial is not None and self.device_serial != self.info["serial"]:
                    raise CycleAbort("Charger serial changed during test")
                self.device_serial = self.info["serial"]
                self.matches += 1
            self.seen[kind] = now
        if stopping or paused:
            return
        deadlines = ((1,.9),(2,.9),(3,1.4))
        if self.r.adapter == "waveshare" or self.p.soc_id is not None:
            gap = self.r.short_can_s if self.short_check.is_set() and self.info["verified"] else 1.5
            deadlines = ((1, gap), (2, gap), (3, gap))
        expired = []
        for (k, timeout), name in zip(deadlines, ("status", "firmware", "serial")):
            if k not in self.seen:
                if self.info["verified"]:
                    expired.append(f"{name} {p.ids[k]:08X} missing")
            elif now - self.seen[k] > timeout:
                expired.append(f"{name} {p.ids[k]:08X} age {now-self.seen[k]:.3f} s (limit {timeout:g} s)")
        if expired:
            raise CycleAbort("Charger CAN messages expired · " + ", ".join(expired))
        if len(self.seen) == 3 and self.matches >= 2 and (self.idle or self.was_running):
            self.info.update(verified=True, ids=" ".join(f"{i:08X}" for i in p.ids[1:]))


class Session(Thread):
    def __init__(self, rx, factory, cancel):
        super().__init__(daemon=True)
        self.rx, self.factory, self.cancel = rx, factory, cancel
        self.done, self.ready = Event(), Event()
        self.connected, self.identify = Event(), Event()
        self.approved, self.at_recipe = Event(), Event()
        self.check_soc, self.soc_done = Event(), Event()
        self.target = rx.r.current
        self.sent_target = None
        self.unloaded, self.paused = Event(), Event()
        self.point_stop = Event()
        self.point_stop_sent = None
        self.point_stop_count = 0
        self.restart, self.restarted = Event(), Event()
        self.last_tx = self.last_rx = 0
        self.error = ""
        self.beat = monotonic()
        self.attempted = False

    def _send_stops(self, bus, amps):
        rx = self.rx
        confirmations = 0
        # A decode error must never prevent subsequent STOP attempts.
        for _ in range(8):
            try:
                bus.station_request(rx.p.code, rx.r.request_v, amps, True)
                rx.info["stop_count"] = rx.info.get("stop_count", 0) + 1
                sent = monotonic()
                Event().wait(rx.p.period)
                rx.feed(bus.receive(), monotonic(), stopping=True)
                confirmations = confirmations + 1 if rx.idle and rx.status_time > sent else 0
                if confirmations >= 2:
                    rx.info["idle_reports"] = True
                    return
            except Exception as exc:
                self.error = self.error or str(exc) or "CAN stop unverified"
                confirmations = 0

    def run(self):
        rx = self.rx
        p, r = rx.p, rx.r
        bus = None
        amps = min(5, r.current)
        try:
            bus = self.factory() if self.factory else MonitorClient(timeout=.6, adapter=r.adapter)
            bus.open(index=r.index, channel=0)
            bus.start(bitrate=p.rate, listen_only=False)
            self.connected.set()
            while not self.identify.wait(.05):
                if self.done.is_set() or self.cancel.is_set():
                    return
            # Reject faults or another controller before sending anything.
            rx.feed(bus.receive(), monotonic())
            if rx.status_time >= 0 and not rx.idle:
                raise CycleAbort("Charger already active before START")
            rx.reset_identity()
            begin = due = monotonic()
            soc_start = soc_due = unload_start = None
            echoes = rx.info["soc_echoes"] = []
            restarting = False
            while not self.done.is_set() and not self.cancel.is_set():
                if self.attempted:
                    rx.feed(bus.receive(), monotonic(), paused=self.paused.is_set(),
                            stopping=self.point_stop_sent is not None)
                    self.last_rx = max(rx.seen.values(), default=0)
                now = monotonic()
                if now - self.beat > 4:
                    raise CycleAbort("Station watchdog timeout")
                if self.point_stop.is_set():
                    # Latched until shutdown. Keep the last current field and
                    # assert STOP. Never send another START in this attempt.
                    if now - due > .5:
                        raise CycleAbort("Point 2 STOP watchdog timeout")
                    if self.point_stop_sent is None or now >= due:
                        bus.station_request(p.code, r.request_v, amps, True)
                        self.last_tx = monotonic()
                        if self.point_stop_sent is None:
                            self.point_stop_sent = self.last_tx
                        self.point_stop_count += 1
                        due = now + p.period
                    self.done.wait(.025)
                    continue
                if self.paused.is_set():
                    if not self.restart.is_set():
                        self.done.wait(.025)
                        continue
                    if now-self.last_rx < 1.5 or now-self.last_tx < r.pause_s:
                        raise CycleAbort("Charger traffic during restart interlock")
                    rx.reset_identity()
                    self.paused.clear()
                    restarting = True
                    begin = due = now
                if now - due > .5:
                    raise CycleAbort("Station watchdog timeout")
                if not rx.info["verified"] and now-begin > r.identity_s:
                    raise CycleAbort("Waiting for CAN IDs, firmware and stable charger identity timed out")
                if now >= due:
                    if self.done.is_set() or self.cancel.is_set():
                        break
                    active = rx.info["verified"] and rx.was_running
                    unloading = self.unloaded.is_set() and not restarting
                    full = self.approved.is_set() and active and not unloading and not restarting
                    amps = self.target if full else min(5, r.current)
                    if unloading:
                        if unload_start is None:
                            unload_start = now
                        elif active and rx.status_time > unload_start and now-unload_start >= 1:
                            self.paused.set()
                            continue
                    self.attempted = True
                    rx.limit = r.maximum if full else amps
                    bus.station_request(p.code, r.request_v, amps, False)
                    self.last_tx = monotonic()
                    if active:
                        (self.restarted if restarting else self.ready).set()
                    if full:
                        if self.sent_target is None or self.sent_target[0] != amps:
                            self.sent_target = (amps, self.last_tx)
                        self.at_recipe.set()
                    if self.check_soc.is_set() and not self.soc_done.is_set():
                        value = (r.soc1, r.soc2)[len(echoes)]
                        if soc_start is not None and now-soc_start > r.soc_s:
                            raise CycleAbort(f"No matching CAN echo for {value}% SOC")
                        if (soc_start is not None and now-soc_start >= 3 and rx.status_time > soc_start
                                and rx.info.get("soc_echo") == value):
                            echoes.append(value)
                            soc_start = soc_due = None
                            if len(echoes) == 2:
                                self.soc_done.set()
                        elif soc_due is None or now >= soc_due:
                            if self.cancel.is_set() or self.done.is_set():
                                break
                            bus.station_soc(p.code, value)
                            soc_start = soc_start or now
                            soc_due = now + 1
                    due = now + p.period
                self.done.wait(max(0, min(.025, due-monotonic())))
        except Exception as exc:
            self.error = str(exc) or "CAN communication lost"
        finally:
            try:
                if self.attempted:
                    self._send_stops(bus, amps)
            finally:
                if bus:
                    try:
                        bus.close()
                    except Exception:
                        self.error = self.error or "CAN disconnect failed"


class StationCycle(PdiCycle):
    log_eic_quality = True

    def __init__(self, *args, profile, factory, serial, **kwargs):
        self.explicit_prompt = callable(kwargs.get("on_prompt"))
        super().__init__(*args, **kwargs)
        self.first_v, self.second_v, self.max_a = self.r.cv1, self.r.cv2, self.r.maximum
        if hasattr(self.load, "required") and self.r.maximum > 55:
            self.load.required = (self.r.maximum, 59, 3100)
        self.worker = Session(Receiver(profile, self.r, serial), factory, self.stop)
        self.out.station = self.worker.rx.info
        self.on_aft = None
        self.on_dc = None
        if hasattr(self.load, "short_controller") and not hasattr(self.load, "aft_driver"):
            from .short_station import ShortStation
            self.load.aft_driver = ShortStation(self, self.load.short_controller)

    def aft(self, key, state="RUNNING", value=""):
        steps = self.out.station.setdefault("aft_steps", {})
        steps[key] = {"state": state, "value": value}
        if getattr(self, "on_aft", None) is not None:
            self.on_aft(key, state, value)

    def point_accepted(self, number, stable):
        status, value = point_result(self.r, number, stable)
        self.aft(f"point{number}", status, value)
        if number == 1:
            for key in ("short", "clamp"):
                if status == "PASS":
                    protection_step(self, key)
                else:
                    self.out.station.setdefault("protection", {})[key] = {
                        "status": "BLOCKED", "reason": "Rated baseline failed"}
                    self.aft(key, "BLOCKED", "Rated baseline failed")
            self.aft("point2", value="Verifying transition")

    def run(self):
        result = super().run()
        for key, entry in list(result.station.get("aft_steps", {}).items()):
            if entry["state"] == "RUNNING":
                self.aft(key, "REVIEW", result.why or "Interrupted")
        if not self.worker.attempted:
            return result
        self.aft("off", "PASS" if result.off else "REVIEW", "Verified" if result.off else "Unverified")
        self.aft("local", "PASS" if result.local else "REVIEW", "Local" if result.local else "Unverified")
        self.aft("stop", value="Checking terminal voltage")
        # Silence after STOP never proves shutdown. Keep the CAN check and
        # independently verify the load terminals after the common OFF sequence.
        low = 0
        deadline = self.clock() + 12
        try:
            while result.off and result.local and self.clock() < deadline:
                sample = self.load.read()
                if sample.faults or sample.input_on or sample.remote or not abs(sample.i) < .05:
                    break
                result.station["final_v"] = sample.v
                low = low + 1 if abs(sample.v) <= .1 else 0
                if low == 5:
                    break
                self._sleep(.2)
        except Exception as exc:
            result.trace.append(f"Shutdown measurement failed: {exc}")
        info = result.station
        info["output_low"] = low == 5
        info["stopped"] = bool(low == 5 and not self.worker.is_alive() and
                               (info.get("idle_reports") or info.get("stop_count", 0) >= 4))
        final_v = info.get("final_v")
        self.aft("stop", "PASS" if info["stopped"] else "REVIEW",
                 f"{final_v:.3f} V" if final_v is not None else "No DC confirmation")
        if low < 5:
            result.status = "off_unverified"
            result.why = (result.why + " · " if result.why else "") + "Verify charger output independently"
        elif result.status == "complete" and self.worker.rx.p.soc_id is not None:
            if self.stop.is_set() or not info["stopped"]:
                result.status, result.why = "stopped", "Final STOP unverified or cancelled"
            elif not self.r.run_lcd or not self.r.run_soc:
                self.on_phase("cutoff", "done")
                self.aft("lcd", "SKIPPED", "Disabled in recipe")
            else:
                self.on_phase("cutoff", "done")
                self.aft("lcd", value="Operator confirmation")
                info["lcd_confirmed"] = bool(self.on_prompt(
                    "station_lcd", f"Did the charger LCD show {self.r.soc1}% followed by {self.r.soc2}%?"))
                self.aft("lcd", "PASS" if info["lcd_confirmed"] else "REVIEW",
                         f"{self.r.soc1}% → {self.r.soc2}%" if info["lcd_confirmed"] else "Unconfirmed")
                if not info["lcd_confirmed"]:
                    result.status, result.why = "stopped", "LCD display not confirmed"
        return result

    def guard(self):
        super().guard()
        w = self.worker
        w.beat = monotonic()
        if w.error or (w.ident is not None and not w.is_alive()):
            raise CycleAbort(w.error or "CAN controller stopped")

    def _read(self):
        self.guard()
        sample = super()._read()
        self.check(sample.mode != "SHORT", "Unexpected Maynuo Short outside the protection phase")
        self.out.station["load_peak_v"] = max(sample.v, self.out.station.get("load_peak_v", 0))
        self.check(0 <= sample.v < self.r.trip_v and -.05 <= sample.i <= self.max_a
                   and sample.v * sample.i <= self.r.max_w, "Load outside station limits")
        if getattr(self, "on_dc", None) is not None:
            self.on_dc(sample.v, sample.i)
        return sample

    def point_delay(self, row, period):
        # EIC and logging time are part of the sample interval. Never poll in a catch-up loop.
        return max(.05, period - max(0, self.clock() - row["t"]))

    def collect_ocv(self):
        w = self.worker
        self.guard()
        self.log("Identifying charger at up to 5 A with load OFF")
        self.on_phase("ocv", "running")
        if w.rx.p.soc_id is not None:
            sample = self._read()
            self.check(not sample.input_on and abs(sample.i) < .05 and not sample.faults and sample.remote
                       and sample.mode == "CV" and abs(sample.cv_set - self.first_v) < .005,
                       "Load changed before START")
        w.identify.set()
        while not w.ready.wait(.05):
            self.guard()
            sample = self._read()
            self.check(not sample.input_on and abs(sample.i)<.05 and not sample.faults
                       and sample.remote and sample.mode == "CV"
                       and abs(sample.cv_set - self.first_v)<.005, "Load changed during identification")
            self.stop.wait(.05)
        self.guard()
        self.log(f"CAN verified. Firmware {firmware_label(w.rx.info['firmware'])}, CAN serial {w.rx.info['serial']}")
        if self.r.scan_mode == "work_order":
            self.aft("can", "PASS", "3 IDs / AKASA match skipped")
            self.aft("serial", "SKIPPED", "AKASA comparison disabled")
        else:
            self.aft("can", "PASS", "3 IDs / serial matched")
            self.aft("serial", "PASS", "Matched CAN")
        self.aft("fw", "PASS", firmware_hex(w.rx.info["firmware"]))
        self.aft("ocv", value="Stabilizing")
        super().collect_ocv()
        self.guard()
        if w.rx.p.soc_id is not None:
            r = self.r
            ok = abs(self.out.ocv - r.request_v) <= r.voltage_tolerance
            self.aft("ocv", "PASS" if ok else "FAIL", f"{self.out.ocv:.3f} V")
            self.check(ok, "OCV outside tolerance")
        if w.rx.p.soc_id is not None and not r.run_soc:
            self.aft("soc", "SKIPPED", "Disabled in recipe")
        elif w.rx.p.soc_id is not None:
            self.aft("soc", value="Checking both echoes")
            self.until = self.clock() + 25
            self.log(f"Watch the LCD for {r.soc1}% followed by {r.soc2}%")
            w.check_soc.set()
            while not w.soc_done.wait(.05):
                self._idle_sample("SOC display", self.first_v, require_voltage=True)
                self.stop.wait(.1)
            self.log("Both SOC echoes verified")
            self.aft("soc", "PASS", f"{r.soc1}% → {r.soc2}%")
        elif self.r.current > 5:
            self.check(self.explicit_prompt and self.on_prompt(
                "station_current", f"Verified {w.rx.serial}. Apply the {self.r.current:g} A recipe?"),
                "Recipe current was not authorized")
        self.guard()
        self.aft("point1", value="Waiting for stable readings")
        w.approved.set()
        while not w.at_recipe.wait(.05):
            self.guard()

    def _sequence(self):
        w = self.worker
        try:
            self.guard()
            self.aft("can", value="Checking adapter")
            self.log("Checking CAN adapter before load setup")
            w.start()
            while not w.connected.wait(.05):
                self.guard()
            if w.rx.p.soc_id is not None:
                r = self.r
                short_notice = ""
                skipped = [name for key, name in TEST_NAMES.items() if not getattr(r, "run_" + key)]
                if r.scan_mode == "work_order":
                    skipped.append("AKASA barcode match")
                if skipped:
                    short_notice = "Skipping " + ", ".join(skipped) + ". AFT will be incomplete. "
                if r.run_lcd:
                    short_notice += f"Watch for {r.soc1}% then {r.soc2}% SOC. "
                if r.run_timeout:
                    short_notice += "The load stays OFF during the CAN timeout check. "
                if r.basic_stop:
                    short_notice += "CAN STOP at Point 2 with the load connected. No ramp or restart. "
                if r.run_short and (r.cv1, r.current, r.cv2, r.second_current, r.request_v) == (53, 55, 57, 50, 58.4):
                    short_notice += (f"Automatic Short after point 1 for up to {r.short_s:g} s. "
                                    f"Short CAN timeout {r.short_can_s:g} s, shutdown at ≤ {r.short_zero_a:g} A. "
                                    "Return to CV depends on PC communication. ")
                self.check(self.explicit_prompt and self.on_prompt(
                    "station_current", f"Confirm the independent stop and bench ratings for {r.setpoints}. "
                    f"Limits {r.trip_v:g} V, {r.maximum:g} A, {r.max_w:g} W. "
                    f"{short_notice}Load OFF and final STOP are mandatory."),
                    "Test was not authorized")
            super()._sequence()
        finally:
            if w.ident is not None:
                w.done.set()
                if w.attempted and self.out.touched:
                    try:
                        self.load.set_input(False)
                    except Exception as exc:
                        self.out.trace.append(f"Input OFF retry needed: {exc}")
                w.join(4)
                if w.is_alive() or (w.attempted and not w.rx.info.get("idle_reports")
                                    and w.rx.info.get("stop_count", 0) < 4):
                    raise CycleAbort((w.error + " · " if w.error else "") + "CAN stop unverified")
                if w.error or self.stop.is_set():
                    raise CycleAbort(w.error or "Cancelled")
                if w.attempted and w.rx.p.soc_id is None:
                    self.on_phase("cutoff", "done")

    def cv_window(self, samples, t, v, maximum):
        # Keep all instantaneous trips and five-sample stability checks independent of AC variation.
        band = self.r.voltage_tolerance
        if hasattr(self.r, "bounds"):
            vl, vh, _, _ = self.r.bounds(1 if v == self.r.cv1 else 2)
            # Stability is distinct from grading. A tighter acceptance interval must still produce a FAIL.
            band = max(band, v - vl, vh - v)
        return super().cv_window(samples, t, v, maximum, band + 1e-9)

    def _pair_eic(self, m):
        # Initial identification and AC supply interlocks remain mandatory.
        try:
            super()._pair_eic(m)
            # Preserve signed analyzer watts and PF verbatim for diagnostics.
            m["estimated_input_w"], m["eff"] = unity_estimate(m["ac"], m["amps"], m["v"], m["i"])
            m["assumed_pf"] = 1.0
            m["note"] = ""
        except (EicError, OSError) as exc:
            m.update(eff=None, note=f"EIC reading unavailable: {exc}")
        if m.get("note"):
            notes = self.out.station.setdefault("eic_notes", [])
            note = m["step"] + " / " + m["note"]
            if note not in notes:
                notes.append(note)

    def _settle_current(self, target, cv, step):
        w, r = self.worker, self.r
        self.guard()
        self.log(f"Reducing CAN to {target:g} A at CV {cv:g} V")
        started = monotonic()
        w.target = target
        deadline = started + r.down_s
        ramp_only = step == "Unload" and not r.run_unload
        if ramp_only:
            # Align the first read with transmission, for at most one polling
            # interval. A late command still requires fresh feedback below.
            while monotonic() < started + .1:
                sent = w.sent_target
                if sent and sent[0] == target:
                    break
                self.stop.wait(.01)
                self.guard()
        dip_s = r.unload_dip_s if step == "Unload" else r.transition_dip_s
        # Only small downward excursions during the initial current change.
        # Never extend the step deadline, reopen the window or widen the pass band.
        dip_floor = cv - min(2.0, r.voltage_tolerance + .5)
        dip = None
        awaiting_voltage = False
        last_confirmation = None
        label = f"{step} {target:g} A"
        good = 0
        last_unreg = None
        reason = "waiting for CAN feedback"
        while True:
            self.guard()
            self.check(monotonic() < deadline, f"{label} timed out after {r.down_s:g} s: {reason}")
            sent = w.sent_target
            read_start = monotonic()
            m = self.measure(label)
            self.guard()
            self.check(m["flags"] in (0, 32) and not m["faults"],
                       f"{label}: Maynuo protection fault {m['faults']} (flags {m['flags']})")
            self.check(m["on"] and m["remote"] and m["mode"] == "CV",
                       f"{label}: load changed (input {m['on']}, remote {m['remote']}, mode {m['mode']})")
            self.check(abs(m["cv"] - cv) < .005,
                       f"{label}: CV setting changed to {m['cv']:g} V, expected {cv:g} V")
            now = monotonic()
            outside = abs(m["v"] - cv) > r.voltage_tolerance
            if awaiting_voltage and not outside:
                self.check(now <= started + dip_s, f"{label}: CV recovery unconfirmed within {dip_s:g} s "
                           f"(minimum {dip['minimum_v']:.3f} V)")
                awaiting_voltage = False
            if outside:
                self.check(dip_s > 0 and now < started + dip_s and dip_floor <= m["v"] < cv
                           and m["i"] > 0 and now < deadline,
                           f"{label}: measured {m['v']:.3f} V outside {cv:g} V ± {r.voltage_tolerance:g} V "
                           f"at {now-started:.2f} s (dip window {dip_s:g} s)")
                if dip is None:
                    dip = dict(step=label, minimum_v=m["v"], window_s=dip_s, recovered=False)
                    self.out.station.setdefault("voltage_dips", []).append(dip)
                    self.log(f"{label}: {m['v']:.3f} V, waiting for CV recovery")
                dip["minimum_v"] = min(dip["minimum_v"], m["v"])
                awaiting_voltage = True
                m["settling_dip"] = True
                self.aft("unload" if step == "Unload" else "point2",
                         value=f"{label} · {m['v']:.3f} V · Waiting for CV recovery")
                good = 0
                last_unreg = now
                reason = f"waiting for CV recovery from {m['v']:.3f} V and fresh CAN feedback"
                self.stop.wait(.1)
                continue
            status_time = w.rx.status_time
            # UNREG alone can occur while the charger responds to a lower current request.
            # Never extend the deadline, count this sample, or reuse pre-UNREG CAN feedback.
            if m["flags"] == 32:
                if last_unreg is None:
                    self.log(f"{label}: Maynuo UNREG, waiting for regulation within the step timeout")
                self.aft("unload" if step == "Unload" else "point2",
                         value=f"{target:g} A · Waiting for regulation")
                last_unreg = monotonic()
                good = 0
                reason = f"Maynuo UNREG at {m['v']:.3f} V, {m['i']:.3f} A"
            elif (sent and sent[0] == target and status_time > sent[1]
                  and (last_unreg is None or status_time > last_unreg)):
                band = min(2, r.current_tolerance)
                can_a = w.rx.info["dc_a"]
                settled = abs(m["i"] - target) <= band and abs(can_a - target) <= band
                if not settled:
                    good = 0
                elif dip is None or last_confirmation is None or status_time > last_confirmation:
                    good += 1
                    last_confirmation = status_time
                reason = f"need two regulated readings, Maynuo {m['i']:.3f} A, CAN {can_a:g} A"
                if good >= 2 and monotonic() < deadline:
                    self.check(max(can_a, m["i"]) * self.second_v <= r.max_w,
                               "Current too high for second voltage")
                    if last_unreg is not None:
                        self.log(f"{label}: Maynuo regulation restored and current verified")
                    if dip is not None:
                        dip.update(recovered=True, verified_s=round(monotonic() - started, 3))
                    return dict(target=target, measured=round(m["i"], 3), can_a=can_a, cv=cv)
            else:
                good = 0
                reason = "waiting for fresh CAN feedback"
            # Include instrument I/O in the polling period on the direct ramp.
            # Keep both regulated confirmations and the normal fault checks.
            self.stop.wait(max(.05, .1 - (monotonic() - read_start)) if ramp_only else .1)

    def _transition55(self):
        if self.r.second_current != self.r.current:
            self.out.station["transition"] = self._settle_current(
                self.r.second_current, self.first_v, "Setpoint 2")
        self.guard()
        super()._transition55(voltage_band=self.r.voltage_tolerance)

    def _reduce_current(self):
        r = self.r
        history = self.out.station["unload"] = []
        ramp = self.out.station["unload_ramp"] = []
        previous = r.second_current
        targets = (r.down1, r.down2, r.down3, r.down4) if r.run_unload else (r.down4,)
        for target in targets:
            if target < r.second_current:
                # Avoid a single large command (e.g. 40 to 5 A). Verify each
                # intermediate reduction before requesting the next one.
                while previous - target > r.unload_step_a:
                    previous = round(previous - r.unload_step_a, 1)
                    self.aft("unload", value=f"Reducing to {previous:g} A toward {target:g} A")
                    ramp.append(self._settle_current(previous, self.second_v, "Unload"))
                self.aft("unload", value=f"Reducing to {target:g} A")
                history.append(self._settle_current(target, self.second_v, "Unload"))
                previous = target
        self.guard()

    def _basic_stop(self):
        w = self.worker
        self.guard()
        self.check(w.rx.info["verified"] and w.sent_target and w.sent_target[0] == self.r.second_current,
                   "Point 2 current request unverified")
        self.aft("point_stop", value="Sending STOP with load connected")
        self.log("Basic tests: CAN STOP at Point 2. Checking output before load OFF.")
        start = monotonic()
        w.point_stop.set()
        low = 0
        while low < 5:
            self.guard()
            self.check(monotonic() - start < 12, "Point 2 STOP: output did not switch off")
            sent = w.point_stop_sent
            m = self.measure("Point 2 STOP")
            self.guard()
            # CV regulation can be lost as the charger output decays.
            self.check(m["flags"] in (0, 32) and not m["faults"] and m["on"] and m["remote"]
                       and m["mode"] == "CV" and abs(m["cv"] - self.second_v) < .005,
                       "Load changed or faulted during Point 2 STOP")
            low = low + 1 if sent is not None and abs(m["v"]) <= .1 and abs(m["i"]) < .05 else 0
            if low >= 5 and w.point_stop_count < 4:
                low = 4
            if low < 5:
                self.stop.wait(.1)
        self.check(monotonic() - start < 12, "Point 2 STOP: late shutdown confirmation")
        w.rx.info.update(point_stop_verified=True, point_stop_v=m["v"],
                         point_stop_s=round(monotonic() - start, 3), point_stop_frames=w.point_stop_count)
        self.aft("point_stop", "PASS", f"{m['v']:.3f} V · {monotonic()-start:.1f} s")
        self.aft("unload", "SKIPPED", "Basic tests only · no ramp")
        for key in ("voltage", "cutoff"):
            protection_step(self, key)
        self.aft("off", value="Checking load input")
        self.guard()
        self.load.set_input(False)
        self.check(abs(self._idle_sample("Load OFF after STOP", self.second_v)) <= .1,
                   "Output returned after Point 2 STOP")
        self.aft("off", "PASS", "Input OFF")
        self.aft("timeout", "SKIPPED", "Basic tests only")
        self.aft("restart", "SKIPPED", "Basic tests only")

    def finish_points(self):
        self.guard()
        self.check(self.worker.rx.was_running, "No active charger status received")
        self.on_phase("cutoff", "running")
        w, r = self.worker, self.r
        if w.rx.p.soc_id is None:
            return
        if r.basic_stop:
            self._basic_stop()
            self.on_phase("cutoff", "done")
            return
        started = monotonic()
        self._reduce_current()
        elapsed = w.rx.info["unload_elapsed_s"] = round(monotonic() - started, 3)
        history = w.rx.info["unload"]
        readings = " → ".join(f"{q['measured']:g}" for q in history) + " A" if history else "No reduction needed"
        state = ("PASS" if history else "SKIP") if r.run_unload else "SKIPPED"
        note = "" if r.run_unload else "Checkpoints skipped. "
        self.aft("unload", state, f"{note}{readings} · {elapsed:.1f} s")
        self.log(f"Controlled unload complete in {elapsed:.1f} s. {note}{readings}")
        for key in ("voltage", "cutoff"):
            protection_step(self, key)
        self.aft("off", value="Checking load input")
        self.load.set_input(False)
        self.until = self.clock() + r.off_wait_s
        # Allow CV recovery after load removal, with input and limits checked throughout.
        while abs(self._idle_sample("Load OFF", self.second_v) - r.request_v) > r.voltage_tolerance:
            self.stop.wait(.1)
        self.aft("off", "PASS", "Input OFF")
        if not r.run_timeout:
            self.aft("timeout", "SKIPPED", "Disabled in recipe")
            self.aft("restart", "SKIPPED", "Disabled in recipe")
            self.log("CAN timeout and restart disabled. Sending STOP and checking output.")
            return
        self.aft("timeout", value="Preparing CAN pause")
        w.unloaded.set()
        while not w.paused.wait(.05):
            self._idle_sample("Before CAN pause", self.second_v, require_voltage=True)
            self.stop.wait(.1)
        info = w.rx.info
        self.log(f"All CAN requests paused for {r.pause_s} s. Checking Maynuo output.")
        low = 0
        self.until = self.clock() + r.pause_s + r.decay_s + 2
        while True:
            v = self._idle_sample("CAN timeout", self.second_v)
            now = monotonic()
            elapsed = now-w.last_tx
            self.aft("timeout", value=f"{elapsed:.1f} / {r.pause_s:g} s · {v:.3f} V")
            info.update(pause_elapsed_s=round(elapsed, 3), timeout_v=v,
                        last_frame_s=round(w.last_rx-w.last_tx, 3))
            low = low + 1 if abs(v) <= .1 else 0
            if elapsed >= r.pause_s:
                # Allow extra discharge time only when voltage is already below 1 V.
                self.check(v < 1 and now-w.last_rx >= 1.5, "CAN timeout not confirmed. Restart inhibited")
                self.check(elapsed <= r.pause_s+r.decay_s, "Output did not discharge. Restart inhibited")
                if low >= 5:
                    break
            self.stop.wait(.2)
        info["timeout_verified"] = True
        self.aft("timeout", "PASS", f"{elapsed:.1f} s / {v:.3f} V")
        if not r.run_restart:
            self.aft("restart", "SKIPPED", "Disabled in recipe")
            self.log("Restart disabled. Sending STOP and checking output.")
            return
        self.aft("restart", value="Checking restart")
        self.log("Timeout confirmed. Restarting once at up to 5 A with load OFF.")
        self.guard()
        self.until = self.clock() + r.restart_s
        w.restart.set()
        readings = 0
        while readings < 5:
            v = self._idle_sample("CAN restart", self.second_v)
            ok = w.restarted.is_set() and abs(v-r.request_v) <= r.voltage_tolerance
            readings = readings + 1 if ok else 0
            self.stop.wait(.2)
        self.guard()
        info.update(restart_verified=True, restart_v=v)
        self.aft("restart", "PASS", f"{v:.3f} V")
        self.log("Restart confirmed. Sending STOP and checking output.")

    def _idle_sample(self, step, cv, *, require_voltage=False):
        self.guard()
        m = self.measure(step)
        self.check(not m["on"] and abs(m["i"]) < .05 and not m["faults"] and m["remote"]
                   and m["mode"] == "CV" and abs(m["cv"]-cv) < .005, "Load changed during " + step)
        if require_voltage:
            self.check(abs(m["v"]-self.r.request_v) <= self.r.voltage_tolerance, "Output outside OCV tolerance")
        return m["v"]
