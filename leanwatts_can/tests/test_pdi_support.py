"""Shared helpers for the PDI engine tests (no tests here). Fakes only; no serial port is ever opened."""
import tempfile
import threading
import unittest
from unittest import mock
from pathlib import Path

from leanwatts_can.pdi.eic import FakeEic
from leanwatts_can.pdi.load import FakeLoad, SimClock
from leanwatts_can.pdi.service import Callbacks, Operator, PdiService

OP = Operator("Test Operator", "LW-131", "password")
SERIAL = "25A712260001SB50AL"
OEM = "WO-S00479-1-001"
WORKLIST = {"wo_number": "WO-S00479-1", "serials": [{"serial": f"WO-S00479-1-{n:03d}"} for n in range(1, 101)]}


class Bench:
    """A service wired to fakes. Each attempt gets a fresh FakeLoad built by `load_kw` (can be changed between attempts)."""

    def __init__(self, tmp=None, real=True, **load_kw):
        self.real = real  # real=True: fakes report simulation=False so PASS/payload paths can be tested
        self.tmp = Path(tmp or tempfile.mkdtemp())
        self.clock = SimClock()
        self.load_kw = load_kw
        self.eic_kw = {}
        self.loads = []
        self.eics = []
        self.svc = self.make_service()

    def make_service(self):
        return PdiService(self.tmp, load_factory=self._load, eic_factory=self._eic, clock=self.clock.now,
                          sleep=self.clock.sleep, tool_version="test", port_lister=lambda: [])

    def _load(self, port):
        f = FakeLoad(self.clock, **self.load_kw)
        if self.real:
            f.simulation = False
        self.loads.append(f)
        return f

    def _eic(self, port):
        e = FakeEic(self.clock, self.loads[-1], **self.eic_kw)
        if self.real:
            e.simulation = False
        self.eics.append(e)
        return e

    def callbacks(self, **over):
        def prompt(kind, text):
            if kind == "charger_on":
                self.loads[-1].switch_charger_on()
            return True
        kw = dict(on_prompt=prompt)
        kw.update(over)
        return Callbacks(**kw)

    def session(self, **kw):
        args = dict(mode="wo", work_order="WO-S00479-1", first=1, last=100, stage="pre_potting", operator=OP,
                    worklist=WORKLIST)
        args.update(kw)
        return self.svc.open_session(**args)

    def run(self, sess, serial=SERIAL, oem=OEM, confirm=False, stop=None, cb=None):
        return sess.start_attempt(serial, oem, confirm_retest=confirm, callbacks=cb or self.callbacks(),
                                  stop=stop or threading.Event())


class PdiTestCase(unittest.TestCase):
    """Any attempt to open a real serial port fails the test."""

    def setUp(self):
        p = mock.patch("serial.Serial", side_effect=AssertionError("a serial port was opened in a test"))
        p.start()
        self.addCleanup(p.stop)
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)

    def bench(self, **kw):
        bench = Bench(tempfile.mkdtemp(dir=self.tmpdir.name), **kw)
        self.addCleanup(bench.svc.close)
        return bench
