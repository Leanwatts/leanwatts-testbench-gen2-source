"""Synthetic profile only. No vendor IDs, station files or connected instruments."""
import hashlib
import tempfile
import unittest
import zipfile
from xml.etree import ElementTree as ET
from unittest.mock import patch

from leanwatts_can.pdi import station
from leanwatts_can.pdi.variant import CanRecipe
from leanwatts_can.tests.test_pdi_support import Bench

CODE = "TEST-101-102-103-104-125000-50-1-4-0-2-3-2-4-0-1-2-3-2-20-2-0-1-1"


def report_cells(path):
    with zipfile.ZipFile(path) as archive:
        for name in archive.namelist():
            ET.fromstring(archive.read(name))
        sheet = ET.fromstring(archive.read("xl/worksheets/sheet1.xml"))
        assert not sheet.findall(".//{*}f")
        return {c.get("r"): "".join(c.itertext()) for c in sheet.findall(".//{*}c")}


class Bus:
    def __init__(self):
        self.commands = []
        self.requests = []
        self.on_stop = lambda: None
        self.closed = False

    def open(self, **kw):
        pass

    def start(self, **kw):
        pass

    def station_request(self, code, volts, amps, stop):
        assert code == CODE
        self.commands.append(stop)
        self.requests.append((amps, stop))
        if stop:
            self.on_stop()

    def receive(self):
        def frame(n, *data):
            return dict(id=0x101+n, extended=True, error=False, remote=False, dlc=8,
                        data=list(bytes(data).ljust(8, b"\0")))
        idle = not self.commands or self.commands[-1]
        return dict(dropped_malformed=0, frames=[
            frame(1, 2 if idle else 0), frame(2, 0, 0, 50, 7),
            frame(3, 1, *b"EXAMPLE"), frame(3, 2, 49)])

    def close(self):
        self.closed = True


class TestCurrentReduction(unittest.TestCase):
    """Maynuo and CAN readbacks on a virtual clock. No hardware or real waits."""

    def setUp(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from leanwatts_can.pdi.load import LoadSample, SimClock
        self.clock = SimClock(start=10)
        timer = patch.object(station, "monotonic", self.clock.now)
        timer.start()
        self.addCleanup(timer.stop)
        self.sample = LoadSample(10, 57, 40, True, "CV", 0, 57, remote=True)
        self.rx = SimpleNamespace(info={"dc_a": 40}, status_time=10)
        cycle = self.cycle = object.__new__(station.StationCycle)
        cycle.r = CanRecipe.parse(dict(current=55, current2=50, cv1=53, cv2=57, minimum=48, maximum=56, max_w=3100))
        cycle.worker = SimpleNamespace(error="", ident=None, rx=self.rx, sent_target=(40, 9))
        cycle.clock, cycle.until = self.clock.now, 100
        cycle.stop = Mock()
        cycle.stop.is_set.return_value = False
        cycle.stop.wait.side_effect = self.advance
        cycle.second_v, cycle.max_a = 57, 56
        cycle.out = SimpleNamespace(rows=[], station={})
        cycle.load, cycle.on_reading, cycle.on_log = Mock(), Mock(), Mock()

    def advance(self, duration):
        self.clock.sleep(duration)
        self.rx.status_time = self.clock.now()

    def settle(self):
        return self.cycle._settle_current(40, 57, "Unload")

    def test_ramp_only_requires_fresh_feedback_two_samples_and_trips_on_fault(self):
        from dataclasses import replace
        c = self.cycle
        c.r = replace(c.r, run_unload=False)
        c.worker.sent_target = (40, self.clock.now())
        c.load.read.return_value = self.sample
        self.settle()
        self.assertEqual(c.load.read.call_count, 3)  # stale, good, good
        c.load.read.return_value = replace(self.sample, v=54)
        with self.assertRaisesRegex(station.CycleAbort, "outside"):
            self.settle()
        c.load.read.return_value = replace(self.sample, faults=("OCP",))
        with self.assertRaisesRegex(station.CycleAbort, "fault"):
            self.settle()
        c.worker.sent_target = (43, self.clock.now())
        c.load.read.return_value = self.sample
        with self.assertRaisesRegex(station.CycleAbort, "timed out"):
            self.settle()

    def test_point2_voltage_ramp_uses_saved_band_and_still_requires_regulation(self):
        from dataclasses import replace
        from unittest.mock import Mock
        c = self.cycle
        c.first_v, c._sleep = 53, self.advance
        c._settle_current = Mock(return_value={"target": 50})
        sample = replace(self.sample, v=57.6666, i=49.495)
        c.load.read.side_effect = [replace(sample, unreg=True), sample]
        c._transition55()
        c._settle_current.assert_called_once_with(50, 53, "Setpoint 2")
        c.load.live_cv.assert_called_once_with(57)
        self.assertEqual(c.load.read.call_count, 2)
        self.assertFalse(any(q.get("stable") for q in c.out.rows))
        c.load.read.side_effect = None
        c.load.read.return_value = replace(sample, v=58)
        c._transition55()
        c.load.read.return_value = sample
        c.r = replace(c.r, voltage_tolerance=.5)
        with self.assertRaisesRegex(station.CycleAbort, "Transition outside range"):
            c._transition55()
        # The shared AKASA path still defaults to half a volt.
        with self.assertRaisesRegex(station.CycleAbort, "Transition outside range"):
            station.PdiCycle._transition55(c)

    def test_point2_ramp_rejects_bad_voltage_current_limits_faults_and_late_readback(self):
        from dataclasses import replace
        from unittest.mock import Mock
        c = self.cycle
        c.first_v, c._sleep = 53, self.advance
        c._settle_current = Mock()
        for change,reason in ((dict(v=58.001), "outside range"), (dict(v=51.999), "outside range"),
                              (dict(v=59), "station limits"), (dict(i=56.2), "station limits"),
                              (dict(i=55), "station limits"), (dict(faults=("OCP",)), "protection fault"),
                              (dict(remote=False), "setup changed"), (dict(cv_set=53), "setup changed")):
            with self.subTest(change=change):
                c.load.read.return_value = replace(self.sample, **change)
                with self.assertRaisesRegex(station.CycleAbort, reason):
                    c._transition55()
        def late():
            self.advance(5)
            return self.sample
        c.load.read.side_effect = late
        with self.assertRaisesRegex(station.CycleAbort, "transition timed out"):
            c._transition55()

    def test_production_dip_then_simulated_recovery_needs_two_new_confirmations(self):
        from dataclasses import replace
        # Only the dip voltage and target were observed on the station.
        dip = replace(self.sample, v=55.665)
        self.cycle.load.read.side_effect = [self.sample, dip] + [self.sample] * 4
        def lag(duration):
            self.clock.sleep(duration)
            if self.cycle.load.read.call_count in (1, 3, 5):
                self.rx.status_time = self.clock.now()
        self.cycle.stop.wait.side_effect = lag
        self.assertEqual(self.settle()["measured"], 40)
        self.assertEqual(self.cycle.load.read.call_count, 6)
        self.assertTrue(self.cycle.out.rows[1]["settling_dip"])
        event, = self.cycle.out.station["voltage_dips"]
        self.assertEqual(event["minimum_v"], 55.665)
        self.assertTrue(event["recovered"])

    def test_dip_window_is_fixed_and_sustained_dip_stops(self):
        from dataclasses import replace
        self.cycle.load.read.return_value = replace(self.sample, v=55.665, unreg=True)
        with self.assertRaisesRegex(station.CycleAbort, "55.665 V outside"):
            self.settle()
        self.assertAlmostEqual(self.clock.now(), 11.5, delta=.101)
        self.assertFalse(self.cycle.out.station["voltage_dips"][0]["recovered"])

    def test_dip_recovery_read_after_window_is_too_late(self):
        from dataclasses import replace
        self.cycle.load.read.side_effect = [replace(self.sample, v=55.665), self.sample]
        self.cycle.stop.wait.side_effect = lambda _: self.advance(1.6)
        with self.assertRaisesRegex(station.CycleAbort, "recovery unconfirmed"):
            self.settle()

    def test_no_window_for_overshoot_deep_dip_zero_current_or_fault(self):
        from dataclasses import replace
        for change in (dict(v=58.001), dict(v=55.499), dict(v=55.665, i=0),
                       dict(v=55.665, faults=("OCP",)), dict(v=55.665, remote=False),
                       dict(v=55.665, i=56.2), dict(v=55.665, i=56)):
            with self.subTest(change=change):
                self.cycle.load.read.return_value = replace(self.sample, **change)
                with self.assertRaises(station.CycleAbort):
                    self.settle()
                self.cycle.stop.wait.assert_not_called()

    def test_stop_during_dip(self):
        from dataclasses import replace
        self.cycle.load.read.return_value = replace(self.sample, v=55.665)
        self.cycle.stop.wait.side_effect = lambda _: setattr(self.cycle.stop.is_set, "return_value", True)
        with self.assertRaisesRegex(station.CycleAbort, "Stopped by the operator"):
            self.settle()
        self.assertEqual(self.cycle.load.read.call_count, 1)

    def test_independent_dip_windows_and_legacy_defaults(self):
        from dataclasses import replace
        r = self.cycle.r
        self.assertEqual((r.transition_dip_s, r.unload_dip_s), (1.5, 1.5))
        for key in ("transition_dip_s", "unload_dip_s"):
            for bad in (-.1, True, 2.1, 1.55):
                with self.assertRaises(ValueError):
                    CanRecipe.parse({key: bad})
        data = dict(r.to_dict(), transition_dip_s=2, unload_dip_s=0)
        self.cycle.r = CanRecipe.parse(data)
        self.assertEqual(self.cycle.r.to_dict(), data)
        self.cycle.load.read.return_value = replace(self.sample, v=55.665)
        with self.assertRaisesRegex(station.CycleAbort, "outside"):
            self.settle()
        self.cycle.stop.wait.assert_not_called()
        target = replace(self.sample, v=53, cv_set=53, i=50)
        self.rx.info["dc_a"] = 50
        self.cycle.worker.sent_target = (50, 9)
        self.cycle.load.read.side_effect = [replace(target, v=51.665, unreg=True), target, target]
        self.assertEqual(self.cycle._settle_current(50, 53, "Setpoint 2")["measured"], 50)

    def test_report_3_with_simulated_recovery(self):
        from dataclasses import replace
        # First Maynuo unload reading from report 3. Later clean readings are simulated.
        transient = replace(self.sample, v=56.99934768676758, i=50.02398681640625, unreg=True)
        self.cycle.load.read.side_effect = [transient, self.sample, self.sample]
        self.assertEqual(self.settle()["measured"], 40)
        self.assertEqual([q["flags"] for q in self.cycle.out.rows], [32, 0, 0])

    def test_unreg_resets_confirmation_and_requires_fresh_can(self):
        from dataclasses import replace
        self.cycle.load.read.side_effect = [self.sample, replace(self.sample, unreg=True)] + [self.sample]*3
        def lag(duration):
            self.clock.sleep(duration)
            if self.clock.now() > 10.25:
                self.rx.status_time = self.clock.now()
        self.cycle.stop.wait.side_effect = lag
        self.settle()
        self.assertEqual(self.cycle.load.read.call_count, 5)

    def test_unreg_cannot_extend_deadline(self):
        from dataclasses import replace
        self.cycle.load.read.return_value = replace(self.sample, unreg=True)
        with self.assertRaisesRegex(station.CycleAbort, "8 s: Maynuo UNREG"):
            self.settle()
        self.assertAlmostEqual(self.clock.now(), 18, delta=.101)

    def test_faults_and_changed_settings_still_abort_on_first_sample(self):
        from dataclasses import replace
        for change, reason in ((dict(faults=("OCP",)), "protection fault"),
                               (dict(remote=False), "load changed"), (dict(input_on=False), "load changed"),
                               (dict(mode="CC"), "load changed"), (dict(cv_set=53), "setting changed"),
                               (dict(v=55), "outside"), (dict(v=59), "station limits"),
                               (dict(i=56.1), "station limits"), (dict(i=55), "station limits")):
            with self.subTest(change=change):
                self.cycle.load.read.return_value = replace(self.sample, unreg=True, **change)
                with self.assertRaisesRegex(station.CycleAbort, reason):
                    self.settle()
                self.cycle.stop.wait.assert_not_called()

    def test_stop_while_unregulated(self):
        from dataclasses import replace
        self.cycle.load.read.return_value = replace(self.sample, unreg=True)
        self.cycle.stop.wait.side_effect = lambda _: setattr(self.cycle.stop.is_set, "return_value", True)
        with self.assertRaisesRegex(station.CycleAbort, "Stopped by the operator"):
            self.settle()
        self.assertEqual(self.cycle.load.read.call_count, 1)


class TestStation(unittest.TestCase):
    def setUp(self):
        pin = patch.object(station, "PIN", hashlib.sha256(CODE.encode()).hexdigest())
        pin.start()
        self.addCleanup(pin.stop)
        self.p = station.Profile(CODE)
        self.r = CanRecipe.parse(dict(request_v=58, minimum=52, firmware=7, current=55, maximum=55, max_w=3100, adapter="zlg"))
        self.bus = Bus()

    def test_local_only(self):
        with tempfile.TemporaryDirectory() as path, patch.dict("os.environ", LOCALAPPDATA=path):
            with self.assertRaises(ValueError):
                station.Profile.read()
            self.p.install()
            self.assertEqual(station.Profile.read().code, CODE)
            self.p.path().write_text(CODE+"0")
            with self.assertRaises(ValueError):
                station.Profile.read()

    def test_validation(self):
        rx = station.Receiver(self.p, self.r, "EXAMPLE1")
        rx.feed(self.bus.receive(), 1)
        self.assertFalse(rx.info["verified"])
        rx.feed(self.bus.receive(), 1.5)
        self.assertTrue(rx.info["verified"])
        with self.assertRaises(station.CycleAbort):
            rx.feed(dict(frames=[], dropped_malformed=0), 4)
        for field, value in ((1, 9), (3, 50)):
            batch = self.bus.receive()
            batch["frames"][field]["data"][3 if field==1 else 1] = value
            with self.assertRaises(station.CycleAbort):
                station.Receiver(self.p, self.r, "EXAMPLE1").feed(batch, 1)

    def test_baxy_firmware_default_and_saved_override(self):
        recipe = CanRecipe.parse(dict(request_v=58.4, minimum=50, current=55, maximum=55, max_w=3100))
        self.assertEqual(CanRecipe().firmware, 66)
        self.assertEqual(recipe.firmware, 66)
        self.assertEqual(CanRecipe.parse(dict(recipe.to_dict(), firmware=5)).firmware, 5)
        rx = station.Receiver(self.p, recipe, "EXAMPLE1")
        batch = self.bus.receive()
        batch["frames"][1]["data"][self.p.fw] = 66
        rx.feed(batch, 1)
        rx.feed(batch, 1.3)
        self.assertTrue(rx.info["verified"])
        batch["frames"][1]["data"][self.p.fw] = 5
        with self.assertRaisesRegex(station.CycleAbort, "Firmware mismatch"):
            rx.feed(dict(batch, frames=[batch["frames"][1]]), 1.6)

    def test_adapter_and_freshness(self):
        self.assertEqual(self.r.adapter, "zlg")
        with self.assertRaises(ValueError):
            CanRecipe.parse(dict(self.r.to_dict(), adapter="unknown"))
        recipe = CanRecipe.parse(dict(self.r.to_dict(), adapter="waveshare"))
        self.assertEqual(recipe.to_dict()["adapter"], "waveshare")
        rx = station.Receiver(self.p, recipe, "EXAMPLE1")
        rx.feed(self.bus.receive(), 1)
        rx.feed(self.bus.receive(), 2.25)
        self.assertTrue(rx.info["verified"])
        rx.feed(dict(frames=[], dropped_malformed=0), 3.6)
        with self.assertRaises(station.CycleAbort):
            rx.feed(dict(frames=[], dropped_malformed=0), 3.8)

    def test_short_message_age_and_diagnostics(self):
        self.bus.commands.append(False)
        for gap in (1.5, 3.2, 5):
            r = CanRecipe.parse(dict(self.r.to_dict(), adapter="waveshare", short_can_s=gap))
            rx = station.Receiver(self.p, r, "EXAMPLE1")
            rx.feed(self.bus.receive(), 0)
            rx.feed(self.bus.receive(), 1)
            rx.short_check.set()
            batch = self.bus.receive()
            del batch["frames"][1]
            rx.feed(batch, 1+gap)
            with self.assertRaisesRegex(station.CycleAbort, "expired.*firmware 00000103"):
                rx.feed(batch, 1+gap+.01)
            rx.short_check.clear()
            with self.assertRaisesRegex(station.CycleAbort, "limit 1.5 s"):
                rx.feed(batch, 1+gap+.02)

    def test_short_can_current_only_during_bounded_stimulus(self):
        r = CanRecipe.parse(dict(self.r.to_dict(), maximum=56, adapter="waveshare"))
        self.p.amp, self.p.scale = 6, 10
        rx = station.Receiver(self.p, r, "EXAMPLE1")
        self.bus.commands.append(False)
        rx.feed(self.bus.receive(), 0)
        rx.feed(self.bus.receive(), 1)
        rx.limit = 56
        frame = self.bus.receive()["frames"][0]
        frame["data"][6:] = [2, 50]  # 56.2 A in report 4
        batch = dict(frames=[frame], dropped_malformed=0)
        with self.assertRaisesRegex(station.CycleAbort, "56.2 A > 56 A"):
            rx.feed(batch, 1.01)
        rx.short_check.set()
        rx.short_until = 2
        rx.feed(batch, 1.1)
        self.assertEqual(rx.info["short_can_peak_a"], 56.2)
        frame["data"][self.p.volt:self.p.volt+2] = [2, 48]
        with self.assertRaisesRegex(station.CycleAbort, "W > 3100 W"):
            rx.feed(batch, 1.2)
        frame["data"][self.p.volt:self.p.volt+2] = [0, 79]
        with self.assertRaisesRegex(station.CycleAbort, "56.2 A > 56 A"):
            rx.feed(batch, 2)

    def test_burst_order_and_wrong_serial(self):
        recipe = CanRecipe.parse(dict(self.r.to_dict(), adapter="waveshare"))
        self.p.count = 5
        batch = self.bus.receive()
        header = batch["frames"][2]
        batch["frames"][2:] = [dict(header, data=[n]+[64+n]*7) for n in (1,2,4,5,3)]
        rx = station.Receiver(self.p, recipe, "".join(x*7 for x in "ABCDE"))
        rx.feed(batch, 1)
        rx.feed(batch, 2.25)
        self.assertTrue(rx.info["verified"])
        with self.assertRaises(station.CycleAbort):
            station.Receiver(self.p, recipe, "WRONG").feed(batch, 1)
        with self.assertRaises(station.CycleAbort):
            rx.feed(dict(batch, frames=[header, header]), 2.3)

    def test_adapter_failure_before_load(self):
        with tempfile.TemporaryDirectory() as path:
            b = Bench(tmp=path)
            b.svc.close()
            load = b._load(None)
            with patch.object(load, "identify") as identify, patch.object(
                    self.bus, "open", side_effect=RuntimeError("Adapter unavailable")):
                c = station.StationCycle(load, b._eic(None), self.r, profile=self.p,
                    factory=lambda:self.bus, serial="EXAMPLE1", clock=b.clock.now, sleep=b.clock.sleep)
                self.assertEqual(c.run().status, "blocked")
                identify.assert_not_called()
                self.assertFalse(self.bus.commands)

    def test_rejected_current_never_sends_full_request(self):
        with tempfile.TemporaryDirectory() as path:
            b = Bench(tmp=path)
            b.svc.close()
            load = b._load(None)
            def prompt(kind, text):
                if kind == "charger_on":
                    load.switch_charger_on()
                    return True
                return False
            c = station.StationCycle(load, b._eic(None), self.r, profile=self.p,
                factory=lambda:self.bus, serial="EXAMPLE1", clock=b.clock.now, sleep=b.clock.sleep,
                on_prompt=prompt)
            out = c.run()
            self.assertFalse(out.station["output_low"])
            self.assertEqual(out.status, "off_unverified")
            self.assertTrue(self.bus.commands[-1])
            self.assertTrue(all(amps <= 5 for amps, stop in self.bus.requests))
            self.assertNotIn("on", load.commands)

    def test_cycle(self):
        with tempfile.TemporaryDirectory() as path:
            b = Bench(tmp=path, i_cv53=54.6, i_cv55=54.5)
            b.svc.close()  # This cycle uses only the two fakes, never the database.
            load = b._load(None)
            self.bus.on_stop = lambda: setattr(load, "charger_on", False)
            c = station.StationCycle(load, b._eic(None), self.r, profile=self.p, factory=lambda:self.bus,
                                     serial="EXAMPLE1", clock=b.clock.now, sleep=b.clock.sleep,
                                     on_prompt=lambda *_: load.switch_charger_on() or True)
            o = c.run()
            self.assertEqual(o.status, "complete", o.why)
            self.assertTrue(o.off and o.local and o.station["stopped"] and self.bus.closed)
            self.assertTrue(o.station["output_low"])
            self.assertEqual(self.bus.requests[0], (5, False))
            self.assertIn((55, False), self.bus.requests)
            self.assertIn(False, self.bus.commands)
            self.assertTrue(self.bus.commands[-1])
            self.assertEqual({row["point"] for row in o.rows if row.get("stable")}, {1,2})


class Test16S(unittest.TestCase):
    """Exercise the real worker and GUI service with a synthetic profile and fake instruments."""

    def setUp(self):
        from leanwatts_can.pdi.variant import CanInspection
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.b = b = Bench(tmp=tmp.name, ocv_v=58.53, i_cv53=10.01, i_cv55=10.02)
        b.svc.close()
        code = CODE + "-105"
        with patch.object(station, "PIN_16S", hashlib.sha256(code.encode()).hexdigest()):
            self.profile = station.Profile(code)
        self.profile.amp = 6
        self.bus = Bus()
        self.bus.station_soc = self.soc
        self.bus.station_request = self.request
        self.bus.receive = self.receive
        self.last_tx = 0
        self.restarts = []
        self.display = []
        self.allow_timeout = True
        b.svc = CanInspection(b.tmp, load_factory=b._load, eic_factory=b._eic, clock=b.clock.now,
                              sleep=b.clock.sleep, monitor_factory=lambda: self.bus)
        self.addCleanup(b.svc.close)
        b.svc.save_recipe({"firmware": 7, "pause_s": 5})
        for guard in (patch.object(station.Profile, "read", return_value=self.profile),
                      patch("leanwatts_can.pdi.variant.verify_station_driver")):
            guard.start()
            self.addCleanup(guard.stop)

    def soc(self, code, value):
        self.assertFalse(self.b.loads[-1].input_on)
        self.display.append(value)

    def request(self, code, volts, amps, stop):
        now = station.monotonic()
        load = self.b.loads[-1]
        if not stop and self.last_tx and now-self.last_tx > 1:
            self.assertFalse(load.charger_on or load.input_on)
            self.restarts.append((now-self.last_tx, amps))
        self.last_tx = now
        if load.input_on and not stop and amps < self.command:
            if load.cv_set < 54:
                load.i_cv53 = amps
            load.i_cv55 = amps
        load.charger_on = not stop
        self.bus.commands.append(stop)
        self.bus.requests.append((amps, stop))

    def receive(self):
        if not self.last_tx or self.bus.commands[-1] or station.monotonic()-self.last_tx > .6:
            if self.last_tx and self.allow_timeout:
                self.b.loads[-1].charger_on = False
            return dict(dropped_malformed=0, frames=[])
        batch = Bus.receive(self.bus)
        if self.b.loads[-1].input_on:
            amps = self.bus.requests[-1][0]
            batch["frames"][0]["data"][6:] = list(int(amps*self.profile.scale).to_bytes(2, "big"))
        batch["frames"][0]["data"][5] = self.display[-1] if self.display else 0
        return batch

    def attempt(self):
        from leanwatts_can.tests.test_pdi_support import OP
        self.command = self.b.svc.recipe().current
        self.session = self.b.svc.open_session(mode="individual", operator=OP)
        return self.b.run(self.session, serial="", oem="EXAMPLE1")

    def test_eic_is_mandatory_before_any_start(self):
        self.b.eic_kw["fail"] = True
        check = self.b.svc.check_instruments("LOAD", "EIC")
        self.assertFalse(check.ok or check.eic_ok)
        result = self.attempt()
        self.assertNotEqual(result.result, "PASS")
        self.assertFalse(self.bus.commands)
        self.assertNotIn("on", self.b.loads[-1].commands)

    def test_profile_and_driver_gate(self):
        self.profile.soc_id = None
        with self.assertRaisesRegex(ValueError, "SOC"):
            self.b.svc.check_instruments("LOAD", "EIC")
        self.profile.soc_id = 0x105
        with patch("leanwatts_can.pdi.variant.verify_station_driver", side_effect=ValueError("driver")):
            with self.assertRaisesRegex(ValueError, "driver"):
                self.attempt()
        self.assertFalse(self.bus.commands)
        self.assertFalse(self.b.loads)

    def test_16s_complete(self):
        import csv
        self.assertTrue(self.b.svc.check_instruments("LOAD", "EIC").ok)
        self.assertFalse(self.bus.commands)
        result = self.attempt()
        self.assertEqual(result.result, "PASS", result.reasons)
        self.assertTrue(result.shutdown_verified)
        self.assertEqual(self.bus.requests[0], (5, False))
        self.assertIn((10, False), self.bus.requests)
        self.assertEqual(set(self.display), {25, 75})
        self.assertEqual(len(self.restarts), 1)
        self.assertGreaterEqual(self.restarts[0][0], 5)
        self.assertEqual(self.restarts[0][1], 5)
        self.assertEqual(self.bus.commands[-4:], [True]*4)
        self.assertTrue(result.details["can"]["output_low"])
        self.assertAlmostEqual(result.measurements["efficiency_pct"], 95 * .99, places=2)
        report = self.b.tmp / "test.csv"
        self.b.svc.export_full_csv(self.session.id, report)
        with report.open(encoding="utf-8-sig") as f:
            rows = list(csv.reader(f))
        self.assertEqual(len(rows[0]), len(rows[1]))
        self.assertIn("Point 2 AC W", rows[0])
        self.assertIn("Restart verified", rows[0])

    def test_disabled_protections_keep_both_points_unload_and_verified_stop(self):
        svc = self.b.svc
        svc.save_recipe(dict(svc.operating_preset, run_short=False, run_clamp=False,
                             run_voltage=False, run_cutoff=False))
        self.b.load_kw.update(i_cv53=55, i_cv55=50)
        result = self.attempt()
        steps = result.details["aft_steps"]
        for key in ("short", "clamp", "voltage", "cutoff"):
            self.assertEqual(steps[key]["state"], "SKIPPED")
        for key in ("point1", "point2", "unload", "off", "timeout", "restart", "stop", "local"):
            self.assertEqual(steps[key]["state"], "PASS")
        self.assertTrue(result.shutdown_verified)
        svc.save_recipe(dict(run_short=True))
        dest = self.b.tmp / "skipped.xlsx"
        svc.export_summary(self.session.id, dest)
        cells = report_cells(dest)
        self.assertEqual(cells["C5"], "INCOMPLETE")
        self.assertEqual(list(cells.values()).count("SKIPPED"), 5)
        self.assertIn("Disabled in recipe", cells.values())

    def test_production_basic_path_reduces_in_small_steps_and_still_verifies_stop(self):
        svc = self.b.svc
        svc.save_recipe(dict(svc.operating_preset, down1=50, down2=45, down3=40, down4=5,
                             run_soc=False, run_timeout=False, run_short=False, run_clamp=False,
                             run_voltage=False, run_cutoff=False))
        self.b.load_kw.update(i_cv53=55, i_cv55=50)
        result = self.attempt()
        self.assertEqual(result.result, "PASS", result.reasons)
        self.assertTrue(result.shutdown_verified)
        self.assertFalse(self.restarts or self.display)
        self.assertTrue(self.bus.commands[-1])
        steps = result.details["aft_steps"]
        for key in ("soc", "lcd", "timeout", "restart", "short", "clamp", "voltage", "cutoff"):
            self.assertEqual(steps[key]["state"], "SKIPPED")
        for key in ("can", "fw", "ocv", "point1", "point2", "unload", "off", "stop", "local"):
            self.assertEqual(steps[key]["state"], "PASS")
        requests = [a for a, stop in self.bus.requests if not stop]
        ramp = requests[requests.index(50):]
        self.assertEqual(ramp[-1], 5)
        self.assertTrue(all(0 <= x-y <= 3 for x,y in zip(ramp, ramp[1:])))
        self.assertEqual([q["target"] for q in result.details["can"]["unload"]], [45, 40, 5])
        dest = self.b.tmp / "basic.xlsx"
        svc.export_summary(self.session.id, dest)
        cells = report_cells(dest)
        self.assertEqual(cells["C5"], "INCOMPLETE")
        self.assertGreaterEqual(list(cells.values()).count("SKIPPED"), 8)

    def test_skip_unload_removes_checkpoints_but_preserves_verified_ramp_and_off(self):
        svc = self.b.svc
        svc.save_recipe(dict(svc.operating_preset, down1=50, down2=45, down3=40, down4=5,
                             run_soc=False, run_timeout=False, run_short=False, run_clamp=False,
                             run_voltage=False, run_cutoff=False, run_unload=False))
        self.b.load_kw.update(i_cv53=55, i_cv55=50)
        result = self.attempt()
        self.assertEqual(result.result, "PASS", result.reasons)
        self.assertTrue(result.shutdown_verified and self.bus.commands[-1])
        steps = result.details["aft_steps"]
        self.assertEqual(steps["unload"]["state"], "SKIPPED")
        for key in ("point1", "point2", "off", "stop", "local"):
            self.assertEqual(steps[key]["state"], "PASS")
        can = result.details["can"]
        self.assertEqual([q["target"] for q in can["unload"]], [5])
        self.assertEqual([q["target"] for q in can["unload_ramp"]], list(range(47, 5, -3)))
        self.assertGreater(can["unload_elapsed_s"], 0)
        dest = self.b.tmp / "ramp.xlsx"
        svc.export_summary(self.session.id, dest)
        cells = report_cells(dest)
        self.assertEqual(cells["C5"], "INCOMPLETE")
        self.assertIn("Unload checkpoints SKIPPED", str(cells.values()))
        self.assertIn("Controlled unload", str(cells.values()))

    def _basic_recipe(self):
        svc = self.b.svc
        svc.save_recipe(dict(svc.operating_preset, basic_stop=True, run_unload=False,
                             run_soc=False, run_lcd=False, run_timeout=False, run_restart=False,
                             run_short=False, run_clamp=False, run_voltage=False, run_cutoff=False))
        self.b.load_kw.update(i_cv53=55, i_cv55=50)

    def test_basic_stops_under_load_no_reduction_or_restart(self):
        self._basic_recipe()
        stops = []
        def capture(*args):
            if args[-1]:
                stops.append(self.b.loads[-1].input_on)
            self.request(*args)
        self.bus.station_request = capture
        result = self.attempt()
        self.assertEqual(result.result, "PASS", result.reasons)
        self.assertTrue(stops[0] and result.shutdown_verified)
        self.assertTrue(all(self.bus.commands[self.bus.commands.index(True):]))
        start = self.bus.requests.index((50, False))
        self.assertEqual({a for a,stop in self.bus.requests[start:]}, {50})
        self.assertFalse(self.restarts)
        can = result.details["can"]
        self.assertTrue(can["point_stop_verified"])
        self.assertNotIn("unload_ramp", can)
        self.assertNotIn("pause_elapsed_s", can)
        for key in ("unload", "voltage", "cutoff", "timeout", "restart"):
            self.assertEqual(result.details["aft_steps"][key]["state"], "SKIPPED")
        dest = self.b.tmp / "point-stop.xlsx"
        self.b.svc.export_summary(self.session.id, dest)
        cells = report_cells(dest)
        self.assertEqual(cells["C5"], "INCOMPLETE")
        self.assertIn("Point 2 STOP PASS", str(cells.values()))

    def test_basic_rejects_stop_failure_without_restart(self):
        self._basic_recipe()
        def fail(*args):
            if args[-1]:
                raise RuntimeError("STOP transmission failed")
            self.request(*args)
        self.bus.station_request = fail
        result = self.attempt()
        self.assertNotEqual(result.result, "PASS")
        self.assertFalse(result.shutdown_verified)
        self.assertFalse(self.restarts)
        self.assertFalse(result.details["can"].get("point_stop_verified"))

    def test_skip_unload_keeps_low_current_baseline_for_timeout_and_restart(self):
        svc = self.b.svc
        svc.save_recipe(dict(svc.operating_preset, run_soc=False, run_short=False, run_clamp=False,
                             run_unload=False, run_timeout=True, run_restart=True, pause_s=5))
        self.b.load_kw.update(i_cv53=55, i_cv55=50)
        result = self.attempt()
        self.assertEqual(result.result, "PASS", result.reasons)
        steps = result.details["aft_steps"]
        self.assertEqual(steps["unload"]["state"], "SKIPPED")
        for key in ("voltage", "cutoff"):
            self.assertEqual(steps[key]["state"], "BLOCKED")
        for key in ("off", "timeout", "restart", "stop", "local"):
            self.assertEqual(steps[key]["state"], "PASS")
        self.assertEqual(result.details["can"]["unload"][-1]["target"], 5)
        self.assertEqual(len(self.restarts), 1)
        self.assertLessEqual(self.restarts[0][1], 5)
        self.assertTrue(result.shutdown_verified)

    def _test_scans(self, mode, akasa, oem, mismatch=False):
        from leanwatts_can.tests.test_pdi_support import OP
        svc = self.b.svc
        svc.save_recipe(dict(scan_mode=mode, run_soc=False, run_timeout=False, run_short=False,
                             run_clamp=False, run_voltage=False, run_cutoff=False))
        unit = "WO-S00479-1-002"
        session = svc.open_session(mode="wo", work_order="WO-S00479", operator=OP,
                                   first=1, last=3, worklist={"serials": [{"serial": unit, "line_seq": 2}]})
        self.command = svc.recipe().current
        if mode != "akasa":
            self.assertEqual(session.scan("EXAMPLE1", "WO-S00479-1-001").status, "oem_not_in_work_order")
        if mode != "work_order":
            self.assertEqual(session.scan("", unit).status, "akasa_required")
        result = self.b.run(session, serial=akasa, oem=oem)
        if mismatch:
            self.assertNotEqual(result.result, "PASS")
            self.assertIn("AKASA serial mismatch", str(result.reasons))
            self.assertNotIn("on", self.b.loads[-1].commands)
            return
        self.assertEqual(result.result, "PASS", result.reasons)
        self.assertTrue(result.shutdown_verified)
        self.assertEqual(session.scan(akasa, oem).status, "retest_needs_confirm")
        self.assertEqual(session.coverage()["tested"], int(bool(oem)))
        dest = self.b.tmp / "scans.xlsx"
        svc.export_summary(session.id, dest)
        cells = report_cells(dest)
        n = "6" if oem else "8"
        self.assertEqual(cells["B4"], "Work-order serial")
        self.assertEqual(cells["C4"], "AKASA serial")
        self.assertEqual(cells["B"+n], oem or "")
        self.assertEqual(cells["C"+n], akasa)
        self.assertEqual(cells["D"+n], "INCOMPLETE")
        for label, value in (("CAN serial", "EXAMPLE1"),
                             ("CAN serial comparison", "SKIPPED" if mode == "work_order" else "MATCH")):
            col, = [key[:-1] for key, v in cells.items() if key.endswith("4") and v == label]
            self.assertEqual(cells[col+n], value)
        for gap in ("A5", "A7"):
            self.assertNotIn(gap, cells)

    def test_distinct_scans_match_the_correct_sources(self):
        self._test_scans("both", "EXAMPLE1", "WO-S00479-1-002")

    def test_wrong_akasa_does_not_energize_load(self):
        self._test_scans("both", "WRONG", "WO-S00479-1-002", mismatch=True)

    def test_work_order_only_preserves_can_identity(self):
        self._test_scans("work_order", "", "WO-S00479-1-002")

    def test_akasa_only_cannot_fill_order_positions(self):
        self._test_scans("akasa", "EXAMPLE1", None)

    def test_operating_setpoints(self):
        svc = self.b.svc
        self.assertEqual(svc.recipe().second_current, 10)
        with self.assertRaises(ValueError):
            svc.save_recipe(dict(svc.operating_preset, current2=55))
        with self.assertRaises(ValueError):
            svc.save_recipe(dict(svc.operating_preset, max_w=2900))
        svc.save_recipe(dict(svc.operating_preset, voltage_tolerance=.6, current_tolerance=1.5))
        self.b.load_kw.update(i_cv53=55, i_cv55=50)
        result = self.attempt()
        self.assertEqual(result.result, "PASS", result.reasons)
        can = result.details["can"]
        self.assertEqual(can["transition"], dict(cv=53, target=50, measured=50, can_a=50))
        self.assertGreaterEqual(can["load_peak_v"], 58.4)
        self.assertIn((55, False), self.bus.requests)
        self.assertIn((50, False), self.bus.requests)
        self.assertNotIn((60, False), self.bus.requests)
        # Later recipe edits must not change a historical report.
        svc.save_recipe(dict(voltage_tolerance=1.2, current_tolerance=2.2))
        import csv
        full = self.b.tmp / "full.csv"
        svc.export_full_csv(self.session.id, full)
        with full.open(encoding="utf-8-sig") as f:
            row = next(csv.DictReader(f))
        self.assertEqual(row["Final barcode serial number"], "EXAMPLE1")
        self.assertIn("Work order number", row)
        self.assertEqual(float(row["Point 2 AC min V"]), 230)
        self.assertEqual(row["Voltage tolerance V"], "0.6")
        self.assertEqual(row["Current tolerance A"], "1.5")
        self.assertEqual(row["60 A request (A)"], "BLOCKED")
        self.assertEqual(float(row["Point 1 min V"]), 52.4)
        self.assertEqual(float(row["Point 2 max A"]), 51.5)
        self.assertTrue(row["Point 2 Estimated efficiency % (PF 1)"])
        dest = self.b.tmp / "report.xlsx"
        svc.export_summary(self.session.id, dest)
        report = "\n".join(report_cells(dest).values())
        for label in ("±0.6 V, ±1.5 A", "53 V, 55 A", "57 V, 50 A", "output stays ON", "2915.0", "2850.0"):
            self.assertIn(label, report)

    def test_full_current_and_advisory_eic(self):
        self.b.svc.save_recipe(dict(current=55, minimum=53, maximum=56, max_w=3100))
        self.b.load_kw.update(i_cv53=53.98, i_cv55=53.46)
        self.b.eic_kw["pf"] = 1.02
        result = self.attempt()
        self.assertEqual(result.result, "PASS", result.reasons)
        self.assertFalse(result.warnings)
        self.assertAlmostEqual(result.measurements["efficiency_pct"], 95 * 1.02, places=2)
        self.assertEqual(result.details["analyzer_pf55"], 1.02)
        self.assertEqual(result.details["assumed_pf"], 1)
        self.assertFalse(result.details["can"].get("eic_notes"))
        self.assertFalse(result.measurements["efficiency_validated"])
        self.assertEqual([x["target"] for x in result.details["can"]["unload"]], [40, 25, 10, 5])
        dest = self.b.tmp / "report.xlsx"
        self.b.svc.export_summary(self.session.id, dest)
        report = "\n".join(report_cells(dest).values())
        self.assertIn("EXAMPLE1", report)
        self.assertAlmostEqual(float(report_cells(dest)["N5"]), 96.9, places=2)
        self.assertAlmostEqual(float(report_cells(dest)["W5"]), 96.9, places=2)
        self.assertIn("PF 1.00", report)
        self.assertIn("Automated Functional Test", report)
        self.assertIn("54 V, 55 A", report)
        cells = report_cells(dest)
        # Shared barcode is shown in three separate columns, still one attempt.
        for header in ("Work-order serial", "AKASA serial", "CAN serial"):
            column, = [ref[:-1] for ref, text in cells.items() if text == header and ref.endswith("4")]
            self.assertEqual(cells[column + "5"], "EXAMPLE1")
            self.assertNotIn(column + "6", cells)
        self.assertEqual(report.count("EXAMPLE1"), 3)
        self.b.svc.export_summary(self.session.id, dest, "Lead & QA", customer="Example Co", work_order="WO-001",
                                  inspector="Inspector <A>", process="Remote", inspection_date="01 Feb 2026")
        report = "\n".join(report_cells(dest).values())
        for item in ("Lead & QA", "Example Co", "WO-001", "Inspector <A>", "Remote", "01 Feb 2026"):
            self.assertIn(item, report)
        self.assertEqual(report_cells(dest)["C4"], "AFT result")

    def test_line_variation_and_missing_pair(self):
        from leanwatts_can.pdi.summary import paired_estimate, point_estimate
        rows = [dict(ac=v, amps=3000/v, v=57, i=50) for v in (250, 230, 240, 231, 232)]
        m = paired_estimate(rows)
        self.assertEqual((m["ac_min_v"], m["ac_max_v"]), (230, 250))
        self.assertAlmostEqual(point_estimate(m)[1], 95)
        rows[1]["amps"] = None
        self.assertEqual(point_estimate(paired_estimate(rows)), (None, None))

    def test_window_tracks_baxy_recipe_tolerance(self):
        from types import SimpleNamespace
        cycle = object.__new__(station.StationCycle)
        cycle.r = SimpleNamespace(voltage_tolerance=.8)
        window = []
        for n in range(5):
            result = cycle.cv_window(window, dict(t=n, v=53.7, i=55, flags=0), 53, 56)
        self.assertTrue(result["ok"])
        self.assertFalse(cycle.cv_window(window, dict(t=5, v=53.9, i=55, flags=0), 53, 56)["ok"])
        self.assertEqual(window, [])

    def test_pf_one_with_missing_input(self):
        from leanwatts_can.pdi.summary import unity_estimate
        for value in (None, 0, float("nan")):
            self.assertEqual(unity_estimate(230, value, 54, 53), (None, None))
        self.assertEqual(unity_estimate(230, 14, 54, 0), (3220, 0))
        self.assertAlmostEqual(unity_estimate(231.838693, 13.767983, 54.006686, 53.457883)[1], 90.44885, places=4)

    def test_silent_live_output_inhibits_restart(self):
        self.allow_timeout = False
        result = self.attempt()
        self.assertIn("Restart inhibited", str(result.reasons))
        self.assertNotEqual(result.result, "PASS")
        self.assertFalse(self.restarts)
        self.assertTrue(self.bus.commands[-1])

    def test_trip_and_limits(self):
        r = self.b.svc.recipe()
        self.assertEqual((r.request_v, r.trip_v, r.maximum, r.max_w), (58.4, 59, 12, 710))
        for edit in ({"soc2": 25}, {"max_w": 500}, {"trip_v": 58.4}, {"current": 55}):
            with self.assertRaises(ValueError):
                self.b.svc.save_recipe(edit)
        batch = Bus.receive(self.bus)
        batch["frames"][0]["data"][3] = 59
        with self.assertRaises(station.CycleAbort):
            station.Receiver(self.profile, r, "EXAMPLE1").feed(batch, 1)
