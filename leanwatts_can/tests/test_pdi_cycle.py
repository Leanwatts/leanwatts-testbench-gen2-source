import threading
import unittest

from leanwatts_can.pdi.load import Fault, FakeLoad
from leanwatts_can.pdi.recipe import validate
from leanwatts_can.tests.test_pdi_support import OEM, SERIAL, PdiTestCase


class CycleTests(PdiTestCase):
    def go(self, **kw):
        eic_kw = kw.pop("eic_kw", {})
        b = self.bench(**kw)
        b.eic_kw = eic_kw
        s = b.session()
        r = b.run(s)
        return b, s, r

    # -- the normal run
    def test_normal_run_passes_with_all_measurements(self):
        b, s, r = self.go()
        self.assertEqual(r.result, "PASS", r.reasons)
        self.assertTrue(r.shutdown_verified)
        self.assertFalse(r.simulation)
        m = r.measurements
        self.assertAlmostEqual(m["ocv_v"], 57.3, 3)
        self.assertAlmostEqual(m["cutoff_v"], 57.1, 3)
        self.assertAlmostEqual(m["v53"]["v"], 53.0, 3)
        self.assertAlmostEqual(m["v55"]["a"], 24.5, 3)
        self.assertAlmostEqual(m["peak_a"], 24.6, 3)
        self.assertAlmostEqual(m["max_power_w"], 57.1 * 24.6, 2)
        self.assertFalse(m["efficiency_validated"])
        self.assertEqual(b.loads[0].commands[-1], "shutdown")
        self.assertTrue(b.loads[0].closed and b.eics[0].closed)

    def test_the_accepted_ocv_is_announced_before_the_stage_is_done(self):
        """The screen shows the accepted open-circuit average, not the last live sample."""
        events = []
        b = self.bench()
        cb = b.callbacks(on_phase=lambda n, st: events.append(("phase", n, st)),
                         on_final=lambda stage, value: events.append(("final", stage, value)))
        s = b.session()
        r = b.run(s, cb=cb)
        finals = [e for e in events if e[0] == "final"]
        self.assertEqual([f[1] for f in finals], ["ocv"])
        self.assertAlmostEqual(finals[0][2], r.measurements["ocv_v"], 3)   # the same value the attempt records
        self.assertLess(events.index(finals[0]), events.index(("phase", "ocv", "done")))

    def test_a_failing_display_hook_does_not_stop_the_test(self):
        def boom(stage, value):
            raise RuntimeError("display problem")
        b = self.bench()
        s = b.session()
        r = b.run(s, cb=b.callbacks(on_final=boom))
        self.assertEqual(r.result, "PASS", r.reasons)

    def test_ocv_is_measured_with_the_load_off_and_load_turns_on_after(self):
        b, s, r = self.go()
        rows = b.svc.store.readings(r.attempt_id)
        ocv = [x for x in rows if x["step"].startswith("OCV")]
        self.assertGreaterEqual(len(ocv), 5)
        self.assertTrue(all(x["on"] == 0 and abs(x["i"]) < 0.05 for x in ocv))
        first_on = next(i for i, x in enumerate(rows) if x["on"] == 1)
        self.assertGreater(first_on, rows.index(ocv[-1]))
        cmds = b.loads[0].commands
        self.assertEqual(cmds[:3], ["remote", "configure CV 53", "on"])
        off = cmds.index("off")
        self.assertEqual(cmds[off:off + 3], ["off", "configure CC 1.5", "on"])

    def test_peak_current_boundaries_end_to_end(self):
        _, _, r = self.go(i_cv53=24.0, i_cv55=24.0)
        self.assertEqual(r.result, "FAIL")
        self.assertAlmostEqual(r.measurements["peak_a"], 24.0)
        _, _, r = self.go(i_cv53=24.001, i_cv55=24.001)
        self.assertEqual(r.result, "PASS", r.reasons)

    def test_cutoff_boundaries_end_to_end(self):
        for v, want in ((56.799, "FAIL"), (56.800, "PASS"), (57.200, "PASS"), (57.201, "FAIL")):
            _, _, r = self.go(cutoff_v=v)
            self.assertEqual(r.result, want, f"{v}: {r.reasons}")
            self.assertAlmostEqual(r.measurements["cutoff_v"], v, 3)

    def test_early_57_8_peak_then_57_1_cutoff(self):
        b, s, r = self.go(early_peak_v=57.8)
        self.assertEqual(r.result, "PASS", r.reasons)
        self.assertAlmostEqual(r.measurements["cutoff_v"], 57.1, 3)       # M = last stable loaded mean
        self.assertAlmostEqual(r.measurements["ocv_v"], 57.3, 3)          # L = independent startup OCV
        self.assertAlmostEqual(r.details["peak_taper_v"], 57.8, 3)        # diagnostic only
        csv_path = b.tmp / "full.csv"
        b.svc.export_full_csv(s.id, csv_path)
        text = csv_path.read_text(encoding="utf-8")
        self.assertIn("57.8", text)
        self.assertIn("Last stable loaded mean", text)

    # -- UNREG handling
    def test_transient_unreg_at_55v_is_excluded_and_cleared(self):
        _, _, r = self.go(faults=[Fault("unreg", "CV", 55, skip=1, count=1)])
        self.assertEqual(r.result, "PASS", r.reasons)

    def test_sustained_unreg_at_55v_stops_for_review(self):
        b, s, r = self.go(faults=[Fault("unreg", "CV", 55, skip=1, count=500)])
        self.assertEqual(r.result, "REVIEW")
        self.assertTrue(any("regulation" in x.lower() or "unreg" in x.lower() for x in r.reasons), r.reasons)
        self.assertTrue(r.shutdown_verified)

    def test_unreg_twice_at_same_cv_point_still_passes_once_it_clears(self):
        _, _, r = self.go(faults=[Fault("unreg", "CV", 55, skip=1, count=1), Fault("unreg", "CV", 55, skip=4, count=1)])
        self.assertEqual(r.result, "PASS", r.reasons)

    def test_long_unreg_while_the_charger_ramps_at_53v_is_waited_out(self):
        _, _, r = self.go(faults=[Fault("unreg", "CV", 53, skip=1, count=25)])
        self.assertEqual(r.result, "PASS", r.reasons)

    def test_unreg_that_never_clears_at_53v_stops_for_review_with_the_wait_in_the_reason(self):
        _, _, r = self.go(faults=[Fault("unreg", "CV", 53, skip=1, count=5000)])
        self.assertEqual(r.result, "REVIEW")
        self.assertTrue(any("UNREG" in x or "stable" in x.lower() for x in r.reasons), r.reasons)
        self.assertTrue(r.shutdown_verified)

    def test_transient_unreg_in_cc_taper_recovers(self):
        _, _, r = self.go(faults=[Fault("unreg", "CC", 1.0, skip=1, count=1)])
        self.assertEqual(r.result, "PASS", r.reasons)

    def test_sustained_unreg_in_cc_taper_is_review(self):
        _, _, r = self.go(faults=[Fault("unreg", "CC", 1.0, skip=1, count=500)])
        self.assertEqual(r.result, "REVIEW")
        self.assertTrue(any("UNREG" in x for x in r.reasons), r.reasons)

    def test_protection_fault_is_review(self):
        _, _, r = self.go(faults=[Fault("overcurrent", "CV", 53, skip=2, count=1)])
        self.assertEqual(r.result, "REVIEW")

    # -- zero handling
    def test_one_sample_zero_does_not_confirm_the_endpoint(self):
        b, s, r = self.go(faults=[Fault("zero", "CC", 1.0, skip=2, count=1)])
        self.assertEqual(r.result, "PASS", r.reasons)
        self.assertAlmostEqual(r.details["cutoff_set_a"], 0.5)  # real collapse, not the glitch at 1.0 A

    def test_commanded_zero_alone_is_review(self):
        _, _, r = self.go(collapse_a=None)
        self.assertEqual(r.result, "REVIEW")
        self.assertIsNone(r.measurements["cutoff_v"])
        self.assertTrue(any("independent cutoff" in x for x in r.reasons), r.reasons)

    def test_collapse_at_first_step_has_no_baseline(self):
        _, _, r = self.go(collapse_a=1.5)
        self.assertEqual(r.result, "REVIEW")

    # -- communication and shutdown
    def test_comm_loss_midway_is_review_and_off_is_requested(self):
        b, s, r = self.go(faults=[Fault("comm", "CC", 1.0, skip=1, count=1)])
        self.assertEqual(r.result, "REVIEW")
        self.assertTrue(any("communication" in x.lower() for x in r.reasons), r.reasons)
        self.assertEqual(b.loads[0].commands[-1], "shutdown")

    def test_eic_comm_loss_midway_is_review(self):
        b = self.bench()
        s = b.session()
        orig = b._eic

        def eic(port):
            e = orig(port)
            real = e.read

            def read():
                if e.reads > 20:
                    e.fail = True
                return real()
            e.read = read
            return e
        b.svc.eic_factory = eic
        r = b.run(s)
        self.assertEqual(r.result, "REVIEW")
        self.assertTrue(any("nalyzer" in x for x in r.reasons), r.reasons)

    def test_unverified_shutdown_becomes_review_even_if_measurements_are_good(self):
        b, s, r = self.go(off_fails_in_shutdown=True)
        self.assertEqual(r.result, "REVIEW")
        self.assertFalse(r.shutdown_verified)
        self.assertTrue(any("OFF not verified" in x for x in r.reasons), r.reasons)
        self.assertAlmostEqual(r.measurements["cutoff_v"] or 0, 0.0)  # cutoff withheld when the cycle is not complete

    def test_local_control_not_verified_is_review(self):
        _, _, r = self.go(local_fails=True)
        self.assertEqual(r.result, "REVIEW")

    # -- OCV
    def test_ocv_that_never_stabilises_times_out_without_applying_load(self):
        b, s, r = self.go(ocv_script=lambda t: 56.0 + 0.5 * (t % 2))
        self.assertEqual(r.result, "REVIEW")
        self.assertTrue(any("OCV did not stabilize" in x for x in r.reasons), r.reasons)
        self.assertNotIn("on", b.loads[0].commands)

    def test_ocv_waits_for_53v_then_stabilises(self):
        b, s, r = self.go(ocv_script=lambda t: 40.0 if t < 8 else 57.2)
        self.assertEqual(r.result, "PASS", r.reasons)
        self.assertAlmostEqual(r.measurements["ocv_v"], 57.2, 3)

    def test_missing_voltage_times_out(self):
        b, s, r = self.go(ocv_script=lambda t: 0.05)
        self.assertEqual(r.result, "REVIEW")
        self.assertNotIn("on", b.loads[0].commands)

    def test_recipe_ocv_samples_and_timeout_are_honoured(self):
        b = self.bench()
        b.svc.save_recipe({"count": 10, "timeout": 30})
        s = b.session()
        b.load_kw["ocv_script"] = lambda t: 57.0 + 0.01 * (t % 2)
        r = b.run(s)
        self.assertEqual(r.result, "PASS", r.reasons)
        ocv_accepted = [x for x in b.svc.store.readings(r.attempt_id) if x.get("ocv_accepted")]
        self.assertEqual(len(ocv_accepted), 10)

    # -- preflight and stop
    def test_preflight_blocks_with_no_load_commands(self):
        for kw in ({"charger_on": True}, {"input_on_at_start": True}, {"remote_at_start": True}, {"limits_ok": False},
                   {"signature": (1, 2)}):
            b, s, r = self.go(**kw)
            self.assertEqual(r.result, "REVIEW", kw)
            self.assertEqual(b.loads[0].commands, [], kw)
            self.assertTrue(any("No load commands" in x for x in r.reasons), r.reasons)

    def test_analyzer_must_answer_before_any_load_command(self):
        b, s, r = self.go(eic_kw={"fail": True})
        self.assertEqual(r.result, "REVIEW")
        self.assertEqual(b.loads[0].commands, [])

    def test_bad_ac_window_stops_the_run(self):
        _, _, r = self.go(eic_kw={"ac_v": 150.0})
        self.assertEqual(r.result, "REVIEW")

    def test_declining_the_charger_prompt_aborts_and_restores_local(self):
        b = self.bench()
        s = b.session()
        r = b.run(s, cb=b.callbacks(on_prompt=lambda k, t: False))
        self.assertEqual(r.result, "REVIEW")
        self.assertEqual(b.loads[0].commands[-1], "shutdown")
        self.assertNotIn("on", b.loads[0].commands)

    def test_stop_event_aborts_midway_with_verified_shutdown(self):
        b = self.bench()
        s = b.session()
        stop = threading.Event()
        n = [0]

        def reading(row):
            n[0] += 1
            if n[0] == 40:
                stop.set()
        r = b.run(s, stop=stop, cb=b.callbacks(on_reading=reading))
        self.assertEqual(r.result, "REVIEW")
        self.assertTrue(r.shutdown_verified)
        self.assertTrue(any("Stopped" in x for x in r.reasons), r.reasons)
        self.assertEqual(b.loads[0].commands[-1], "shutdown")

    def test_callbacks_receive_phases_and_readings(self):
        b = self.bench()
        s = b.session()
        phases, readings, logs = [], [], []
        b.run(s, cb=b.callbacks(on_phase=lambda n, st: phases.append((n, st)), on_reading=readings.append,
                                on_log=logs.append))
        names = [p for p, st in phases if st == "running"]
        self.assertEqual(names, ["ocv", "cv53", "cv55", "cutoff"])
        self.assertTrue(readings and logs)

    # -- efficiency / PF
    def test_low_efficiency_warns_without_failing(self):
        _, _, r = self.go(eic_kw={"efficiency": 0.80})
        self.assertEqual(r.result, "PASS")
        self.assertTrue(any("Efficiency" in w for w in r.warnings), r.warnings)

    def test_true_pf_uses_watts_and_rejects_bad_inputs(self):
        from leanwatts_can.pdi.summary import power_factor
        self.assertAlmostEqual(power_factor(230, 10, 2070), 0.9)
        self.assertIsNone(power_factor(230, 0, 100))
        self.assertIsNone(power_factor(230, 10, 2400))
        self.assertIsNone(power_factor(230, 10, None))

    def test_negative_register_gives_absolute_pf_and_no_sign_warning(self):
        _, _, r = self.go(eic_kw={"pf_sign": -1})
        self.assertEqual(r.result, "PASS")
        for point in ("v53", "v55"):
            self.assertAlmostEqual(r.measurements[point]["pf"], 0.99)
        self.assertFalse(any("power factor" in w for w in r.warnings), r.warnings)

    # -- simulation
    def test_fake_instruments_are_simulation_never_pass_never_sent(self):
        b = self.bench(real=False)
        s = b.session()
        r = b.run(s)
        self.assertEqual(r.result, "SIMULATION")
        self.assertTrue(r.simulation)
        self.assertIsNone(r.to_dashboard_payload())
        self.assertTrue(b.svc.list_sessions()[0]["simulation"])

    def test_individual_mode_has_no_dashboard_payload(self):
        b = self.bench()
        s = b.session(mode="individual", work_order=None, first=None, last=None)
        r = b.run(s, serial="", oem="OEM-1")
        self.assertEqual(r.result, "PASS")
        self.assertIsNone(r.to_dashboard_payload())

    def test_dashboard_payload_shape(self):
        b = self.bench()
        s = b.session()
        r = b.run(s)
        p = r.to_dashboard_payload()
        self.assertEqual(p["client_result_id"], r.attempt_id)
        self.assertEqual((p["work_order"], p["serial"], p["akasa_serial"], p["stage"], p["attempt"], p["result"]),
                         ("WO-S00479-1", OEM, SERIAL, "pdi", 1, "pass"))
        self.assertEqual(p["operator"], {"name": "Test Operator", "employee_id": "LW-131", "method": "password"})
        self.assertEqual(set(p["measurements"]), {"ocv_v", "v53", "v55", "cutoff_v", "peak_a", "max_power_w",
                                                  "efficiency_pct", "efficiency_validated"})
        self.assertEqual(set(p["measurements"]["v55"]), {"v", "a", "ac_v", "ac_a", "pf"})
        self.assertIs(p["measurements"]["efficiency_validated"], False)
        self.assertEqual(p["tool_version"], "test")
        self.assertNotIn("readings", p["report"])
        import json
        json.dumps(p, allow_nan=False)
        self.assertLess(len(json.dumps(p["report"])), 256 * 1024)

    def test_review_payload_is_review(self):
        b = self.bench(collapse_a=None)
        s = b.session()
        self.assertEqual(b.run(s).to_dashboard_payload()["result"], "review")


if __name__ == "__main__":
    unittest.main()
