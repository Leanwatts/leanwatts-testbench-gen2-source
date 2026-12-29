"""Standard ATF (non-CAN) engine tests. Fakes only; no serial port is ever opened."""
import unittest
import zipfile
from pathlib import Path

from leanwatts_can.pdi.standard import Profile, RUCHIRA, StandardInspection, StandardRecipe
from leanwatts_can.tests.test_pdi_support import OEM, Bench, PdiTestCase
import tempfile


class StandardBench(Bench):
    def make_service(self):
        return StandardInspection(self.tmp / "standard_atf", load_factory=self._load, eic_factory=self._eic,
                                  clock=self.clock.now, sleep=self.clock.sleep, tool_version="test",
                                  port_lister=lambda: [])


class StandardAtfTests(PdiTestCase):
    def go(self, **kw):
        load = dict(ocv_v=71.5, cutoff_v=71.5, i_cv53=20.0, i_cv55=20.0)
        load.update(kw)
        b = StandardBench(tempfile.mkdtemp(dir=self.tmpdir.name), **load)
        self.addCleanup(b.svc.close)
        s = b.session()
        return b, s, b.run(s, serial="", oem=OEM)

    def test_a_good_unit_passes_at_63_and_66_volts_and_ends_with_the_load_off(self):
        b, s, r = self.go()
        self.assertEqual(r.result, "PASS", r.reasons)
        self.assertTrue(r.shutdown_verified)
        self.assertAlmostEqual(r.measurements["v53"]["v"], 63.0, 3)
        self.assertAlmostEqual(r.measurements["v55"]["v"], 66.0, 3)
        self.assertAlmostEqual(r.measurements["cutoff_v"], 71.5, 3)
        self.assertEqual(b.loads[0].commands[-1], "shutdown")

    def test_open_circuit_voltage_outside_the_window_never_turns_the_load_on(self):
        for volts in (71.0, 71.95):
            with self.subTest(volts=volts):
                b, s, r = self.go(ocv_v=volts)
                self.assertNotEqual(r.result, "PASS")
                self.assertFalse([x for x in b.svc.store.readings(r.attempt_id) if x["on"]])
                self.assertFalse(b.loads[0].input_on)

    def test_low_peak_current_and_cutoff_outside_the_window_do_not_pass(self):
        for change in (dict(i_cv53=18.5, i_cv55=18.5), dict(cutoff_v=71.0), dict(cutoff_v=71.95)):
            with self.subTest(change=change):
                b, s, r = self.go(**change)
                self.assertNotEqual(r.result, "PASS")
                self.assertFalse(b.loads[0].input_on)

    def test_current_above_the_maximum_stops_the_test_with_the_load_off(self):
        b, s, r = self.go(i_cv53=21.5, i_cv55=21.5)
        self.assertNotEqual(r.result, "PASS")
        self.assertFalse(b.loads[0].input_on)

    def test_a_simulated_run_is_never_a_pass(self):
        b = StandardBench(tempfile.mkdtemp(dir=self.tmpdir.name), real=False, ocv_v=71.5, cutoff_v=71.5, i_cv53=20.0, i_cv55=20.0)
        self.addCleanup(b.svc.close)
        self.assertNotEqual(b.run(b.session(), serial="", oem=OEM).result, "PASS")

    def test_the_excel_report_holds_the_unit_and_its_model(self):
        b, s, r = self.go()
        dest = Path(self.tmpdir.name) / "atf.xlsx"
        b.svc.export_summary(s.id, dest)
        with zipfile.ZipFile(dest) as book:
            sheet = book.read("xl/worksheets/sheet1.xml").decode("utf-8")
        for text in (OEM, RUCHIRA, "PASS"):
            self.assertIn(text, sheet)

    def test_recipe_limits_are_checked(self):
        good = StandardRecipe().to_dict()
        self.assertEqual(StandardRecipe.from_dict(good), StandardRecipe())
        for change in (dict(ceiling=73), dict(max_a=22), dict(cv1=66), dict(low=71.9), dict(rated=18),
                       dict(model="../x"), dict(nominal=48), dict(recipe="other")):
            with self.subTest(change=change), self.assertRaises(ValueError):
                StandardRecipe.from_dict(dict(good, **change))

    def test_a_new_model_has_its_own_recipe_and_ruchira_is_unchanged(self):
        root = Path(self.tmpdir.name) / "models"
        made = Profile(root, RUCHIRA).create("Second 60-18", dict(rated=18, peak_min=17))
        self.assertEqual(Profile(root, "Second 60-18").recipe(), made)
        self.assertEqual(Profile(root, RUCHIRA).recipe(), StandardRecipe())
        self.assertEqual(Profile.models(root), [RUCHIRA, "Second 60-18"])
        with self.assertRaises(ValueError):
            Profile(root, RUCHIRA).create("second 60-18", {})


if __name__ == "__main__":
    unittest.main()
