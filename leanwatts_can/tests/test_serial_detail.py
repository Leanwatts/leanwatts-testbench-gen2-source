"""Per-serial detail data and the suggestion rule table. Fakes only; no port, no network."""
import re
import unittest

from leanwatts_can import serial_detail as sd
from test_pdi_support import OEM, SERIAL, PdiTestCase


def attempt(result="FAIL", reasons=(), warnings=(), **extra):
    base = {"id": "A1", "attempt_no": 1, "result": result, "reasons": list(reasons), "warnings": list(warnings),
            "measurements": {}, "details": {}, "recipe": {"peak_min": 24.0, "low": 56.8, "high": 57.2}, "status": "done"}
    base.update(extra)
    return base


class RealReasonTexts(unittest.TestCase):
    """Every reason text the code can produce (read from pdi/grading.py, cycle.py, station.py, variant.py, service.py)."""
    REASONS = [
        "Cycle did not complete", "No valid open-circuit voltage", "No stable loaded taper step",
        "Zero current endpoint not confirmed", "No cutoff voltage", "No peak current",
        "Load OFF not verified; check the station", "Local control not verified",
        "Peak current 23.100 A is not above 24 A", "Cutoff 57.400 V is outside 56.8 to 57.2 V",
        "Simulation run with fake instruments; not a result", "No load commands were sent",
        "Interrupted: the application closed during this attempt. Verify the load is OFF and retest.",
        "Stopped by the operator", "Time limit reached", "Stopped by the operator at the charger prompt",
        "Load communication: timeout", "Analyzer communication: no reply", "Instrument communication: x",
        "Instrument error: could not open COM4", "Unexpected error: ValueError: x",
        "OCV requires input OFF and less than 0.05 A", "OCV: protection fault on the load", "OCV outside test window",
        "OCV did not stabilize in 120 s; no load applied", "OCV mode or setpoint changed",
        "Before ON: protection fault on the load", "Check voltage, mode and remote state",
        "OCV changed before input ON; retest", "Load did not turn ON", "Input ON: protection or regulation fault",
        "Mode or target changed", "Startup outside test window: 40.00 V / 0.00 A",
        "Check AC voltage, frequency or sample timing", "CV 53 V: protection fault · 53.000 V / 24.000 A",
        "CC 1.5 A: UNREG not cleared after 60 s · 55.000 V / 1.500 A", "Mode, input or setting changed",
        "Reading outside test window", "Output lost without a valid taper baseline",
        "CC outside regulation window: 55.000 V / 1.700 A", "CC mode, input or target changed", "CC: protection fault",
        "CC 1.5 A persistent UNREG; cutoff unconfirmed", "55 V transition timed out",
        "Transition: protection fault", "55 V setup changed", "Transition outside range: 50.000 V / 3.000 A",
        "55 V did not settle: 54.100 V", "Invalid loaded taper window", "Transition OFF unverified",
        "Load identity not confirmed", "Start with load input OFF", "Status: protection fault on the load",
        "Keep the charger OFF until the voltage falls below 5 V", "Remote control already active",
        "Insufficient configured load limits", "Setup mismatch", "Charger voltage present before prompt",
        "Low voltage during CV", "No stable current at 53 V in 120 s; peak 12.00 A",
        "No stable current at 55 V in 120 s; peak 12.00 A", "No independent cutoff observed before 0 A",
        "Output lost before a valid taper baseline", "CC 0.8 A did not settle in 20 s", "Missing taper voltage",
        "Zero unconfirmed", "Check charger stop, load OFF and local control", "CAN identity unverified",
        "Point 1 outside current limits", "Point 2 outside current limits", "CAN receive data lost or backlogged",
        "CAN bus error", "Conflicting controller or invalid charger frame", "CAN fault or charger outside approved limits",
        "Firmware mismatch", "Incomplete serial sequence", "Serial blank or invalid. Programming disabled.",
        "OEM serial mismatch", "CAN messages expired", "Charger CAN messages expired", "Station watchdog timeout",
        "Waiting for IDs, stopped status, firmware and OEM serial timed out", "Load outside station limits",
        "Charger did not acknowledge charge", "No active charger status received", "CAN stop unverified",
    ]
    def test_every_real_reason_gets_a_specific_rule(self):
        for text in self.REASONS:
            if text in ("Simulation run with fake instruments; not a result",):
                continue
            with self.subTest(text):
                rule = sd.rule_for(text)
                self.assertIsNotNone(rule, f"no rule for: {text}")

    def test_unknown_text_falls_back_to_the_generic_hint(self):
        for result in ("FAIL", "REVIEW"):
            hints = sd.suggestions_for(attempt(result, ["Something no rule knows"]))
            self.assertEqual(hints[0]["rule"], f"generic_{result.lower()}")
            self.assertEqual(hints[0]["matched"], "Something no rule knows")

    def test_no_rule_fires_on_a_pass(self):
        passing = attempt("PASS", ["Zero with positive demand at 0.3 A"], ["Efficiency 80.0% is below the 90% warning level"])
        self.assertEqual(sd.suggestions_for(passing), [])
        self.assertEqual(sd.suggestions_for(attempt("PASS", ["Peak current 1 A is not above 24 A"])), [])

    def test_endpoint_events_are_not_problems(self):
        hints = sd.suggestions_for(attempt("FAIL", ["Zero with positive demand at 0.3 A", "Cutoff 57.400 V is outside 56.8 to 57.2 V"]))
        self.assertEqual([h["rule"] for h in hints if "rule" in h], ["cutoff_out"])

    def test_every_hint_is_worded_as_a_suggestion_with_causes_and_steps(self):
        for rule in sd.RULES + sd.WARNING_RULES + tuple(sd.GENERIC.values()):
            self.assertTrue(rule.title and rule.meaning and rule.causes and rule.steps, rule.key)
            text = " ".join(rule.steps + rule.causes).lower()
            self.assertNotIn("is the cause", text)
        keys = [r.key for r in sd.RULES + sd.WARNING_RULES]
        self.assertEqual(len(keys), len(set(keys)))

    def test_warnings_have_rules(self):
        for text in ("Efficiency 85.0% is below the 90% warning level", "AC readings inconsistent; efficiency not validated",
                     "Recipe pass limits differ from the AKASA spec (peak above 20 A, cutoff 56 to 58 V)"):
            self.assertIsNotNone(sd.rule_for(text, warning=True), text)
        hints = sd.suggestions_for(attempt("FAIL", ["Zero unconfirmed"], ["AC readings inconsistent; efficiency not validated"]))
        self.assertIn("ac_inconsistent", [h.get("rule") for h in hints])

    def test_simulation_is_never_a_result(self):
        hints = sd.suggestions_for(attempt("SIMULATION", ["Simulation run with fake instruments; not a result"]))
        self.assertEqual(hints[0]["rule"], "simulation")

    def test_review_without_reasons_still_says_something(self):
        self.assertEqual(sd.suggestions_for(attempt("REVIEW", []))[0]["rule"], "generic_review")


class DataHints(unittest.TestCase):
    def test_cutoff_just_outside_the_window(self):
        a = attempt("FAIL", ["Cutoff 57.250 V is outside 56.8 to 57.2 V"], measurements={"cutoff_v": 57.25})
        titles = [h["title"] for h in sd.suggestions_for(a)]
        self.assertIn("Cutoff is only just outside the window", titles)
        far = attempt("FAIL", ["Cutoff 58.000 V is outside 56.8 to 57.2 V"], measurements={"cutoff_v": 58.0})
        self.assertNotIn("Cutoff is only just outside the window", [h["title"] for h in sd.suggestions_for(far)])

    def test_very_low_peak_current(self):
        a = attempt("FAIL", ["Peak current 5.000 A is not above 24 A"], measurements={"peak_a": 5.0})
        self.assertIn("Peak current is very low", [h["title"] for h in sd.suggestions_for(a)])
        near = attempt("FAIL", ["Peak current 23.800 A is not above 24 A"], measurements={"peak_a": 23.8})
        self.assertIn("Peak current is just under the minimum", [h["title"] for h in sd.suggestions_for(near)])

    def test_same_reason_on_consecutive_attempts(self):
        r = "No stable current at 55 V in 120 s; peak 12.00 A"
        prev = [attempt("REVIEW", ["No stable current at 55 V in 120 s; peak 11.00 A"], attempt_no=1)]
        hints = sd.suggestions_for(attempt("REVIEW", [r], attempt_no=2), prev)
        self.assertTrue(any("same problem happened 2 attempts in a row" in h["title"] for h in hints))
        other = [attempt("REVIEW", ["Load did not turn ON"])]
        hints = sd.suggestions_for(attempt("REVIEW", [r]), other)
        self.assertFalse(any("in a row" in h["title"] for h in hints))
        passed = [attempt("PASS", [])]
        self.assertFalse(any("in a row" in h["title"] for h in sd.suggestions_for(attempt("REVIEW", [r]), passed)))


class ReadingTable(unittest.TestCase):
    def test_stage_boundaries(self):
        rows = [{"step": "Initial", "at": "2026-12-15T10:00:00.000Z", "v": 0.1, "i": 0, "flags": 0},
                {"step": "OCV (load OFF)", "at": "2026-12-15T10:00:01.000Z", "v": 57.3, "i": 0, "flags": 0, "ocv_accepted": True},
                {"step": "Before ON", "v": 57.3, "i": 0, "flags": 0},
                {"step": "53 V start", "v": 53, "i": 20, "flags": 0},
                {"step": "CV 53 V", "v": 53, "i": 24.6, "flags": 0, "stable": True, "ac": 230, "amps": 7, "input": 1500, "pf": 0.99},
                {"step": "53 to 55 V transition", "v": 54, "i": 24, "flags": 32},
                {"step": "CV 55 V", "v": 55, "i": 24.5, "flags": 0},
                {"step": "CC 1.5 A", "v": 57.1, "i": 1.5, "flags": 0}]
        items = sd.reading_table(rows)
        self.assertEqual([i["title"] for i in items if i["kind"] == "stage"],
                         ["Setup", "Open-circuit voltage", "53 V point", "55 V point", "Cutoff (current taper)"])
        first_row = [i for i in items if i["kind"] == "row"][1]
        self.assertEqual(first_row["cells"][0], "10:00:01")
        self.assertIn("accepted OCV", first_row["cells"][-1])
        flagged = [i for i in items if i["kind"] == "row" and i["flag"]]
        self.assertEqual(flagged[0]["flag"], "UNREG")
        self.assertEqual(len(sd.READING_HEADERS), len(first_row["cells"]))

    def test_missing_values_are_blank_not_errors(self):
        items = sd.reading_table([{"step": "CV 53 V"}, {"v": float("nan")}])
        self.assertEqual(len([i for i in items if i["kind"] == "row"]), 2)


class FromRealStore(PdiTestCase):
    def setUp(self):
        super().setUp()
        self.b = self.bench()

    def test_pass_serial(self):
        sess = self.b.session()
        res = self.b.run(sess)
        self.assertEqual(res.result, "PASS")
        d = sess._svc.serial_history(sess.id, OEM)
        self.assertEqual((d["attempt_count"], d["result"], d["banner"]), (1, "PASS", "PASSED"))
        self.assertEqual(d["work_order"], "WO-S00479-1")
        self.assertIn("Test Operator", d["operator"])
        a = d["attempts"][0]
        self.assertGreater(len(a["readings"]), 10)
        self.assertTrue(any(i["kind"] == "stage" for i in a["reading_items"]))
        labels = dict(a["key_values"])
        self.assertNotEqual(labels["Open-circuit voltage"], "not measured")
        self.assertNotEqual(labels["Cutoff voltage"], "not measured")
        self.assertEqual(a["suggestions"], [])
        self.assertTrue(a["events"][0].endswith("(attempt 1)"))
        self.assertEqual(sd.report_context(d, a), {"work_order": "WO-S00479-1", "serial": OEM, "session_id": sess.id, "attempt_id": a["id"]})

    def test_matches_akasa_or_oem_and_only_that_serial(self):
        sess = self.b.session()
        self.b.run(sess)
        self.b.run(sess, serial="25A712260002SB50AL", oem="WO-S00479-1-002")
        svc = sess._svc
        self.assertEqual(svc.serial_history(sess.id, SERIAL)["attempt_count"], 1)
        d = svc.serial_history(sess.id, "wo-s00479-1-002")
        self.assertEqual((d["attempt_count"], d["oem"]), (1, "WO-S00479-1-002"))

    def test_serial_with_several_attempts_fail_then_review_then_pass(self):
        sess = self.b.session()
        self.b.load_kw["cutoff_v"] = 57.6
        self.assertEqual(self.b.run(sess).result, "FAIL")
        self.b.load_kw["collapse_a"] = None
        self.b.load_kw["cutoff_v"] = 57.1
        r2 = self.b.run(sess, confirm=True)
        self.assertEqual(r2.result, "REVIEW")
        del self.b.load_kw["collapse_a"]
        self.assertEqual(self.b.run(sess, confirm=True).result, "PASS")
        d = sess._svc.serial_history(sess.id, OEM)
        self.assertEqual([a["result"] for a in d["attempts"]], ["FAIL", "REVIEW", "PASS"])
        self.assertEqual([a["no"] for a in d["attempts"]], [1, 2, 3])
        self.assertEqual(d["banner"], "PASSED")
        self.assertEqual(d["attempt_count"], 3)
        fail, review, ok = d["attempts"]
        self.assertTrue(fail["suggestions"] and all(s["source"] in ("reason", "data", "warning") for s in fail["suggestions"]))
        self.assertIn("cutoff_out", [s.get("rule") for s in fail["suggestions"]])
        self.assertTrue(review["suggestions"])
        self.assertEqual(ok["suggestions"], [])
        self.assertTrue(review["retest"])
        self.assertEqual(review["previous_result"], "FAIL")

    def test_review_reasons_map_to_rules(self):
        sess = self.b.session()
        self.b.load_kw["shutdown_fails"] = True
        r = self.b.run(sess)
        self.assertEqual(r.result, "REVIEW")
        d = sess._svc.serial_history(sess.id, OEM)
        for reason in d["attempts"][0]["reasons"]:
            self.assertTrue(sd.is_info_reason(reason) or sd.rule_for(reason), reason)

    def test_serial_with_no_attempts(self):
        sess = self.b.session()
        self.b.run(sess)
        d = sess._svc.serial_history(sess.id, "WO-S00479-1-077")
        self.assertEqual((d["attempt_count"], d["attempts"], d["result"]), (0, [], ""))
        self.assertEqual(d["banner"], "NO TEST YET")
        self.assertIn("No test has been recorded", sd.copy_text(d))

    def test_individual_mode_and_earlier_session(self):
        sess = self.b.session(mode="individual", work_order=None, first=None, last=None, worklist=None)
        self.b.run(sess)
        sess.end()
        d = sess._svc.serial_history(sess.id, OEM)   # an ended (earlier) session
        self.assertEqual((d["mode"], d["attempt_count"], d["work_order"]), ("individual", 1, ""))
        self.assertIn("individual test", sd.copy_text(d))

    def test_copy_text_has_the_main_parts(self):
        sess = self.b.session()
        self.b.load_kw["cutoff_v"] = 57.6
        self.b.run(sess)
        d = sess._svc.serial_history(sess.id, OEM)
        text = sd.copy_text(d)
        for part in ("WO-S00479-1", "FAILED", "Cutoff", "Log:", "Suggestions:", sd.FOOTER, "Attempts:"):
            self.assertIn(part, text)

    def test_detail_from_rows_fallback(self):
        sess = self.b.session()
        self.b.run(sess)
        d = sd.detail_from_rows(sess, sess.rows(), OEM)
        self.assertEqual((d["attempt_count"], d["result"]), (1, "PASS"))


if __name__ == "__main__":
    unittest.main()
