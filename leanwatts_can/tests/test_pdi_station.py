"""Synthetic profile only. No vendor IDs, station files or connected instruments."""
import hashlib
import tempfile
import unittest
from unittest.mock import patch

from leanwatts_can.pdi import station
from leanwatts_can.pdi.recipe import Recipe
from dataclasses import dataclass
from leanwatts_can.tests.test_pdi_support import Bench

CODE = "TEST-101-102-103-104-125000-50-1-4-0-2-3-2-4-0-1-2-3-2-20-2-0-1-1"


@dataclass(frozen=True)
class SyntheticRecipe(Recipe):
    request_v: int = 58
    minimum: int = 52
    maximum: int = 55
    current: int = 55
    firmware: int = 7
    index: int = 0
    cv1: int = 53
    cv2: int = 55


class Bus:
    def __init__(self):
        self.commands = []
        self.closed = False

    def open(self, **kw):
        pass

    def start(self, **kw):
        pass

    def station_request(self, code, volts, amps, stop):
        assert code == CODE
        self.commands.append(stop)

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
        self.r = SyntheticRecipe()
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

    def test_cycle(self):
        with tempfile.TemporaryDirectory() as path:
            b = Bench(tmp=path, i_cv53=54.6, i_cv55=54.5)
            self.addCleanup(b.svc.close)
            load = b._load(None)
            c = station.StationCycle(load, b._eic(None), self.r, profile=self.p, factory=lambda:self.bus,
                                     serial="EXAMPLE1", clock=b.clock.now, sleep=b.clock.sleep,
                                     on_prompt=lambda *_: load.switch_charger_on() or True)
            o = c.run()
            self.assertEqual(o.status, "complete", o.why)
            self.assertTrue(o.off and o.local and o.station["stopped"] and self.bus.closed)
            self.assertIn(False, self.bus.commands)
            self.assertTrue(self.bus.commands[-1])
            self.assertEqual({row["point"] for row in o.rows if row.get("stable")}, {1,2})
