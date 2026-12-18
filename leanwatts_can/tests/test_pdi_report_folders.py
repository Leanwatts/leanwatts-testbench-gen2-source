"""One report folder per work order, one per date for individual tests; atomic rewrites and rolling backups."""
import csv
import io
import json
import unittest
from pathlib import Path
from unittest import mock

from leanwatts_can.pdi import exports
from leanwatts_can.tests.test_pdi_support import PdiTestCase


def serial(n):
    return f"25A71226{n:04d}SB50AL", f"WO-S00479-1-{n:03d}"


def rows_of(path):
    with Path(path).open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


class WorkOrderFolderTests(PdiTestCase):
    def bench_with_reports(self):
        b = self.bench()
        b.svc.reports_dir = b.tmp.parent / ("reports-" + b.tmp.name)
        return b

    def three_sessions(self, b):
        ids = []
        for n in (1, 2, 3):
            s = b.session(first=1, last=10)
            b.run(s, *serial(n))
            s.end()
            ids.append(s.id)
            b.clock.sleep(2 * 3600)  # the next session starts hours later
        return ids

    def test_three_sessions_share_one_folder_one_copy_of_each_file(self):
        b = self.bench_with_reports()
        ids = self.three_sessions(b)
        self.assertFalse(b.svc.report_error)
        folders = {b.svc.report_folder(i) for i in ids}
        self.assertEqual(len(folders), 1)
        folder = folders.pop()
        self.assertEqual(folder, b.svc.reports_dir / "WO-S00479-1")
        self.assertEqual([p.name for p in b.svc.reports_dir.iterdir()], ["WO-S00479-1"])
        files = sorted(p.name for p in folder.iterdir() if p.is_file())
        self.assertEqual(files, ["WO-S00479-1_AKASA.xlsx", "WO-S00479-1_Full.csv", "WO-S00479-1_Range.csv"])
        self.assertFalse([p for p in folder.iterdir() if p.name.endswith(".tmp")])
        full = rows_of(folder / "WO-S00479-1_Full.csv")
        self.assertEqual(len(full), 3)
        stamps = [r["Session date and time"] for r in full]
        self.assertEqual(len(set(stamps)), 3)
        for text in stamps:
            self.assertRegex(text, r"^\d{2}-\d{2}-\d{4} \d{2}:\d{2}$")
        self.assertEqual([r["Session UTC"] for r in full], ids)
        rng = rows_of(folder / "WO-S00479-1_Range.csv")
        self.assertEqual(len(rng), 3)
        self.assertEqual(len({r["Session date and time"] for r in rng}), 3)

    def test_session_column_position_and_local_format(self):
        self.assertEqual(exports.FULL_HEADERS[exports.FULL_HEADERS.index("Session UTC") + 1], "Session date and time")
        text = exports.session_start_text("2026-12-17T08:30:15.000Z")
        self.assertRegex(text, r"^\d{2}-\d{2}-\d{4} \d{2}:\d{2}$")
        self.assertEqual(exports.session_start_text("nonsense"), "")

    def test_backups_are_rolling_one_per_session_and_restorable(self):
        b = self.bench_with_reports()
        ids = self.three_sessions(b)
        backups = b.svc.report_folder(ids[0]) / "_backup"
        names = sorted(p.name for p in backups.iterdir())
        self.assertEqual(len(names), 3)
        self.assertTrue(all(n.startswith("LW-PDI-1_") and n.endswith(".json") for n in names))
        for path in backups.iterdir():
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["format"], "LW-PDI-1")
        other = self.bench()
        for path in sorted(backups.iterdir()):
            other.svc.import_backup(path)
        self.assertEqual({s["id"] for s in other.svc.list_sessions()}, set(ids))
        self.assertEqual(sum(s["attempts"] for s in other.svc.list_sessions()), 3)

    def test_backup_follows_each_attempt_inside_an_open_session(self):
        b = self.bench_with_reports()
        s = b.session(first=1, last=10)
        b.run(s, *serial(1))
        backup = next((b.svc.report_folder(s.id) / "_backup").glob("*.json"))
        self.assertEqual(len(json.loads(backup.read_text(encoding="utf-8"))["session"]["runs"]), 1)
        b.run(s, *serial(2))
        self.assertEqual(len(json.loads(backup.read_text(encoding="utf-8"))["session"]["runs"]), 2)
        self.assertEqual(len(rows_of(b.svc.report_folder(s.id) / "WO-S00479-1_Full.csv")), 2)

    def test_individual_tests_get_one_subfolder_per_date(self):
        b = self.bench_with_reports()
        first = b.session(mode="individual", work_order=None, first=None, last=None, worklist=None)
        b.run(first, serial(1)[0], serial(1)[1])
        first.end()
        b.clock.sleep(3 * 86400)
        second = b.session(mode="individual", work_order=None, first=None, last=None, worklist=None)
        b.run(second, serial(2)[0], serial(2)[1])
        b.run(second, serial(3)[0], serial(3)[1])
        second.end()
        root = b.svc.reports_dir / "Individual"
        dates = sorted(p.name for p in root.iterdir())
        self.assertEqual(len(dates), 2)
        self.assertEqual(dates[0], exports.session_local_date(first.id))
        self.assertEqual(b.svc.report_folder(second.id), root / dates[1])
        self.assertEqual(len(rows_of(root / dates[0] / f"Individual_{dates[0]}_Full.csv")), 1)
        self.assertEqual(len(rows_of(root / dates[1] / f"Individual_{dates[1]}_Full.csv")), 2)
        self.assertTrue((root / dates[1] / "_backup").is_dir())
        self.assertFalse((root / dates[1] / f"Individual_{dates[1]}_Range.csv").exists())

    def test_failed_export_keeps_previous_file_and_sets_error(self):
        b = self.bench_with_reports()
        s = b.session(first=1, last=10)
        b.run(s, *serial(1))
        full = b.svc.report_folder(s.id) / "WO-S00479-1_Full.csv"
        good = full.read_bytes()
        with mock.patch.object(exports, "full_csv", side_effect=RuntimeError("boom")):
            b.run(s, *serial(2))
        self.assertIn("Report export failed: boom", b.svc.report_error)
        self.assertEqual(full.read_bytes(), good)
        self.assertFalse([p for p in full.parent.iterdir() if p.name.endswith(".tmp")])
        b.svc.save_reports(s.id)  # the next save catches up
        self.assertEqual(len(rows_of(full)), 2)
        self.assertFalse(b.svc.report_error)

    def test_locked_file_keeps_previous_file_and_a_pending_copy(self):
        b = self.bench_with_reports()
        s = b.session(first=1, last=10)
        b.run(s, *serial(1))
        folder = b.svc.report_folder(s.id)
        full = folder / "WO-S00479-1_Full.csv"
        good = full.read_bytes()
        real = Path.replace

        def locked(self, target):
            if Path(target).name == "WO-S00479-1_Full.csv":
                raise PermissionError("file is open in Excel")
            return real(self, target)

        with mock.patch.object(Path, "replace", locked):
            b.run(s, *serial(2))
        self.assertIn("Report export failed", b.svc.report_error)
        self.assertEqual(full.read_bytes(), good)
        pending = folder / "_backup" / "WO-S00479-1_Full.csv.pending"
        self.assertEqual(len(rows_of(pending)), 2)
        b.svc.save_reports(s.id)
        self.assertEqual(len(rows_of(full)), 2)
        self.assertFalse(pending.exists())

    def test_old_per_session_folders_are_left_alone_and_still_found(self):
        b = self.bench_with_reports()
        s = b.session(first=1, last=10)
        old = b.svc.legacy_report_folder(s.id)
        old.mkdir(parents=True)
        (old / "WO-S00479-1_2026-12-01_Full.csv").write_text("old", encoding="utf-8")
        self.assertEqual(b.svc.report_location(s.id), old)  # nothing written yet: show the old folder
        b.run(s, *serial(1))
        self.assertEqual([p.name for p in old.iterdir()], ["WO-S00479-1_2026-12-01_Full.csv"])
        self.assertEqual((old / "WO-S00479-1_2026-12-01_Full.csv").read_text(encoding="utf-8"), "old")
        self.assertEqual(b.svc.report_location(s.id), b.svc.reports_dir / "WO-S00479-1")

    def test_work_order_name_is_sanitised_for_the_folder(self):
        b = self.bench_with_reports()
        s = b.session(work_order="WO S/00479:1", first=1, last=10, worklist=None)
        self.assertEqual(b.svc.report_folder(s.id).name, "WO_S_00479_1")


if __name__ == "__main__":
    unittest.main()
