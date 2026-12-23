"""BAXY recipe and online checkpoints using synthetic observations only."""
from contextlib import contextmanager
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock

from leanwatts_can.pdi.aft import plan, point_result, protection_step
from leanwatts_can.pdi.baxy_report import render, verdict
from leanwatts_can.pdi.cycle import CycleAbort
from leanwatts_can.pdi.station import StationCycle
from leanwatts_can.pdi.variant import CanInspection, CanRecipe
from leanwatts_can.tests.test_pdi_protection import S, rated, cv


class Phase(list):
    restored = True

    def release_armed(self, duration):
        return duration <= 3

    def start_short(self, deadline):
        self.started = True
        return True

    def request_release(self):
        self.released = True


class FakeDriver:
    independent_release = True
    restored = True

    def ready(self, key, recipe):
        return True

    @contextmanager
    def phase(self, key, recipe, stop):
        rows = {
            "short": rated() + [S(5, .01, 0, 58.4, 55, 53, True), S(5.5, 0, 0, 58.4, 55, 53)] + rated(6.5),
            "clamp": rated(request=60),
            "voltage": [S(0, 57, 5, 58.4, 5, 57)] + cv(1, 60, 0, 0, True),
            "cutoff": cv(0, 58.3, 58.31, 2) + cv(5, 58.4, 58.39, 1) + cv(10, 58.5, 0, 0, True),
        }
        phase = Phase(rows[key])
        phase.restored = self.restored
        yield phase


class AftTests(TestCase):
    def setUp(self):
        self.r = CanRecipe.parse(CanInspection.operating_preset)
        self.driver = FakeDriver()
        self.cycle = SimpleNamespace(r=self.r, out=SimpleNamespace(station={}), guard=Mock(), aft=Mock(),
                                     stop=Mock(), load=SimpleNamespace(aft_driver=self.driver))

    def test_migration_and_separate_ranges(self):
        self.assertEqual(self.r.bounds(1), (52, 54, 53, 56))
        self.assertEqual(self.r.bounds(2), (56, 58, 48, 52))
        data = dict(self.r.to_dict(), v1_min=52.8, a2_max=50.2, v2_max=57.6, a1_min=54.2)
        r = CanRecipe.parse(data)
        self.assertEqual(r.to_dict(), data)
        for n, v, a, state in [(1, 52.8, 54.2, "PASS"), (1, 52.7, 55, "FAIL"),
                               (2, 57.6, 50.2, "PASS"), (2, 57, 50.3, "FAIL")]:
            self.assertEqual(point_result(r, n, [dict(v=v, i=a)]*5)[0], state)
        html = render({}, [dict(recipe=data)], {})
        self.assertIn("52.8–54 V, 54.2–56 A", html)
        self.assertIn("56–57.6 V, 48–50.2 A", html)
        for invalid in (dict(a1_max=54.9), dict(v2_min=57.1), dict(short_s=3.1), dict(trip_v=59.1),
                        dict(a2_max=56.1), dict(clamp_max=55.1), dict(cutoff_high=58.3, cutoff_low=58.4)):
            with self.assertRaises(ValueError):
                CanRecipe.parse({**data, **invalid})

    def test_short_recipe_migration_bounds_and_independent_cutoff(self):
        legacy = dict(self.r.to_dict(), zero_a=.23)
        del legacy["short_zero_a"], legacy["short_can_s"]
        migrated = CanRecipe.parse(legacy)
        self.assertEqual((migrated.short_zero_a, migrated.short_can_s), (.23, 5))
        for gap, threshold in ((1.5, .01), (3.2, .59), (5, 1)):
            data = dict(legacy, short_zero_a=threshold, short_can_s=gap)
            self.assertEqual(CanRecipe.parse(data).to_dict(), data)
        for change in (dict(short_can_s=1.4), dict(short_can_s=5.1), dict(short_can_s=2.01),
                       dict(short_zero_a=1.01), dict(short_zero_a=0), dict(zero_a=1)):
            with self.assertRaises(ValueError):
                CanRecipe.parse({**legacy, **change})

    def test_protection_switches_are_independent_and_do_not_contact_driver(self):
        from leanwatts_can.pdi.aft import PROTECTIONS
        from leanwatts_can.pdi.protection import report_values
        for key in PROTECTIONS:
            field = "run_" + key
            self.assertIs(self.r.to_dict()[field], True)
            for bad in ("false", 0, None):
                with self.assertRaises(ValueError):
                    CanRecipe.parse({field: bad})
            self.cycle.r = CanRecipe.parse({**self.r.to_dict(), field: False})
            self.assertEqual(CanRecipe.parse(self.cycle.r.to_dict()), self.cycle.r)
            self.cycle.load.aft_driver = Mock()
            protection_step(self.cycle, key)
            self.assertFalse(self.cycle.load.aft_driver.mock_calls)
            self.cycle.aft.assert_called_with(key, "SKIPPED", "Disabled in recipe")
            self.cycle.load.aft_driver = self.driver
            for other in PROTECTIONS:
                if other != key:
                    protection_step(self.cycle, other)
                    self.assertEqual(self.cycle.out.station["protection"][other]["status"], "PASS")
            self.assertIn("SKIPPED", report_values(self.cycle.out.station["protection"]))
            self.assertEqual(verdict(dict(result="PASS", details=self.cycle.out.station)), "INCOMPLETE")

    def test_all_checkpoints_with_simulated_station_driver(self):
        keys = [k for k, _, _ in plan(self.r)]
        self.assertEqual(keys[4:11], ["point1", "short", "clamp", "point2", "unload", "voltage", "cutoff"])
        for key in ("short", "clamp", "voltage", "cutoff"):
            protection_step(self.cycle, key)
            self.assertEqual(self.cycle.out.station["protection"][key]["status"], "PASS")
        result = dict(result="PASS", details=self.cycle.out.station)
        self.assertEqual(verdict(result), "PASS")
        self.assertEqual(verdict(dict(result, simulation=True)), "SIMULATION")

    def test_voltage_shutdown_needs_active_baseline_and_five_zero_readings(self):
        from leanwatts_can.pdi.protection import voltage_limit, Limits
        def evaluate(rows):
            return voltage_limit(rows, Limits.from_recipe(self.r), require_shutdown=True)["status"]
        base = [S(0, 57, 5, 58.4, 5, 57)]
        off = cv(1, 60, 0, 0, True)
        self.assertEqual(evaluate(off), "REVIEW")
        self.assertEqual(evaluate(base + off[:4]), "REVIEW")
        self.assertEqual(evaluate(base + cv(1, 60, 58.4, 0)), "FAIL")
        self.assertEqual(evaluate(base + off), "PASS")

    def test_pc_timer_with_stalled_readback(self):
        from threading import Event
        from leanwatts_can.pdi.aft import short_samples
        phase = Phase(rated() + [S(5, .01, 0, 58.4, 55, 53, True)])
        released = Event()
        phase.request_release = released.set
        recipe = CanRecipe.parse(dict(self.r.to_dict(), short_s=.1))
        with short_samples(phase, recipe, Mock()) as source:
            for _ in range(6):
                next(source)
            self.assertTrue(phase.started)
            self.assertTrue(released.wait(1))

    def test_abort_requests_release_and_missing_interlock_prevents_start(self):
        from leanwatts_can.pdi.aft import short_samples
        phase = Phase(rated() + [S(5, .01, 0, 58.4, 55, 53, True)])
        phase.release_armed = Mock(return_value=False)
        with self.assertRaisesRegex(CycleAbort, "not armed"):
            with short_samples(phase, self.r, Mock()) as source:
                list(source)
        self.assertFalse(hasattr(phase, "started"))
        phase.release_armed.return_value = True
        with self.assertRaisesRegex(CycleAbort, "operator"):
            with short_samples(phase, self.r, Mock()) as source:
                for _ in range(6):
                    next(source)
                raise CycleAbort("operator stop")
        self.assertTrue(phase.released)

    def test_release_and_restoration_required(self):
        self.driver.independent_release = False
        protection_step(self.cycle, "short")
        self.assertEqual(self.cycle.out.station["protection"]["short"]["status"], "BLOCKED")
        self.driver.restored = False
        with self.assertRaisesRegex(CycleAbort, "recovery unverified"):
            protection_step(self.cycle, "clamp")
        self.assertEqual(verdict(dict(result="PASS", details=self.cycle.out.station)), "INCOMPLETE")

    def test_no_driver_never_satisfies_protection(self):
        self.cycle.load = object()
        for key in ("short", "clamp", "voltage", "cutoff"):
            protection_step(self.cycle, key)
            self.assertEqual(self.cycle.out.station["protection"][key]["status"], "BLOCKED")
        self.assertEqual(verdict(dict(result="PASS", details=self.cycle.out.station)), "INCOMPLETE")

    def test_display_precedes_eic_and_persistence(self):
        from leanwatts_can.pdi.load import LoadSample
        events = []
        c = object.__new__(StationCycle)
        c.guard = Mock()
        c.r, c.max_a = self.r, 56
        c.clock = lambda: 5.22
        c.out = SimpleNamespace(station={}, rows=[])
        c.load = Mock()
        c.load.read.return_value = LoadSample(5, 53, 55, True, "CV", 0, 53, remote=True)
        c.on_dc = lambda v, a: events.append(("dc", v, a))
        c._pair_eic = lambda row: events.append("eic")
        c.on_reading = lambda row: events.append("stored")
        c.take(True, 53)
        self.assertEqual(events, [("dc", 53, 55), "eic", "stored"])
        self.assertEqual(len(c.out.rows), 1)
        self.assertAlmostEqual(c.point_delay({"t": 5}, 1.01), .79)
        self.assertEqual(c.point_delay({"t": 3}, 1.01), .05)
