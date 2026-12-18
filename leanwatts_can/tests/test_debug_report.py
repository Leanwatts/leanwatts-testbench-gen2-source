"""Bundle contents, caps, scoping and secrets. Fake store, no network."""
import json
import logging
import tempfile
import unittest
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from leanwatts_can import applog, debug_report as dr, redact
from leanwatts_can.dashboard_settings import DashboardSettings
from leanwatts_can.pdi.store import Store
from leanwatts_can.version import VERSION

KEY = "lw_live_looking_test_key_9f8e7d6c5b4a"
NOW = datetime(2026, 12, 18, 9, 30, tzinfo=timezone.utc)


def fake_protect(data):
    return b"DPAPI:" + data


def fake_unprotect(data):
    return data[len(b"DPAPI:"):]


class BundleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.data = Path(self.temp.name)
        self.settings = DashboardSettings(self.data, protect=fake_protect, unprotect=fake_unprotect)
        self.settings.save(base_url="https://ops.example.com", station_name="LW-EOL-01")
        self.settings.save_api_key(KEY)
        self.store = Store(self.data / "pdi" / "pdi.sqlite")
        self.store.insert_session({"id": "S1", "mode": "wo", "work_order": "WO-S1", "stage": "pdi",
                                   "operator": {"name": "Asha Rao", "password": "x"}, "created_at": "2026-12-18T08:00:00Z",
                                   "worklist": {"big": list(range(100))}})
        for n, serial in enumerate(("AK-1", "AK-2", "AK-1"), 1):
            self.store.insert_attempt({"id": f"A{n}", "session_id": "S1", "seq": n, "serial": serial, "attempt_no": n,
                                       "status": "done", "result": "PASS", "recipe": {}, "started_at": "2026-12-18T08:0%d:00Z" % n,
                                       "reasons": [f"note {KEY}"]})
            for i in range(3):
                self.store.add_reading(f"A{n}", i, {"t": i, "v": 54.0 + n, "a": 0.1})
        applog.setup(self.data, lambda: "LW-EOL-01")
        logging.getLogger("t").info("hello WO-S1 with key %s", KEY)
        self.sources = dr.DebugSources(data_dir=self.data, dashboard_settings=self.settings, store=lambda: self.store,
                                       onscreen=lambda: "on screen " + KEY, recipe=lambda: {"ocv_min": 50},
                                       ports=lambda: {"load": "COM3"})

    def tearDown(self):
        applog.shutdown()
        self.store.close()
        redact.clear_secrets()
        self.temp.cleanup()

    def bundle(self, note="it broke", context=None):
        return dr.build_bundle(note, context or {"session_id": "S1"}, NOW, self.sources)

    def test_shape_and_files(self):
        b = self.bundle()
        self.assertEqual((b["station"], b["app_version"], b["note"]), ("LW-EOL-01", VERSION, "it broke"))
        self.assertEqual(b["context"], {"session_id": "S1"})
        self.assertEqual(set(b["files"]), {"app.log", "onscreen.log", "system.json", "settings.json", "session.json",
                                           "attempts.csv", "readings.csv"})
        system = json.loads(b["files"]["system.json"])
        self.assertEqual(system["app_version"], VERSION)
        self.assertEqual(system["work_order_recipes_setting"], "off")
        self.assertEqual(system["instrument_ports"], {"load": "COM3"})
        self.assertEqual(system["pdi_recipe_in_force"], {"ocv_min": 50})
        settings = json.loads(b["files"]["settings.json"])
        self.assertEqual(settings["station_name"], "LW-EOL-01")
        self.assertNotIn("api_key", settings)
        self.assertEqual(settings["api_key_storage"], "protected")

    def test_no_secret_anywhere(self):
        b = self.bundle(note=f"my key is {KEY} password=abc")
        blob = json.dumps(b)
        self.assertNotIn(KEY, blob)
        self.assertNotIn("abc", b["note"])
        self.assertNotIn('"x"', b["files"]["session.json"].replace('"***"', ""))  # the operator password value
        self.assertEqual(json.loads(b["files"]["session.json"])["operator"]["name"], "Asha Rao")
        self.assertNotIn("worklist", b["files"]["session.json"])

    def test_serial_scope(self):
        b = self.bundle(context={"session_id": "S1", "serial": "AK-2"})
        rows = b["files"]["attempts.csv"].strip().splitlines()
        self.assertEqual(len(rows), 2)
        self.assertIn("AK-2", rows[1])
        self.assertIn("serial AK-2", b["files"]["readings.csv"])
        self.assertNotIn("AK-1", b["files"]["attempts.csv"])

    def test_serial_without_session_uses_last_attempt(self):
        b = self.bundle(context={"serial": "AK-1"})
        self.assertIn("A3", b["files"]["attempts.csv"])
        self.assertEqual(b["context"], {"serial": "AK-1"})

    def test_no_session_files_without_store(self):
        self.sources.store = None
        b = self.bundle()
        self.assertNotIn("attempts.csv", b["files"])
        self.assertIn("system.json", b["files"])

    def test_caps_and_truncation(self):
        for n in range(8000):
            logging.getLogger("t").info("line %05d %s", n, "pad " * 25)
        self.sources.onscreen = lambda: "".join(f"row {n:06d}\n" for n in range(60000))
        b = self.bundle()
        for name, text in b["files"].items():
            self.assertLessEqual(len(text.encode()), dr.MAX_FILE_BYTES + 400, name)
        self.assertLessEqual(sum(len(t.encode()) for t in b["files"].values()), dr.MAX_TOTAL_BYTES)
        onscreen = b["files"]["onscreen.log"]
        self.assertIn("older content removed", onscreen.splitlines()[0])
        self.assertIn("row 059999", onscreen)
        self.assertNotIn("row 000000", onscreen)
        self.assertLessEqual(len(b["files"]["app.log"].splitlines()), dr.LOG_LINES)

    def test_total_cap_with_many_big_files(self):
        self.sources.onscreen = lambda: "x y\n" * 200_000
        for n in range(8000):
            logging.getLogger("t").info("line %05d %s", n, "pad " * 25)
        for i in range(6000):
            self.store.add_reading("A3", i, {"t": i, "pad": "z" * 60})
        b = self.bundle()
        self.assertLessEqual(sum(len(t.encode()) for t in b["files"].values()), dr.MAX_TOTAL_BYTES)

    def test_reading_row_cap(self):
        for i in range(dr.MAX_READING_ROWS + 50):
            self.store.add_reading("A3", i, {"t": i})
        text = self.bundle()["files"]["readings.csv"]
        self.assertIn("only the last", text)

    def test_save_zip(self):
        b = self.bundle()
        path = dr.save_zip(b, self.data / "out", NOW)
        with zipfile.ZipFile(path) as z:
            self.assertEqual(set(z.namelist()), set(b["files"]) | {"report.json"})
            head = json.loads(z.read("report.json"))
        self.assertEqual(head["note"], "it broke")
        self.assertNotIn(KEY.encode(), path.read_bytes())


if __name__ == "__main__":
    unittest.main()
