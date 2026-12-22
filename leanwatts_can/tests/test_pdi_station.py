"""Synthetic profile only. No vendor IDs, station files or connected instruments."""
import hashlib
import tempfile
import unittest
from unittest.mock import patch

from leanwatts_can.pdi import station
from leanwatts_can.pdi.variant import CanRecipe
from leanwatts_can.tests.test_pdi_support import Bench

CODE = "TEST-101-102-103-104-125000-50-1-4-0-2-3-2-4-0-1-2-3-2-20-2-0-1-1"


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
        b.load_kw.update(cutoff_v=58.4, collapse_a=.9)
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
            load.dead = False
        self.last_tx = now
        load.charger_on = not stop
        self.bus.commands.append(stop)
        self.bus.requests.append((amps, stop))

    def receive(self):
        if not self.last_tx or self.bus.commands[-1] or station.monotonic()-self.last_tx > .6:
            if self.last_tx and (self.allow_timeout or self.b.loads[-1].dead):
                self.b.loads[-1].charger_on = False
            return dict(dropped_malformed=0, frames=[])
        batch = Bus.receive(self.bus)
        batch["frames"][0]["data"][5] = self.display[-1] if self.display else 0
        return batch

    def attempt(self):
        from leanwatts_can.tests.test_pdi_support import OP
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
        self.assertEqual(len(self.restarts), 2)
        self.assertGreaterEqual(self.restarts[-1][0], 5)
        self.assertEqual([amp for _, amp in self.restarts], [5, 5])
        self.assertEqual(result.details["cutoff_set_a"], .9)
        self.assertEqual(result.measurements["cutoff_v"], 58.4)
        self.assertTrue(result.details["can"]["auto_cutoff"])
        self.assertEqual([c for c in self.b.loads[-1].commands if c.startswith("cc ")],
                         ["cc 1.1", "cc 1.0", "cc 0.9"])
        self.assertEqual(self.bus.commands[-4:], [True]*4)
        self.assertTrue(result.details["can"]["output_low"])
        self.assertAlmostEqual(result.measurements["efficiency_pct"], 95, places=1)
        report = self.b.tmp / "test.csv"
        self.b.svc.export_full_csv(self.session.id, report)
        with report.open(encoding="utf-8-sig") as f:
            rows = list(csv.reader(f))
        self.assertEqual(len(rows[0]), len(rows[1]))
        self.assertIn("Point 2 AC W", rows[0])
        self.assertIn("Restart verified", rows[0])

    def test_silent_live_output_inhibits_restart(self):
        self.allow_timeout = False
        result = self.attempt()
        self.assertIn("Restart inhibited", str(result.reasons))
        self.assertNotEqual(result.result, "PASS")
        self.assertEqual(len(self.restarts), 1)  # cutoff recovery only
        self.assertTrue(self.bus.commands[-1])

    def test_no_cutoff_never_commands_zero_or_restarts(self):
        self.b.load_kw["collapse_a"] = None
        result = self.attempt()
        self.assertNotEqual(result.result, "PASS")
        self.assertIn("No automatic cutoff", str(result.reasons))
        commands = self.b.loads[-1].commands
        self.assertIn("cc 0.1", commands)
        self.assertNotIn("cc 0.0", commands)
        self.assertFalse(self.restarts)
        self.assertTrue(self.bus.commands[-1] and result.shutdown_verified)

    def test_premature_loss_inhibits_restart(self):
        self.b.load_kw["collapse_a"] = 1.0
        result = self.attempt()
        self.assertIn("Premature output loss", str(result.reasons))
        self.assertFalse(self.restarts)
        self.assertNotEqual(result.result, "PASS")
        self.assertTrue(self.bus.commands[-1])

    def test_cutoff_settings_and_migration(self):
        import json
        svc = self.b.svc
        r = svc.recipe()
        self.assertEqual((r.start, r.hold), (1.2, 5))
        self.assertEqual(r.taper_steps(), [n / 10 for n in range(12, 0, -1)])
        for edit in ({"hold": 0}, {"start": 1}, {"start": 1.6}, {"current": 1, "minimum": .5}):
            with self.assertRaises(ValueError):
                svc.save_recipe(edit)
        old = r.to_dict()
        del old["start"], old["hold"]
        svc.store.db.execute("UPDATE meta SET value=? WHERE key='baxy'", (json.dumps(old),))
        with self.assertRaisesRegex(ValueError, "step 5"):
            svc.validate_run()
        self.assertEqual(svc.save_recipe({}).cv1, r.cv1)
        svc.validate_run()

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
