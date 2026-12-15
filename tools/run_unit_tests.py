"""Run the whole unit suite and exit with the real result.

Qt can crash the interpreter while tearing down after the last test (seen on
CI: exit code 139 on Linux although every test passed). The exit code here is
the test outcome, and the process then ends without the crashing teardown. On
Windows even that exit can report 1, so the outcome is also written to
test-result.txt (PASS or FAIL), which CI checks.
Tests use fake instruments only; no hardware, serial port or network is opened.
"""
import faulthandler
import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(ROOT))

suite = unittest.defaultTestLoader.discover(str(ROOT / "leanwatts_can" / "tests"), pattern="test_*.py",
                                            top_level_dir=str(ROOT / "leanwatts_can" / "tests"))
class DiagnosticResult(unittest.TextTestResult):
    """Identify a blocked offscreen test before the CI job times out."""

    def startTest(self, test):
        super().startTest(test)
        if os.environ.get("GITHUB_ACTIONS") == "true":
            faulthandler.dump_traceback_later(120, exit=True)

    def stopTest(self, test):
        if os.environ.get("GITHUB_ACTIONS") == "true":
            faulthandler.cancel_dump_traceback_later()
        super().stopTest(test)

    def addFailure(self, test, err):
        super().addFailure(test, err)
        self.stream.writeln(self.failures[-1][1])


result = unittest.TextTestRunner(verbosity=2, resultclass=DiagnosticResult).run(suite)
(ROOT / "test-result.txt").write_text("PASS\n" if result.wasSuccessful() else "FAIL\n", encoding="ascii")
sys.stdout.flush()
sys.stderr.flush()
os._exit(0 if result.wasSuccessful() else 1)
