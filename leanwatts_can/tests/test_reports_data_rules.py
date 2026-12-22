"""Checking and wording of the Ops test reports. No Qt, no network."""
import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from leanwatts_can import test_reports_data as trd
from leanwatts_can.dashboard_client import DashboardError
from reports_fakes import attempt, report, row, serial_report


class WorkOrderReportTests(unittest.TestCase):
    def test_rows_keep_the_servers_order_and_numbers(self):
        data = report()
        got = trd.parse_work_order_report(data)
        self.assertEqual([r.serial for r in got.rows], [r["serial"] for r in data["serials"]])
        self.assertEqual((got.units, got.tested, got.passed, got.failed, got.review, got.untested, got.skipped), (20, 15, 10, 2, 3, 5, 0))
        self.assertEqual(trd.tiles(got)[0], ("tested", "Tested", "15", "of 20"))
        self.assertEqual(trd.tiles(got)[5][2], "66.7%")

    def test_bad_rows_are_left_out_and_counted(self):
        bad = [None, {}, row(90, "simulation"), row(91, "pass", ocv_v="56"), row(92, "pass", peak_a=float("nan")), row(93, "pass", ocv_v=True),
               row(94, "pass", tested_at="yesterday"), row(95, "pass", serial=" "), row(96, "pass", attempts=-1), row(1, "pass"),
               row(97, ["pass"])]
        data = report()
        data["serials"] += bad
        got = trd.parse_work_order_report(data)
        self.assertEqual((len(got.rows), got.skipped), (20, len(bad)))
        self.assertIn("11 rows were left out", trd.footer(got, 20))

    def test_an_answer_that_is_not_a_report_is_refused(self):
        def broken(**kw):
            return dict(copy.deepcopy(report()), **kw)
        summary = report()["summary"]
        for data in (None, [], {}, broken(wo_number="<b>"), broken(serials=None), broken(summary=None), broken(as_of="now"),
                     broken(summary=dict(summary, passed=99)), broken(summary=dict(summary, tested=True)),
                     broken(summary=dict(summary, first_time_pass={"passed": 1, "of": 2, "pct": 180})),
                     broken(summary=dict(summary, first_time_pass=None))):
            with self.assertRaisesRegex(ValueError, "does not understand"):
                trd.parse_work_order_report(data)

    def test_missing_values_are_dashes(self):
        got = trd.parse_work_order_report(report(0, 0, 0, 1))
        self.assertEqual(trd.cells(got.rows[0]), ("WO-S00473-1-001", "—", "—", "—", "—", "—", "Not tested", "View report"))
        self.assertEqual(trd.tiles(got)[5][2], "—")

    def test_filters_search_and_sort(self):
        rows = trd.parse_work_order_report(report()).rows
        self.assertEqual(trd.filter_counts(rows), {"all": 20, "pass": 10, "fail": 2, "review": 3, "untested": 5})
        self.assertEqual(len(trd.visible_rows(rows, "untested")), 5)
        self.assertEqual([r.seq for r in trd.visible_rows(rows, "all", "1-00")], list(range(1, 10)))
        self.assertEqual([r.seq for r in trd.visible_rows(rows, "all", "", 0, True)], list(range(20, 0, -1)))
        for descending in (False, True):    # nothing measured is last both ways
            self.assertEqual({r.result for r in trd.visible_rows(rows, "all", "", 3, descending)[-5:]}, {None})
        self.assertEqual(trd.visible_rows(rows, "all", "", None), list(rows))

    def test_an_unknown_signoff_shape_is_not_shown(self):
        self.assertIsNone(trd.parse_work_order_report(report(signoff={"by": 3})).signed_off_at)
        got = trd.parse_work_order_report(report(signoff={"signed_off_at": "2026-12-22T05:00:00+00:00"}))
        self.assertIn("signed off 22 Dec", trd.headline(got))


class ScanTests(unittest.TestCase):
    def test_plain_link_and_framed_scans(self):
        want = "WO-S00473-1-286"
        for text in (want, want.lower(), "]Q1" + want + "\r\n", "https://ops.example.com/dashboard/stock/unit?serial=" + want,
                     "https://ops.example.com/u/" + want + "/"):
            self.assertEqual(trd.scanned_serial(text), want, text)

    def test_what_enter_opens(self):
        rows = trd.parse_work_order_report(report(serials=[row(1, "pass", serial="Custom 7"), row(2, "pass")])).rows
        self.assertEqual(trd.serial_to_open("custom 7", rows), "Custom 7")
        self.assertEqual(trd.serial_to_open("WO-S00500-BS1-004", rows), "WO-S00500-BS1-004")    # another work order
        for text in ("", "1-00", "WO-S00473", "http://["):
            self.assertEqual(trd.serial_to_open(text, rows), "")


class SerialReportTests(unittest.TestCase):
    def test_attempts_readings_and_suggestion(self):
        got = trd.parse_serial_report(serial_report())
        self.assertEqual([a.no for a in got.attempts], [2, 1])
        first = got.attempts[0]
        self.assertEqual([r.text for r in first.readings][-1], "")
        self.assertEqual((first.readings[4].limit, first.readings[4].result), ("56.5 to 57.5 V", "fail"))
        self.assertEqual(first.suggestion.same_in_work_order, 3)
        self.assertEqual(first.operator, "Test Operator (LW-000)")

    def test_a_bad_attempt_is_left_out_and_counted(self):
        good = attempt(1, 3, "pass")
        bad = [None, attempt(2, 3, "maybe"), attempt(3, 3, readings=[{"label": "x"}])]
        got = trd.parse_serial_report(serial_report(attempts=[good] + bad))
        self.assertEqual((len(got.attempts), got.skipped), (1, 3))

    def test_not_a_report(self):
        for data in (None, {}, serial_report(attempts={}), dict(serial_report(), result="done")):
            with self.assertRaises(ValueError):
                trd.parse_serial_report(data)


class WordsAndFiles(unittest.TestCase):
    def test_failures_in_plain_words(self):
        def text(exc):
            return trd.failure_of(exc, "work order WO-1").text
        self.assertIn("key", text(DashboardError("auth", 401, "x")))
        self.assertIn("No connection to Ops", text(DashboardError("network", None, "x")))
        self.assertEqual(text(DashboardError("not_found", 404, "x")), "Ops does not have work order WO-1.")
        self.assertIn("not set up", text(trd.NotSetUp("Set the address.")))
        self.assertIn("could not be saved", text(PermissionError("C:/secret/path")))
        self.assertNotIn("boom", text(RuntimeError("boom")))

    def test_unsent(self):
        self.assertEqual(trd.unsent_text(0), "")
        self.assertEqual(trd.unsent_text(3), "3 results on this bench are not sent to Ops yet.")
        self.assertEqual(trd.unsent_text(1, 2), "1 result on this bench is not sent to Ops yet. 2 were refused by Ops.")

    def test_safe_file_names(self):
        self.assertEqual(trd.file_name("WO-S00473", "pdf"), "WO-S00473-test-report.pdf")
        for bad in ("../../x", "a:b\\c*?", "CON", "..", ""):
            name = trd.file_name(bad, "csv")
            self.assertRegex(name, r"\A[A-Za-z0-9][A-Za-z0-9._-]*-test-report\.csv\Z")

    def test_files_are_whole_or_absent_and_never_overwritten_unasked(self):
        with tempfile.TemporaryDirectory() as folder:
            path = trd.free_path(folder, "a.pdf")
            trd.save_bytes(path, b"one")
            self.assertEqual(trd.free_path(folder, "a.pdf").name, "a (2).pdf")
            with patch("leanwatts_can.test_reports_data.os.replace", side_effect=PermissionError), self.assertRaises(OSError):
                trd.save_bytes(path, b"two")
            self.assertEqual([p.name for p in Path(folder).iterdir()], ["a.pdf"])
            self.assertEqual(path.read_bytes(), b"one")


if __name__ == "__main__":
    unittest.main()
