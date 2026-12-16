import unittest

from leanwatts_can.pdi.grading import FAIL, PASS, REVIEW, SIMULATION, grade
from leanwatts_can.pdi.recipe import DEFAULTS, Recipe, validate


def g(**kw):
    base = dict(recipe=DEFAULTS, completed=True, shutdown_verified=True, local_verified=True, ocv_v=57.3, cutoff_v=57.1,
                peak_a=24.5, last_stable_a=0.6, endpoint_confirmed=True)
    base.update(kw)
    return grade(**base)


class RecipeTests(unittest.TestCase):
    def test_defaults_match_handover(self):
        r = DEFAULTS
        self.assertEqual((r.count, r.band, r.timeout, r.start, r.hold, r.limit), (5, 0.05, 120, 1.5, 5, 20))
        self.assertEqual((r.vband, r.iband, r.zero, r.peak_min, r.low, r.high, r.warning), (0.15, 0.04, 0.03, 24, 56.8, 57.2, 90))

    def test_taper_steps_by_tenths(self):
        s = DEFAULTS.taper_steps()
        self.assertEqual(s[0], 1.5)
        self.assertEqual(s[-1], 0.0)
        self.assertEqual(len(s), 16)
        self.assertTrue(all(abs((a - b) - 0.1) < 1e-9 for a, b in zip(s, s[1:])))

    def test_ranges_enforced(self):
        bad = [{"count": 2}, {"count": 11}, {"band": 0.005}, {"band": 0.21}, {"timeout": 25}, {"timeout": 245},
               {"start": 1.6}, {"start": 0.4}, {"hold": 3}, {"hold": 16}, {"limit": 9}, {"limit": 46}, {"vband": 0.01},
               {"iband": 0.06}, {"zero": 0.05}, {"peak_min": 25.5}, {"peak_min": 0.9}, {"low": 54}, {"high": 60},
               {"warning": 0}, {"warning": 101}, {"count": "x"}, {"count": True}, {"low": float("nan")}]
        for b in bad:
            with self.assertRaises(ValueError, msg=str(b)):
                validate(b)
        for ok in ({"count": 3}, {"count": 10}, {"timeout": 30}, {"timeout": 240}, {"peak_min": 25.4}, {"zero": 0.04}):
            validate(ok)

    def test_cross_rules(self):
        with self.assertRaises(ValueError) as e:
            validate({"low": 57.2, "high": 57.2})
        self.assertIn("below", str(e.exception))
        with self.assertRaises(ValueError) as e:
            validate({"hold": 10, "limit": 12})
        self.assertIn("3 s", str(e.exception))
        validate({"hold": 10, "limit": 13})

    def test_roundtrip_and_snapshot_independent(self):
        r = validate({"low": 56.9, "count": 6})
        self.assertEqual(Recipe.from_dict(r.to_dict()), r)
        snap = r.snapshot()
        r2 = validate({"low": 56.5})
        self.assertEqual(snap["low"], 56.9)
        self.assertNotEqual(r2.low, snap["low"])


class GradeBoundaryTests(unittest.TestCase):
    def test_peak_current_strict(self):
        self.assertEqual(g(peak_a=24.000).result, FAIL)
        self.assertEqual(g(peak_a=24.001).result, PASS)
        self.assertEqual(g(peak_a=23.9).result, FAIL)

    def test_cutoff_inclusive_limits(self):
        self.assertEqual(g(cutoff_v=56.799).result, FAIL)
        self.assertEqual(g(cutoff_v=56.800).result, PASS)
        self.assertEqual(g(cutoff_v=57.200).result, PASS)
        self.assertEqual(g(cutoff_v=57.201).result, FAIL)

    def test_limits_come_from_the_attempt_recipe(self):
        r = validate({"low": 56.9, "high": 57.0, "peak_min": 20})
        self.assertEqual(g(recipe=r, cutoff_v=57.1).result, FAIL)
        self.assertEqual(g(recipe=r, cutoff_v=56.95, peak_a=20.5).result, PASS)

    def test_incomplete_evidence_is_review(self):
        for kw in ({"completed": False}, {"ocv_v": None}, {"last_stable_a": 0}, {"endpoint_confirmed": False},
                   {"cutoff_v": None}, {"peak_a": None}, {"shutdown_verified": False}, {"local_verified": False}):
            v = g(**kw)
            self.assertEqual(v.result, REVIEW, kw)
            self.assertTrue(v.reasons)

    def test_simulation_never_passes(self):
        self.assertEqual(g(simulation=True).result, SIMULATION)

    def test_efficiency_warns_but_does_not_fail(self):
        v = g(efficiency_pct=85.0)
        self.assertEqual(v.result, PASS)
        self.assertTrue(any("Efficiency" in w for w in v.warnings))
        self.assertEqual(g(efficiency_pct=95.0).warnings, [])
        v = g(pf=-0.99, ac_consistent=False)
        self.assertEqual(v.result, PASS)
        self.assertEqual(len(v.warnings), 1)  # sign is ignored now: only the AC-consistency warning


if __name__ == "__main__":
    unittest.main()
