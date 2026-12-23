"""M8437B automatic test and captured mode transitions. No physical instruments."""
import csv
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic
from types import SimpleNamespace as NS
from unittest import TestCase
from unittest.mock import Mock

from leanwatts_can.pdi.aft import protection_step
from leanwatts_can.pdi.cycle import CycleAbort
from leanwatts_can.pdi.load import LoadSample
from leanwatts_can.pdi.short_station import ShortStation
from leanwatts_can.pdi.short_trace import review_maynuo
from leanwatts_can.pdi.station import StationCycle
from leanwatts_can.pdi.variant import CanInspection, CanRecipe, StationLoad
from leanwatts_can.tests.test_maynuo import FakeSerial


class TestShortStation(TestCase):
    def setUp(self):
        self.r = CanRecipe.parse(CanInspection.operating_preset)
        self.controller = Mock(independent_release=True)
        for name in ("ready", "arm", "armed", "start_short", "released"):
            getattr(self.controller, name).return_value = True
        load = StationLoad(Mock(), short_controller=self.controller)
        stop = Mock()
        stop.is_set.return_value = False
        worker = NS(rx=NS(info={"verified": True}, was_running=True, short_check=Event()),
                    sent_target=(55, 0), target=55)
        self.cycle = NS(r=self.r, load=load, stop=stop, worker=worker, guard=Mock(),
                        out=NS(station={}), aft=Mock(), on_dc=Mock())
        load.aft_driver = ShortStation(self.cycle, self.controller)
        self.samples = [LoadSample(t, 53, 55, True, "CV", 0, 53, remote=True) for t in range(5)]
        self.samples += [LoadSample(t, .02, 0, True, "SHORT", 0, 0, remote=True) for t in (5,6,7)]
        self.samples += [LoadSample(8, .03, 0, True, "CV", 0, 53, remote=True, unreg=True)]
        self.samples += [LoadSample(t, 53, 55, True, "CV", 0, 53, remote=True) for t in range(9,15)]
        load.read = Mock(side_effect=iter(self.samples))

    def test_automatic_three_seconds_no_operator(self):
        window = self.cycle.worker.rx.short_check
        self.controller.start_short.side_effect = lambda deadline: window.is_set()
        protection_step(self.cycle, "short")
        self.assertFalse(window.is_set())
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

    def test_failed_external_arm_or_uncommissioned_load_does_not_start(self):
        self.controller.armed.return_value = False
        with self.assertRaisesRegex(CycleAbort, "not armed"):
            protection_step(self.cycle, "short")
        self.controller.start_short.assert_not_called()
        self.cycle.load.aft_driver = ShortStation(self.cycle, None)
        protection_step(self.cycle, "short")
        self.assertEqual(self.cycle.out.station["protection"]["short"]["status"], "BLOCKED")

    def direct_cycle(self):
        # Actual station factory and Modbus frames. Only the serial transport is fake.
        port = self.port = FakeSerial()
        port.model, port.firmware = 140, 42
        port.cc_code, port.cv_code = 0x3B01, 0x3B02
        port.mode = port.cv_code
        port.voltage_set = port.voltage = 53
        port.current = 55
        load = StationLoad.for_port("COM-test")
        load._m._serial_factory = lambda **kwargs: port
        self.addCleanup(load.close)
        load.identify()
        port.remote = port.input_on = True
        cycle = StationCycle(load, None, self.r, profile=NS(soc_id=1), factory=None, serial="TEST",
                             clock=lambda: 0, sleep=Mock(), stop=self.cycle.stop, on_prompt=Mock())
        cycle.worker.rx.info["verified"] = cycle.worker.rx.was_running = True
        cycle.worker.sent_target = (55, 0)
        real_read = load.read
        baseline = iter(range(5))
        recovery = iter(range(8, 16))
        def read():
            from dataclasses import replace
            if port.mode == 0x3B1A:
                port.voltage, port.current = .02, 0
                if not self.short_reads:
                    self.short_start = monotonic()
                t = 5 + (monotonic() - self.short_start)
                self.short_reads += 1
            else:
                port.voltage, port.current = 53, 55
                t = next(recovery) if self.short_reads else next(baseline)
            return replace(real_read(), t=t)
        self.short_reads = 0
        load.read = read
        return cycle

    def commands(self):
        return [int.from_bytes(q[7:9], "big") for q in self.port.requests if q[1] == 16]

    def test_standard_station_point_one_runs_short_then_cv_once(self):
        cycle = self.direct_cycle()
        cycle.point_accepted(1, [{"v": 53, "i": 55}] * 5)
        self.assertEqual(self.commands(), [26, 2])
        self.assertTrue(self.port.input_on)
        self.assertEqual(cycle.out.station["protection"]["short"]["status"], "PASS")
        self.assertEqual(list(cycle.out.station["aft_steps"]), ["point1", "short", "clamp", "point2"])
        self.assertEqual(cycle.out.station["protection"]["clamp"]["status"], "BLOCKED")

    def test_disabled_short_never_commands_load_and_advances_to_point_two(self):
        from dataclasses import replace
        cycle = self.direct_cycle()
        cycle.r = replace(cycle.r, run_short=False)
        cycle.point_accepted(1, [{"v": 53, "i": 55}] * 5)
        self.assertEqual(self.commands(), [])
        self.assertFalse(cycle.worker.rx.short_check.is_set())
        self.assertEqual(cycle.out.station["protection"]["short"]["status"], "SKIPPED")
        self.assertEqual(cycle.out.station["aft_steps"]["point2"]["state"], "RUNNING")
        self.assertEqual(cycle.out.station["protection"]["clamp"]["status"], "BLOCKED")

    def test_failed_baseline_never_shorts(self):
        cycle = self.direct_cycle()
        cycle.point_accepted(1, [{"v": 53, "i": 50}] * 5)
        self.assertEqual(self.commands(), [])

    def test_cancel_during_short_returns_to_cv_once(self):
        cycle = self.direct_cycle()
        cycle.stop.is_set.side_effect = lambda: self.short_reads > 0
        with self.assertRaisesRegex(CycleAbort, "Stopped by the operator"):
            cycle.point_accepted(1, [{"v": 53, "i": 55}] * 5)
        self.assertEqual(self.commands(), [26, 2])
        self.assertFalse(cycle.worker.rx.short_check.is_set())
        self.assertNotIn("point2", cycle.out.station["aft_steps"])

    def test_cv_ack_without_readback_cannot_advance(self):
        cycle = self.direct_cycle()
        write = self.port.write
        def ignore_cv(request):
            if request[1] == 16 and self.port.mode == 0x3B1A:
                self.port.ignore_write = True
            return write(request)
        self.port.write = ignore_cv
        with self.assertRaisesRegex(CycleAbort, "still in Short"):
            cycle.point_accepted(1, [{"v": 53, "i": 55}] * 5)
        self.assertEqual(self.commands(), [26, 2])
        self.assertNotIn("point2", cycle.out.station["aft_steps"])

    def test_lost_start_ack_requests_cv_without_retry(self):
        cycle = self.direct_cycle()
        write = self.port.write
        def drop_ack(request):
            count = write(request)
            if request[1] == 16 and self.port.mode == 0x3B1A:
                raise OSError("lost ack")
            return count
        self.port.write = drop_ack
        with self.assertRaises(CycleAbort):
            cycle.point_accepted(1, [{"v": 53, "i": 55}] * 5)
        self.assertEqual(self.commands(), [26, 2])
        self.assertEqual(cycle.out.station["protection"]["short"]["status"], "REVIEW")

    def test_link_loss_during_short_stops_can_and_does_not_continue(self):
        cycle = self.direct_cycle()
        write = self.port.write
        def disconnect(request):
            if self.port.mode == 0x3B1A:
                raise OSError("load disconnected")
            return write(request)
        self.port.write = disconnect
        with self.assertRaises(CycleAbort):
            cycle.point_accepted(1, [{"v": 53, "i": 55}] * 5)
        self.assertTrue(cycle.worker.done.is_set())
        self.assertNotIn("point2", cycle.out.station["aft_steps"])

    def test_load_current_limit_remains_active_during_short(self):
        from dataclasses import replace
        self.samples[5] = replace(self.samples[5], v=7.9, i=56.2)
        with self.assertRaisesRegex(CycleAbort, "outside station limits"):
            protection_step(self.cycle, "short")
        self.assertFalse(self.cycle.worker.rx.short_check.is_set())
        self.assertEqual(self.cycle.worker.rx.short_until, 0)
        self.controller.request_release.assert_called()

    def test_release_reserves_readback_time_and_rejects_too_short_window(self):
        cycle = self.direct_cycle()
        with cycle.load.aft_driver.phase("short", self.r, cycle.stop) as phase:
            phase.read_time = .35
            self.assertAlmostEqual(phase.release_delay(3), 2.6)
            with self.assertRaisesRegex(CycleAbort, "too brief"):
                phase.release_delay(.5)

    def test_delayed_cv_readback_cannot_pass(self):
        from dataclasses import replace
        self.samples[8] = replace(self.samples[8], t=8.1)
        with self.assertRaisesRegex(CycleAbort, "Short duration exceeded"):
            protection_step(self.cycle, "short")
        self.assertEqual(self.cycle.out.station["protection"]["short"]["status"], "FAIL")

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
