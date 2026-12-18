import json
import threading
import unittest
from pathlib import Path

from leanwatts_can.pdi.service import Callbacks, Operator, PdiService
from leanwatts_can.tests.test_pdi_support import OEM, OP, SERIAL, WORKLIST, PdiTestCase


def serial(n, suffix="SB50AL"):
    return f"25A71226{n:04d}{suffix}", f"WO-S00479-1-{n:03d}"


class SessionTests(PdiTestCase):
    def test_oem_only_reports_are_separate_and_deduplicated(self):
        b = self.bench()
        b.svc.reports_dir = b.tmp.parent / "reports"
        s = b.session()
        b.run(s, "", OEM)
        b.run(s, "", serial(2)[1])
        b.run(s, SERIAL, OEM, confirm=True)
        self.assertFalse(b.svc.report_error)
        folder = b.svc.report_folder(s.id)
        base = b.svc.report_basename(s.id)
        self.assertEqual(base, "WO-S00479-1")  # one folder and one set of files per work order
        self.assertEqual(folder.parent, b.svc.reports_dir)
        self.assertEqual({p.name for p in folder.iterdir()}, {f"{base}_Full.csv", f"{base}_Range.csv", f"{base}_AKASA.xlsx", "_backup"})
        import csv
        with (folder / f"{base}_Full.csv").open(encoding="utf-8-sig", newline="") as stream:
            self.assertEqual(len(list(csv.DictReader(stream))), 2)

    def test_open_validates_and_lists(self):
        b = self.bench()
        with self.assertRaises(ValueError):
            b.session(stage="mid")  # an unknown stage is still refused
        with self.assertRaises(ValueError):
            b.session(first=5, last=2)
        with self.assertRaises(ValueError):
            b.session(work_order="")
        s = b.session()
        self.assertEqual((s.mode, s.work_order, s.stage, s.range), ("wo", "WO-S00479-1", "pdi", (1, 100)))
        self.assertEqual(s.operator.label(), "Test Operator (LW-131)")
        with self.assertRaises(ValueError):
            b.session()  # one PDI per work order: no second session while one is open
        self.assertEqual(len(b.svc.list_sessions()), 1)
        s.end()
        b.session()  # after it is closed, a new one may open
        self.assertEqual(len(b.svc.list_sessions()), 2)

    def test_shift_handover_is_recorded_and_each_attempt_keeps_its_own_operator(self):
        b = self.bench()
        s = b.session()
        b.run(s, "", OEM)  # run under the first operator
        s.take_over(Operator("Meena", "LW-200", "password"))
        self.assertEqual((s.operator.name, s.operator.employee_id), ("Meena", "LW-200"))
        hand = [c for c in s._row["changes"] if c.get("handover")]
        self.assertEqual(len(hand), 1)
        self.assertEqual((hand[0]["handover"]["from"]["employee_id"], hand[0]["handover"]["to"]["employee_id"]), ("LW-131", "LW-200"))
        b.run(s, "", serial(2)[1])  # run under the second
        s.take_over(Operator("Meena", "LW-200", "password"))  # the same person again is not a handover
        self.assertEqual(len([c for c in s._row["changes"] if c.get("handover")]), 1)
        by = {a["oem"]: (a["operator"]["employee_id"]) for a in s.attempts()}
        self.assertEqual(by, {OEM: "LW-131", serial(2)[1]: "LW-200"})
        import csv, io
        from leanwatts_can.pdi import exports
        rows = list(csv.DictReader(io.StringIO(exports.full_csv(s._row, s.attempts()))))
        names = {r["OEM"]: r["Operator"] for r in rows}
        self.assertIn("LW-131", names[OEM])
        self.assertIn("LW-200", names[serial(2)[1]])

    def test_old_potting_stage_sessions_still_open_and_block_a_second_one(self):
        b = self.bench()
        s = b.session(stage="post_potting")  # what an earlier version saved
        self.assertEqual(s.stage, "post_potting")
        with self.assertRaises(ValueError):
            b.session()  # the new single stage does not open beside the old session for the same work order

    def test_units_added_on_ops_after_the_session_started_are_adopted(self):
        b = self.bench()
        s = b.session()
        oem = "WO-S00479-1-101"
        self.assertEqual(s.scan("", oem).status, "oem_not_in_work_order")
        newer = {"wo_number": "WO-S00479-1", "serials": [{"serial": f"WO-S00479-1-{n:03d}", "line_seq": n} for n in range(1, 103)]}
        self.assertFalse(s.adopt_worklist(newer, "WO-S00479-1-999"))  # not on the new list either: still refused
        self.assertTrue(s.adopt_worklist(newer, oem))
        self.assertEqual(s.range, (1, 101))  # grown to take in the new unit only
        self.assertEqual(s.scan("", oem).status, "ok")
        self.assertEqual(s.scan("", "WO-S00479-1-102").status, "out_of_range")  # the other new one is not silently allowed
        self.assertTrue(any(c.get("why") for c in s._row["changes"]))

    def test_resume_and_end(self):
        b = self.bench()
        s = b.session()
        s.pause()
        s2 = b.svc.resume_session(s.id)
        self.assertEqual(s2.id, s.id)
        s2.end()
        with self.assertRaises(ValueError):
            b.svc.resume_session(s.id)
        with self.assertRaises(ValueError):
            b.run(s2)
        b.session()  # WO can be reopened after the old session ended

    def test_operator_set_on_resume(self):
        b = self.bench()
        s = b.session()
        s.set_operator(Operator("Other", None, "local"))
        self.assertEqual(b.svc.resume_session(s.id).operator.method, "local")

    def test_persistence_across_service_restart(self):
        b = self.bench()
        s = b.session()
        r = b.run(s)
        b2 = PdiService(b.tmp, load_factory=b._load, eic_factory=b._eic, clock=b.clock.now, sleep=b.clock.sleep)
        self.addCleanup(b2.close)
        s2 = b2.resume_session(s.id)
        self.assertEqual(s2.rows()[0]["result"], r.result)
        self.assertEqual(b2.interrupted_attempts(), [])


class AttemptTests(PdiTestCase):
    def test_attempt_is_committed_before_the_first_load_command(self):
        b = self.bench()
        s = b.session()
        seen = []
        orig = b._load

        def load(port):
            f = orig(port)
            real = f.remote_enable

            def remote():
                seen.append([a["status"] for a in b.svc.store.attempts(s.id)])
                real()
            f.remote_enable = remote
            return f
        b.svc.load_factory = load
        b.run(s)
        self.assertEqual(seen, [["open"]])
        self.assertEqual([a["status"] for a in b.svc.store.attempts(s.id)], ["done"])

    def test_interrupted_attempt_becomes_review_at_startup_and_is_never_resumed(self):
        b = self.bench()
        s = b.session()

        class Crash(BaseException):
            pass

        with self.assertRaises(Crash):
            b.run(s, cb=b.callbacks(on_log=lambda t: (_ for _ in ()).throw(Crash()) if "CC 1.0" in t else None))
        # the process "dies": a new service on the same folder finds the open attempt
        n_loads = len(b.loads)
        b2 = PdiService(b.tmp, load_factory=b._load, eic_factory=b._eic, clock=b.clock.now, sleep=b.clock.sleep)
        self.addCleanup(b2.close)
        got = b2.interrupted_attempts()
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["result"], "REVIEW")
        self.assertTrue(any("Interrupted" in x for x in got[0]["reasons"]))
        row = b2.resume_session(s.id).rows()[0]
        self.assertEqual(row["result"], "REVIEW")
        self.assertTrue(row["interrupted"])
        self.assertEqual(len(b.loads), n_loads)  # nothing auto-started
        self.assertGreater(b2.store.reading_count(got[0]["id"]), 5)  # readings were checkpointed

    def test_busy_service_refuses_a_second_attempt(self):
        b = self.bench()
        s = b.session()
        inner = []

        def prompt(kind, text):
            b.loads[-1].switch_charger_on()
            try:
                b.run(s, *serial(2))
            except RuntimeError as e:
                inner.append(str(e))
            return True
        b.run(s, cb=Callbacks(on_prompt=prompt))
        self.assertEqual(len(inner), 1)

    def test_repeat_scan_and_retest_confirm(self):
        b = self.bench()
        s = b.session()
        r1 = b.run(s)
        self.assertEqual(r1.attempt_no, 1)
        with self.assertRaises(ValueError):
            b.run(s)
        b.load_kw["collapse_a"] = None  # second attempt ends in REVIEW
        r2 = b.run(s, confirm=True)
        self.assertEqual(r2.attempt_no, 2)
        self.assertEqual(r2.result, "REVIEW")
        atts = s.attempts()
        self.assertEqual([a["result"] for a in atts], ["PASS", "REVIEW"])
        self.assertTrue(atts[1]["retest"])
        self.assertEqual(atts[1]["previous_result"], "PASS")
        self.assertEqual(atts[1]["previous_attempt_id"], atts[0]["id"])
        rows = s.rows()
        self.assertEqual(len(rows), 1)                      # one latest row per serial
        self.assertEqual((rows[0]["result"], rows[0]["attempts"]), ("REVIEW", 2))  # latest, even if REVIEW
        cov = s.coverage()
        self.assertEqual((cov["total"], cov["tested"], cov["extra_attempts"]), (100, 1, 1))
        self.assertEqual(r2.to_dashboard_payload()["attempt"], 2)

    def test_retest_detected_across_sessions_on_this_pc(self):
        b = self.bench()
        s = b.session()
        b.run(s)
        s.end()
        s2 = b.session()
        self.assertEqual(s2.scan(SERIAL, OEM).status, "retest_needs_confirm")

    def test_recipe_change_between_attempts_keeps_each_snapshot(self):
        b = self.bench()
        s = b.session()
        b.run(s, *serial(1))
        b.svc.save_recipe({"low": 56.9, "warning": 80})
        b.run(s, *serial(2))
        a = s.attempts()
        self.assertEqual((a[0]["recipe"]["low"], a[1]["recipe"]["low"]), (56.8, 56.9))
        self.assertEqual((a[0]["recipe"]["warning"], a[1]["recipe"]["warning"]), (90, 80))

    def test_recipe_save_rejects_and_persists(self):
        b = self.bench()
        with self.assertRaises(ValueError) as e:
            b.svc.save_recipe({"low": 60})
        self.assertIn("Cutoff minimum", str(e.exception))
        self.assertEqual(b.svc.recipe().low, 56.8)
        b.svc.save_recipe({"count": 7})
        b2 = PdiService(b.tmp, load_factory=b._load, eic_factory=b._eic)
        self.addCleanup(b2.close)
        self.assertEqual(b2.recipe().count, 7)
        self.assertEqual(b2.recipe().low, 56.8)

    def test_coverage_pending_and_range_edits(self):
        b = self.bench()
        s = b.session(first=1, last=5)
        b.run(s, *serial(1))
        b.run(s, *serial(3))
        cov = s.coverage()
        self.assertEqual((cov["total"], cov["tested"], cov["pending"], cov["gaps"]), (5, 2, ["0002", "0004", "0005"], ["0002", "0004-0005"]))
        self.assertEqual(s.scan(*serial(7)).status, "out_of_range")
        s.edit_range(1, 8)
        self.assertEqual(s.scan(*serial(7)).status, "ok")
        with self.assertRaises(ValueError) as e:
            s.edit_range(4, 8)  # would exclude tested serials
        self.assertIn("inside the range", str(e.exception))
        self.assertEqual(s.range, (1, 8))
        row = b.svc.store.session(s.id)
        self.assertEqual(len(row["changes"]), 1)
        self.assertEqual(row["changes"][0]["from"], {"first": 1, "last": 5})
        self.assertEqual(row["changes"][0]["to"], {"first": 1, "last": 8})
        self.assertEqual((row["initial_first"], row["initial_last"]), (1, 5))
        self.assertEqual(s.coverage()["original_total"], 5)
        s.end()
        with self.assertRaises(ValueError):
            s.edit_range(1, 9)

    def test_both_serial_formats_in_separate_work_orders(self):
        b = self.bench()
        a = b.session(work_order="WO-S00479-1")
        c = b.session(work_order="WO-S00480-1", worklist=None)
        b.run(a, "25A712260001SB50AL", OEM)
        r = b.run(c, "25A712260001", "WO-S00480-1-001")
        self.assertEqual(r.result, "PASS")
        self.assertEqual(c.scan("25A712260001", "WO-S00480-1-001").status, "retest_needs_confirm")  # same-session retest of plain id

    def test_station_and_tool_version_in_payload(self):
        b = self.bench()
        b.svc.station = "BENCH-1"
        p = b.run(b.session()).to_dashboard_payload()
        self.assertEqual((p["station"], p["tool_version"]), ("BENCH-1", "test"))

    def test_check_instruments_is_read_only(self):
        b = self.bench()
        chk = b.svc.check_instruments("COM3", "COM4")
        self.assertTrue(chk.ok, chk.messages)
        self.assertEqual(b.loads[0].commands, [])
        self.assertFalse(b.loads[0].input_on)
        self.assertTrue(b.loads[0].closed and b.eics[0].closed)
        self.assertEqual(b.svc.instrument_ports(), ("COM3", "COM4"))
        self.assertFalse(b.svc.check_instruments("COM3", "COM3").ok)

    def test_check_instruments_reports_problems(self):
        b = self.bench(input_on_at_start=True)
        chk = b.svc.check_instruments("COM3", "COM4")
        self.assertFalse(chk.ok)
        self.assertTrue(any("ON" in m for m in chk.messages))
        b = self.bench(signature=(1, 2))
        self.assertFalse(b.svc.check_instruments("COM3", "COM4").load_ok)
        b = self.bench()
        b.eic_kw = {"fail": True}
        chk = b.svc.check_instruments("COM3", "COM4")
        self.assertTrue(chk.load_ok and not chk.eic_ok)


class BackupTests(PdiTestCase):
    def prep(self):
        b = self.bench()
        s = b.session()
        b.run(s, *serial(1))
        b.load_kw["collapse_a"] = None
        b.run(s, *serial(2))
        s.edit_range(1, 50)
        return b, s

    def test_backup_restore_roundtrip(self):
        b, s = self.prep()
        path = b.tmp / "backup.json"
        b.svc.export_backup(s.id, path)
        doc = json.loads(path.read_text())
        self.assertEqual(doc["format"], "LW-PDI-1")
        self.assertEqual(len(doc["session"]["runs"]), 2)
        b2 = self.bench()
        sid = b2.svc.import_backup(path)
        self.assertEqual(sid, s.id)
        orig, got = s.attempts(), b2.svc.session_by_id(sid).attempts()
        self.assertEqual([(a["id"], a["result"], a["recipe"], a["measurements"]) for a in orig],
                         [(a["id"], a["result"], a["recipe"], a["measurements"]) for a in got])
        for a, g in zip(orig, got):
            self.assertEqual(b.svc.store.reading_count(a["id"]), b2.svc.store.reading_count(g["id"]))
            self.assertEqual(b.svc.store.readings(a["id"]), b2.svc.store.readings(g["id"]))
        self.assertEqual(b2.svc.session_by_id(sid).range, (1, 50))
        self.assertEqual(b2.svc.store.session(sid)["changes"], b.svc.store.session(s.id)["changes"])
        self.assertEqual(b2.svc.session_by_id(sid).rows(), s.rows())

    def test_restore_is_idempotent_and_never_overwrites(self):
        b, s = self.prep()
        path = b.tmp / "backup.json"
        b.svc.export_backup(s.id, path)
        before = [(a["id"], a["result"]) for a in s.attempts()]
        n = b.svc.store.reading_count(s.attempts()[0]["id"])
        self.assertEqual(b.svc.import_backup(path), s.id)  # same machine: no-op
        self.assertEqual([(a["id"], a["result"]) for a in s.attempts()], before)
        self.assertEqual(b.svc.store.reading_count(s.attempts()[0]["id"]), n)
        b2 = self.bench()
        b2.svc.import_backup(path)
        b2.svc.import_backup(path)
        self.assertEqual(len(b2.svc.list_sessions()), 1)
        self.assertEqual(len(b2.svc.session_by_id(s.id).attempts()), 2)
        # tampered: same id but different attempts must not overwrite
        doc = json.loads(path.read_text())
        doc["session"]["runs"][0]["id"] = "2099-01-01T00:00:00.000Z"
        bad = b.tmp / "bad.json"
        bad.write_text(json.dumps(doc))
        with self.assertRaises(ValueError):
            b2.svc.import_backup(bad)
        self.assertEqual(len(b2.svc.session_by_id(s.id).attempts()), 2)

    def test_restore_rejects_garbage_and_open_wo_clash(self):
        b, s = self.prep()
        for text in ("not json", "{}", json.dumps({"format": "LW-PDI-1", "session": {"id": "x"}}),
                     json.dumps({"format": "other", "session": {}})):
            p = b.tmp / "g.json"
            p.write_text(text)
            with self.assertRaises(ValueError):
                b.svc.import_backup(p)
        path = b.tmp / "backup.json"
        b.svc.export_backup(s.id, path)
        doc = json.loads(path.read_text())
        doc["session"]["id"] = "2030-01-01T00:00:00.000Z"
        for r in doc["session"]["runs"]:
            r["session_id"] = doc["session"]["id"]
            r["id"] = r["id"] + "x"
        p = b.tmp / "clash.json"
        p.write_text(json.dumps(doc))
        with self.assertRaises(ValueError):
            b.svc.import_backup(p)  # an open session for the same WO and stage exists

    def test_backup_of_individual_mode(self):
        b = self.bench()
        s = b.session(mode="individual", work_order=None, first=None, last=None)
        b.run(s, "", "ABC-1")
        p = b.tmp / "i.json"
        b.svc.export_backup(s.id, p)
        b2 = self.bench()
        sid = b2.svc.import_backup(p)
        self.assertEqual(b2.svc.session_by_id(sid).mode, "individual")
        self.assertIsNone(b2.svc.session_by_id(sid).range)


if __name__ == "__main__":
    unittest.main()
