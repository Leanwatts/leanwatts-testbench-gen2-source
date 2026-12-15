"""Regression tests for the independent review of release 1.2.0."""
import unittest

from leanwatts_can import operator_signin
from leanwatts_can.dashboard_client import DashboardError
from leanwatts_can.pdi import grading
from leanwatts_can.pdi.cycle import CycleOutcome
from leanwatts_can.pdi.recipe import Recipe
from leanwatts_can.pdi.summary import summarise


def _grade(recipe):
    return grading.grade(recipe=recipe, completed=True, shutdown_verified=True, ocv_v=57.0, cutoff_v=57.0,
                         peak_a=25.0, last_stable_a=1.0, endpoint_confirmed=True)


class ReviewFixes(unittest.TestCase):
    def test_widened_recipe_limits_are_flagged_on_the_verdict(self):
        self.assertFalse(any("differ from the AKASA spec" in w for w in _grade(Recipe()).warnings))
        wide = Recipe(peak_min=1.0, low=55.0, high=59.0)
        self.assertTrue(any("differ from the AKASA spec" in w for w in _grade(wide).warnings))

    def test_peak_current_is_rounded_like_the_grader(self):
        rows = [{"on": 1, "flags": 0, "i": 24.0004, "power": 1.0, "step": "CV 53 V", "stable": True}]
        measurements, _ = summarise(rows, CycleOutcome(), False)
        self.assertEqual(measurements["peak_a"], 24.0)

    def test_only_an_unreachable_dashboard_falls_back_to_local_accounts(self):
        class Client:
            def __init__(self, kind): self.kind = kind
            def operator_sign_in(self, *_): raise DashboardError(self.kind, 404, "Not found")

        class Accounts:
            def authenticate(self, *_): return {"id": "LW-1", "name": "Local"}

        with self.assertRaises(ValueError):
            operator_signin.sign_in_with_password(lambda: Client("not_found"), Accounts(), "LW-1", "pw")
        result = operator_signin.sign_in_with_password(lambda: Client("network"), Accounts(), "LW-1", "pw")
        self.assertTrue(result.offline)


if __name__ == "__main__":
    unittest.main()
