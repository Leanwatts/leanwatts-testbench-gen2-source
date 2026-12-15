"""Facts the PDI start screen derives from the Ops serial list (pure, no Qt, no network)."""
import unittest

from leanwatts_can import pdi_worklist
from leanwatts_can import work_order_list as wol
from leanwatts_can.worklist import Worklist


def worklist(numbers, wo="WO-S00479"):
    return Worklist.from_contract({"wo_number": wo, "serials": [{"serial": f"{wo}-1-{n:03d}"} for n in numbers]})


class PdiWorklistTests(unittest.TestCase):
    def test_first_and_last_are_lowest_and_highest_unit_sequence(self):
        found = pdi_worklist.facts(worklist([12, 7, 9]))
        self.assertEqual((found.units, found.first, found.last, found.usable), (3, 7, 12, True))

    def test_empty_list_is_not_usable(self):
        self.assertFalse(pdi_worklist.facts(worklist([])).usable)
        self.assertIsNone(pdi_worklist.bounds_of(worklist([]).to_dict()))

    def test_bounds_of_a_saved_session_list(self):
        self.assertEqual(pdi_worklist.bounds_of(worklist([3, 4]).to_dict()), (3, 4))

    def test_tested_count_counts_only_units_on_the_list(self):
        wl = worklist([1, 2, 3])
        payload = {"results": [{"serial": "wo-s00479-1-001"}, {"serial": "WO-S00479-1-001"}, {"serial": "WO-S1-1-001"}]}
        self.assertEqual(pdi_worklist.pdi_tested_count(payload, wl), 1)
        self.assertIsNone(pdi_worklist.pdi_tested_count({"unexpected": 1}, wl))


class LoadWorkOrdersTests(unittest.TestCase):
    ROW = {"wo_number": "WO-S00479", "order": "", "customer": "", "total": 1, "tested": 0, "passed": 0, "failed": 0,
           "untested": 1, "last_report_at": None, "state": "open", "signoff": None}

    def test_fresh_list_is_cached_and_failure_falls_back_to_it(self):
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            cache = wol.WorkOrderCache(folder)
            rows, note, fresh = wol.load_work_orders(lambda: {"work_orders": [self.ROW]}, cache)
            self.assertEqual((len(rows), note, fresh), (1, "", True))
            def down():
                raise ValueError("x")
            rows, note, fresh = wol.load_work_orders(down, cache)
            self.assertEqual((len(rows), fresh), (1, False))
            self.assertIn("old work-order list", note)
            rows, note, fresh = wol.load_work_orders(None, None)
            self.assertEqual((rows, fresh), ([], False))


if __name__ == "__main__":
    unittest.main()
