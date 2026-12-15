"""The PDI load must use the mode codes the load reports (0x3B01 CC / 0x3B02 CV), the same as Load Setup."""
import unittest

from leanwatts_can.load_setup import LoadSetupPage
from leanwatts_can.pdi.load import MaynuoPdiLoad


class PdiLoadModeCodes(unittest.TestCase):
    def test_defaults_match_the_verified_bench_profile(self):
        load = MaynuoPdiLoad(object())
        self.assertEqual(load._cc, LoadSetupPage.PROFILE_MODES["CC"])
        self.assertEqual(load._cv, LoadSetupPage.PROFILE_MODES["CV"])
        self.assertEqual((load._cc, load._cv), (0x3B01, 0x3B02))


if __name__ == "__main__":
    unittest.main()
