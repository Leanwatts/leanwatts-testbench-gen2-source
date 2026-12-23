"""M8437B automatic test and captured mode transitions. No physical instruments."""
import csv
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
from unittest import TestCase
from unittest.mock import Mock

from leanwatts_can.pdi.aft import protection_step
from leanwatts_can.pdi.cycle import CycleAbort
from leanwatts_can.pdi.load import LoadSample
from leanwatts_can.pdi.short_station import ShortStation
from leanwatts_can.pdi.short_trace import review_maynuo
from leanwatts_can.pdi.variant import CanInspection, CanRecipe, StationLoad


class TestShortStation(TestCase):
    def setUp(self):
        self.r = CanRecipe.parse(CanInspection.operating_preset)
        self.controller = Mock(independent_release=True)
        for name in ("ready", "arm", "armed", "start_short", "released"):
            getattr(self.controller, name).return_value = True
        load = StationLoad(Mock(), short_controller=self.controller)
        stop = Mock()
        stop.is_set.return_value = False
        worker = NS(rx=NS(info={"verified": True}, was_running=True), sent_target=(55, 0), target=55)
        self.cycle = NS(r=self.r, load=load, stop=stop, worker=worker, guard=Mock(),
                        out=NS(station={}), aft=Mock(), on_dc=Mock())
        load.aft_driver = ShortStation(self.cycle, self.controller)
        self.samples = [LoadSample(t, 53, 55, True, "CV", 0, 53, remote=True) for t in range(5)]
        self.samples += [LoadSample(t, .02, 0, True, "SHORT", 0, 0, remote=True) for t in (5,6,7)]
        self.samples += [LoadSample(8, .03, 0, True, "CV", 0, 53, remote=True, unreg=True)]
        self.samples += [LoadSample(t, 53, 55, True, "CV", 0, 53, remote=True) for t in range(9,15)]
        load.read = Mock(side_effect=iter(self.samples))

    def test_automatic_three_seconds_no_operator(self):
        protection_step(self.cycle, "short")
        record = self.cycle.out.station["protection"]["short"]
        self.assertEqual((record["status"], record["short_s"], record["recovery_s"]), ("PASS", 3, 1))
        self.controller.arm.assert_called_once_with(3)
        self.controller.start_short.assert_called_once()
        self.controller.request_release.assert_called()
        self.cycle.load._m.set_input.assert_not_called()

    def test_disconnected_or_timed_out_release(self):
        self.controller.released.return_value = False
        with self.assertRaisesRegex(CycleAbort, "recovery unverified"):
            protection_step(self.cycle, "short")
        self.assertEqual(self.cycle.out.station["protection"]["short"]["status"], "REVIEW")

    def test_interruption_preserves_shutdown_observation(self):
        from dataclasses import replace
        self.samples[9] = replace(self.samples[9], input_on=False)
        with self.assertRaisesRegex(CycleAbort, "input OFF"):
            protection_step(self.cycle, "short")
        result = self.cycle.out.station["protection"]["short"]
        self.assertEqual(result["shutdown"], "Observed")
        self.assertTrue(result["interrupted"])
        self.assertNotIn("recovery_s", result)
        self.controller.request_release.assert_called()

    def test_missing_timer_does_not_start(self):
        self.controller.armed.return_value = False
        with self.assertRaisesRegex(CycleAbort, "not armed"):
            protection_step(self.cycle, "short")
        self.controller.start_short.assert_not_called()
        self.cycle.load.aft_driver = ShortStation(self.cycle, None)
        protection_step(self.cycle, "short")
        self.assertEqual(self.cycle.out.station["protection"]["short"]["status"], "BLOCKED")

    def test_mode_detection_is_model_specific(self):
        r = NS(mode="UNKNOWN", mode_code=0x3B1A, model_code=140, firmware_code=42,
               acquired_at=0, voltage=1, current=2, input_on=True, remote=True, faults=(), unregulated=False)
        self.assertEqual(self.cycle.load._sample(r).mode, "SHORT")
        r.model_code = 141
        self.assertEqual(self.cycle.load._sample(r).mode, "UNKNOWN")

    def test_measured_timing_without_can_cannot_be_a_pass(self):
        with TemporaryDirectory() as d:
            path = Path(d) / "trace.csv"
            with path.open("w", newline="") as f:
                writer = csv.writer(f)
                writer.writerow("elapsed_s mode_code terminal_V current_A input_on CV_setting_V UNREG faults".split())
                for t, mode, a, on in [(4.579, 2, 55, True), (4.954, 26, 55.246, True),
                                       (6.938, 26, 0, True), (9, 26, 0, True), (10.907, 26, 0, True),
                                       (11.235, 2, 0, True), (13.5, 2, 0, False), (14.516, 2, 0, True)]:
                    writer.writerow([t, hex(0x3b00 + mode), 52 if a else .04, a, on, 52, False, ""])
            report = review_maynuo(path, self.r)
            self.assertIn("1.984 s", report)
            self.assertIn("6.281 s", report)
            self.assertIn("interrupted", report)
            self.assertNotIn("PASS", report)
