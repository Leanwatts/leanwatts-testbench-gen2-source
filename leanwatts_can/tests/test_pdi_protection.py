"""Only synthetic instrument observations. No test opens a driver."""
from dataclasses import replace
from unittest import TestCase
from leanwatts_can.pdi.protection import Observation as S, Limits, replay, report_values
from leanwatts_can.pdi.baxy_report import verdict, render

# Fixture parameters only, not production defaults.
LIMITS = Limits(.05, 1, 3, 58.5, (58.3, 58.5))


def rated(t=0, request=55, a=54.8):
    return [S(t+i,53,a,58.4,request,53) for i in range(5)]


def cv(t, setpoint, v, a, stop=False):
    return [S(t+i,v,a,60,5,setpoint,stopped=stop) for i in range(5)]


class QualificationTests(TestCase):
    def test_clamp(self):
        self.assertEqual(replay(clamp=rated(request=60))["clamp"]["status"], "PASS")
        self.assertEqual(replay(clamp=rated(request=60,a=55.5))["clamp"]["status"], "FAIL")
        self.assertEqual(replay(clamp=rated())["clamp"]["status"], "REVIEW")
        self.assertEqual(replay(clamp=rated(request=60,a=56.1))["clamp"]["status"], "REVIEW")

    def test_clamp_requires_continuous_output(self):
        rows = rated(t=1, request=60, a=55)
        self.assertEqual(replay(clamp=rows)["clamp"]["status"], "PASS")
        for change in (dict(stopped=True), dict(a=0), dict(v=0)):
            first = replace(rows[0], t=0, **change)
            result = replay(clamp=[first]+rows)["clamp"]
            self.assertEqual((result["status"], result["stayed_on"]), ("FAIL", "No"))

    def test_firmware_version_and_received_hex_are_distinct(self):
        a = {"oem":"A", "recipe":{"firmware":66}, "details":{"can":{"firmware":66}}}
        html = render({}, [a], {})
        self.assertIn("6.6   /", html)
        self.assertIn("<td>0x42</td>", html)
        a["details"]["can"]["firmware"] = 102
        html = render({}, [a], {})
        self.assertIn("6.6   /", html)
        self.assertIn("<td>0x66</td>", html)
        self.assertNotIn("<td>0x42</td>", html)

    def test_single_current_limit_column(self):
        from leanwatts_can.pdi.protection import COLUMNS
        self.assertEqual(len(COLUMNS), 5)
        rows = rated(t=1, request=60, a=55)
        self.assertEqual(report_values(replay(clamp=rows))[2], 55)
        for change, expected in ((dict(stopped=True), "FAIL (OFF)"), (dict(a=55.5), "FAIL (55.500 A peak)")):
            results = replay(clamp=[replace(rows[0], t=0, **change)]+rows)
            self.assertEqual(report_values(results)[2], expected)
        self.assertEqual(report_values(replay(clamp=rows[:2]))[2], "REVIEW")

    def test_batch_uses_stored_tolerances_and_independent_efficiencies(self):
        row = {"oem":"A", "recipe":{"voltage_tolerance":0.4, "current_tolerance":1.3},
               "measurements":{"v53":dict(v=53, a=55, ac_v=230, ac_a=14),
                               "v55":dict(v=57, a=50, ac_v=220, ac_a=14)}}
        other = dict(row, oem="B", recipe={"voltage_tolerance":0.7, "current_tolerance":1.6})
        html = render({}, [row, other], {})
        self.assertIn("±0.4 V, ±1.3 A", html)
        self.assertIn("±0.7 V, ±1.6 A", html)
        self.assertIn("<th>Spec</th>", html)
        numbered = render({}, [dict(row, session_id="one"), dict(other, session_id="two")],
                          {"one":{"work_order":"WO-001"}, "two":{"work_order":"WO-002"}})
        self.assertIn("<td>WO-001</td><td>A</td>", numbered)
        self.assertIn("<td>WO-002</td><td>B</td>", numbered)
        self.assertEqual(html.count("<th>60 A request"), 1)
        self.assertNotIn("Stayed ON?", html)
        self.assertIn("<td>90.53</td>", html)
        self.assertIn("<td>92.53</td>", html)
        row["measurements"]["v55"]["ac_a"] = None
        html = render({}, [row], {})
        self.assertIn("90.53", html)
        self.assertNotIn("92.53", html)
        self.assertIn("V unavailable", render({}, [{"oem":"C"}], {}))

    def test_short_and_release(self):
        rows = rated()+[S(5,.01,0,58.4,55,53,True), S(5.5,0,0,58.4,55,53)]+rated(6.5)
        self.assertEqual(replay(short=rows,limits=LIMITS)["short"]["recovery_s"], 1)
        self.assertEqual(replay(short=rows)["short"]["status"], "REVIEW")
        self.assertEqual(replay(short=rows[:6],limits=LIMITS)["short"]["status"], "REVIEW")
        rows[5] = replace(rows[5],a=4)
        self.assertEqual(replay(short=rows,limits=LIMITS)["short"]["status"], "FAIL")

    def test_short_threshold_inclusive_and_separate_from_cutoff(self):
        limits = replace(LIMITS, short_zero_a=1)
        rows = rated()+[S(5,.01,1,58.4,55,53,True), S(5.5,0,0,58.4,55,53)]+rated(6.5)
        sweep = cv(0,58.3,58.31,2)+cv(5,58.4,0,.2,True)
        result = replay(short=rows, sweep=sweep, limits=limits)
        self.assertEqual(result["short"]["status"], "PASS")
        self.assertEqual(result["cutoff"]["status"], "REVIEW")
        for amps in (1.001, 12.112886):
            rows[5] = replace(rows[5], a=amps)
            self.assertEqual(replay(short=rows, limits=limits)["short"]["status"], "FAIL")

    def test_voltage_ceiling(self):
        rows = cv(0,60,58.4,0)
        self.assertEqual(replay(voltage=rows)["voltage"]["status"], "REVIEW")
        self.assertEqual(replay(voltage=rows,limits=LIMITS)["voltage"]["status"], "PASS")
        rows[0] = replace(rows[0],v=59.3)
        item = replay(voltage=rows,limits=LIMITS)["voltage"]
        self.assertEqual((item["status"],item["peak_v"]), ("REVIEW",59.3))

    def test_cutoff_distinguishes_load_dropout(self):
        loaded = cv(0,58.3,58.31,2)+cv(5,58.4,58.39,1)
        zeros = cv(10,58.5,58.4,0)
        self.assertNotIn("cutoff_v",replay(sweep=loaded+zeros,limits=LIMITS)["cutoff"])
        confirmed = cv(10,58.5,0,0,True)
        for bad in (loaded+confirmed[:4],loaded[:5]+confirmed,confirmed,
                    loaded+[replace(s,input_on=False) for s in confirmed],
                    loaded+confirmed[:4]+[replace(confirmed[4],a=.2)],
                    loaded+confirmed[:4]+[replace(confirmed[4],t=13)]):
            self.assertNotIn("cutoff_v",replay(sweep=bad,limits=LIMITS)["cutoff"])
        item = replay(sweep=loaded+confirmed,limits=LIMITS)["cutoff"]
        self.assertEqual(item["status"],"PASS")
        self.assertAlmostEqual(item["cutoff_v"],58.39)
        self.assertEqual(item["zero_cv"],58.5)
        self.assertEqual(replay(sweep=loaded+confirmed)["cutoff"]["status"], "REVIEW")

    def test_qualification_is_distinct_from_basic_verdict(self):
        a = {"oem":"Example", "result":"PASS", "details":{}}
        self.assertEqual(verdict(a),"INCOMPLETE")
        self.assertEqual(report_values({}),["Not run"]*5)
        html = render({},[a],{})
        self.assertIn("INCOMPLETE 1",html)
        self.assertEqual(html.count("Example"),1)
        self.assertEqual(a["result"],"PASS")
        a["simulation"]=True
        self.assertEqual(verdict(a),"SIMULATION")

    def test_read_only_capture(self):
        import json
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from leanwatts_can.pdi.protection import review_capture
        capture = {"serial": "EXAMPLE", "clamp": [vars(s) for s in rated(request=60)]}
        with TemporaryDirectory() as folder:
            path = Path(folder) / "trace.json"
            original = json.dumps(capture)
            path.write_text(original)
            report = review_capture(path)
            self.assertIn("Current limiting    PASS", report)
            self.assertIn("54.800 A", report)
            self.assertEqual(path.read_text(), original)
            capture["clamp"][0]["stopped"] = "false"
            path.write_text(json.dumps(capture))
            with self.assertRaises(ValueError):
                review_capture(path)
