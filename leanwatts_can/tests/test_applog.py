"""Rolling log file, excepthooks, redaction of every line."""
import logging
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from leanwatts_can import applog
from leanwatts_can.version import VERSION

KEY = "lw_live_looking_test_key_9f8e7d6c5b4a"


class AppLogTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.data = Path(self.temp.name)
        self.old_level = logging.getLogger().level
        self.old_hooks = (sys.excepthook, threading.excepthook)

    def tearDown(self):
        applog.shutdown()
        logging.getLogger().setLevel(self.old_level)
        self.temp.cleanup()

    def text(self):
        return "\n".join(applog.read_tail(5000))

    def test_line_has_version_station_time_and_is_redacted(self):
        path = applog.setup(self.data, lambda: "LW EOL 01", max_bytes=100_000)
        self.assertEqual(path, self.data / "logs" / applog.LOG_FILE)
        logging.getLogger("t").warning("calling with X-API-Key: %s for WO-S1 serial A1", KEY)
        line = [l for l in applog.read_tail() if "WO-S1" in l][0]
        self.assertIn("v" + VERSION, line)
        self.assertIn("[LW_EOL_01]", line)
        self.assertRegex(line, r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d")
        self.assertNotIn(KEY, self.text())

    def test_setup_twice_adds_one_handler(self):
        applog.setup(self.data)
        count = len(logging.getLogger().handlers)
        applog.setup(self.data)
        self.assertEqual(len(logging.getLogger().handlers), count)

    def test_rotation(self):
        applog.setup(self.data, max_bytes=2000, backups=3)
        for n in range(300):
            logging.getLogger("t").info("line %d %s", n, "x" * 40)
        names = sorted(p.name for p in (self.data / "logs").iterdir())
        self.assertIn(applog.LOG_FILE + ".1", names)
        self.assertLessEqual(len(names), 4)
        self.assertTrue(any("line 299" in l for l in applog.read_tail()))

    def test_excepthooks_capture_and_redact(self):
        seen = []
        sys.excepthook = lambda *a: seen.append("main")
        threading.excepthook = lambda a: seen.append("thread")
        applog.setup(self.data)
        try:
            raise RuntimeError("boom password=hunter2")
        except RuntimeError:
            sys.excepthook(*sys.exc_info())
        thread = threading.Thread(target=lambda: 1 / 0, name="worker-x")
        thread.start()
        thread.join()
        text = self.text()
        self.assertIn("Uncaught exception", text)
        self.assertIn("boom", text)
        self.assertNotIn("hunter2", text)
        self.assertIn("ZeroDivisionError", text)
        self.assertIn("worker-x", text)
        self.assertEqual(seen, ["main", "thread"])

    def test_onscreen_and_phase_hooks(self):
        applog.setup(self.data)
        applog.onscreen("Open circuit voltage accepted 54.3 V")
        applog.phase("Open circuit", "RUNNING")
        text = self.text()
        self.assertIn("accepted 54.3 V", text)
        self.assertIn("phase Open circuit -> RUNNING", text)


if __name__ == "__main__":
    unittest.main()
