import unittest

from leanwatts_can.pdi import serials as sr
from leanwatts_can.tests.test_pdi_support import OEM, OP, PdiTestCase, WORKLIST


class SerialFunctionTests(unittest.TestCase):
    def test_normalise_trims_and_uppercases(self):
        self.assertEqual(sr.normalise("  25a712260001sb50al \n"), "25A712260001SB50AL")

    def test_parse_both_formats_are_distinct(self):
        a, b = sr.parse("25A712260001"), sr.parse("25a712260001sb50al")
        self.assertEqual((a.prefix, a.n, a.suffix), ("25A71226", 1, ""))
        self.assertEqual((b.prefix, b.n, b.suffix), ("25A71226", 1, "SB50AL"))
        self.assertNotEqual(a.full, b.full)
        self.assertIsNone(sr.parse("ABC"))

    def test_range_validation(self):
        self.assertEqual(sr.validate_range("0001", "0100"), (1, 100))
        for bad in (("1", "x"), ("5", "4"), ("", "3"), ("12345", "12346")):
            with self.assertRaises(ValueError):
                sr.validate_range(*bad)

    def test_gaps_and_pending(self):
        self.assertEqual(sr.pending_positions(1, 5, [2, 3]), [1, 4, 5])
        self.assertEqual(sr.gaps([1, 4, 5, 9]), ["0001", "0004-0005", "0009"])

    def test_worklist_shapes(self):
        self.assertEqual(sr.worklist_serials(["a-1", " b-2 "]), {"A-1", "B-2"})
        self.assertIsNone(sr.worklist_serials(None))
        self.assertIn(OEM, sr.worklist_serials(WORKLIST))


class ScanTests(PdiTestCase):
    def setUp(self):
        super().setUp()
        self.b = self.bench()
        self.s = self.b.session(first=1, last=100)

    def test_ok_and_trim_upper(self):
        r = self.s.scan("  25a712260001sb50al ", OEM.lower())
        self.assertEqual(r.status, "ok")
        self.assertEqual(r.akasa_serial, "25A712260001SB50AL")
        self.assertEqual(r.oem_serial, OEM)

    def test_oem_required_in_work_order_mode(self):
        self.assertEqual(self.s.scan("25A712260001SB50AL").status, "oem_required")
        self.assertEqual(self.s.scan("25A712260001SB50AL", "  ").status, "oem_required")

    def test_oem_must_belong_to_the_work_order(self):
        self.assertEqual(self.s.scan("25A712260001SB50AL", "WO-S00479-1-999").status, "oem_not_in_work_order")

    def test_out_of_range_and_bad_format(self):
        self.assertEqual(self.s.scan("25A712260101SB50AL", OEM).status, "out_of_range")
        self.assertEqual(self.s.scan("HELLO", OEM).status, "wrong_prefix")
        self.assertEqual(self.s.scan("", OEM).status, "ok")
        self.assertEqual(self.s.scan("0001", OEM).status, "wrong_prefix")

    def test_prefix_and_suffix_set_by_first_attempt(self):
        self.b.run(self.s)
        self.assertEqual(self.s.scan("25A712260002SB50AL", "WO-S00479-1-002").status, "ok")
        self.assertEqual(self.s.scan("25A712260002", "WO-S00479-1-002").status, "wrong_prefix")
        self.assertEqual(self.s.scan("26B000000002SB50AL", "WO-S00479-1-002").status, "wrong_prefix")

    def test_plain_format_session(self):
        s = self.b.session(work_order="WO-S00480-1", worklist=None)
        self.assertEqual(s.scan("25A712260001", "ANY").status, "ok")

    def test_individual_mode_needs_only_oem(self):
        s = self.b.session(mode="individual", work_order=None, first=None, last=None)
        self.assertIsNone(s.range)
        self.assertEqual(s.scan("whatever-1").status, "oem_required")
        self.assertEqual(s.scan("", "OEM-1").status, "ok")

    def test_retest_needs_confirm_and_blocks_without(self):
        self.b.run(self.s)
        r = self.s.scan(SERIAL_, OEM)
        self.assertEqual(r.status, "retest_needs_confirm")
        self.assertEqual(r.attempts, 1)
        with self.assertRaises(ValueError):
            self.b.run(self.s)


SERIAL_ = "25A712260001SB50AL"

if __name__ == "__main__":
    unittest.main()
