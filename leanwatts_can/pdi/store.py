"""SQLite storage for PDI sessions, attempts, readings, recipe snapshots and range changes (stdlib only)."""
from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions(
  id TEXT PRIMARY KEY, mode TEXT NOT NULL, work_order TEXT, stage TEXT NOT NULL,
  operator TEXT NOT NULL, range_first INTEGER, range_last INTEGER,
  initial_first INTEGER, initial_last INTEGER, changes TEXT NOT NULL DEFAULT '[]',
  worklist TEXT, created_at TEXT NOT NULL, ended_at TEXT, simulation INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS attempts(
  id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES sessions(id), seq INTEGER NOT NULL UNIQUE,
  serial TEXT NOT NULL, oem TEXT, attempt_no INTEGER NOT NULL, retest INTEGER NOT NULL DEFAULT 0,
  previous_result TEXT, previous_attempt_id TEXT, status TEXT NOT NULL, result TEXT,
  reasons TEXT NOT NULL DEFAULT '[]', warnings TEXT NOT NULL DEFAULT '[]',
  measurements TEXT NOT NULL DEFAULT '{}', details TEXT NOT NULL DEFAULT '{}', recipe TEXT NOT NULL,
  simulation INTEGER NOT NULL DEFAULT 0, shutdown_verified INTEGER NOT NULL DEFAULT 0,
  interrupted INTEGER NOT NULL DEFAULT 0, started_at TEXT NOT NULL, finished_at TEXT, operator TEXT);
CREATE INDEX IF NOT EXISTS attempts_session ON attempts(session_id, seq);
CREATE INDEX IF NOT EXISTS attempts_oem ON attempts(oem,seq);
CREATE INDEX IF NOT EXISTS attempts_serial ON attempts(serial);
CREATE TABLE IF NOT EXISTS readings(
  attempt_id TEXT NOT NULL REFERENCES attempts(id), idx INTEGER NOT NULL, data TEXT NOT NULL,
  PRIMARY KEY(attempt_id, idx));
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
"""
_JSON_S = ("operator", "changes", "worklist")
_JSON_A = ("reasons", "warnings", "measurements", "details", "recipe", "operator")


def _dump(v):
    return json.dumps(v, separators=(",", ":"), allow_nan=False, default=str)


class Store:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.db = sqlite3.connect(str(self.path), check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript(SCHEMA)

    def close(self):
        with self._lock:
            self.db.close()

    # -------------------------------------------------------------- helpers
    @staticmethod
    def _srow(r):
        if r is None:
            return None
        d = dict(r)
        for k in _JSON_S:
            d[k] = json.loads(d[k]) if d.get(k) else (None if k == "worklist" else [] if k == "changes" else {})
        d["simulation"] = bool(d["simulation"])
        return d

    @staticmethod
    def _arow(r):
        d = dict(r)
        for k in _JSON_A:
            d[k] = json.loads(d[k]) if d.get(k) else None
        for k in ("retest", "simulation", "shutdown_verified", "interrupted"):
            d[k] = bool(d[k])
        return d

    # ------------------------------------------------------------------ meta
    def get_meta(self, key):
        with self._lock:
            row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
            return row["value"] if row else None

    def set_meta(self, key, value):
        with self._lock:
            self.db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", (key, value))

    # -------------------------------------------------------------- sessions
    def insert_session(self, s: dict):
        with self._lock:
            self.db.execute(
                "INSERT INTO sessions(id,mode,work_order,stage,operator,range_first,range_last,initial_first,"
                "initial_last,changes,worklist,created_at,ended_at,simulation) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (s["id"], s["mode"], s.get("work_order"), s["stage"], _dump(s["operator"]), s.get("range_first"),
                 s.get("range_last"), s.get("initial_first"), s.get("initial_last"), _dump(s.get("changes", [])),
                 _dump(s["worklist"]) if s.get("worklist") is not None else None, s["created_at"],
                 s.get("ended_at"), int(bool(s.get("simulation")))))

    def session(self, sid):
        with self._lock:
            return self._srow(self.db.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone())

    def sessions(self):
        with self._lock:
            return [self._srow(r) for r in self.db.execute("SELECT * FROM sessions ORDER BY created_at DESC")]

    def update_session(self, sid, **fields):
        cols, vals = [], []
        for k, v in fields.items():
            cols.append(f"{k}=?")
            vals.append(_dump(v) if k in _JSON_S and v is not None else v)
        with self._lock:
            self.db.execute(f"UPDATE sessions SET {','.join(cols)} WHERE id=?", (*vals, sid))

    def open_wo_session(self, work_order, stage=None):
        """The open session for a work order. Stage is ignored: there is one PDI per work order now."""
        with self._lock:
            r = self.db.execute("SELECT id FROM sessions WHERE mode='wo' AND ended_at IS NULL AND upper(work_order)=upper(?)",
                                (work_order,)).fetchone()
            return r["id"] if r else None

    # -------------------------------------------------------------- attempts
    def next_seq(self):
        with self._lock:
            r = self.db.execute("SELECT COALESCE(MAX(seq),0)+1 AS n FROM attempts").fetchone()
            return r["n"]

    def insert_attempt(self, a: dict):
        """Commit the open attempt (status 'open') BEFORE any load command."""
        with self._lock:
            self.db.execute(
                "INSERT INTO attempts(id,session_id,seq,serial,oem,attempt_no,retest,previous_result,previous_attempt_id,"
                "status,result,reasons,warnings,measurements,details,recipe,simulation,shutdown_verified,interrupted,"
                "started_at,finished_at,operator) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (a["id"], a["session_id"], a["seq"], a["serial"], a.get("oem"), a["attempt_no"], int(bool(a.get("retest"))),
                 a.get("previous_result"), a.get("previous_attempt_id"), a["status"], a.get("result"),
                 _dump(a.get("reasons", [])), _dump(a.get("warnings", [])), _dump(a.get("measurements", {})),
                 _dump(a.get("details", {})), _dump(a["recipe"]), int(bool(a.get("simulation"))),
                 int(bool(a.get("shutdown_verified"))), int(bool(a.get("interrupted"))), a["started_at"],
                 a.get("finished_at"), _dump(a.get("operator")) if a.get("operator") is not None else None))

    def finish_attempt(self, aid, **f):
        cols, vals = [], []
        for k, v in f.items():
            cols.append(f"{k}=?")
            vals.append(_dump(v) if k in _JSON_A else int(v) if isinstance(v, bool) else v)
        with self._lock:
            self.db.execute(f"UPDATE attempts SET {','.join(cols)} WHERE id=?", (*vals, aid))

    def attempt(self, aid):
        with self._lock:
            r = self.db.execute("SELECT * FROM attempts WHERE id=?", (aid,)).fetchone()
            return self._arow(r) if r else None

    def attempts(self, sid):
        with self._lock:
            return [self._arow(r) for r in self.db.execute("SELECT * FROM attempts WHERE session_id=? ORDER BY seq", (sid,))]

    def last_for_oem(self, oem):
        with self._lock:
            row = self.db.execute("SELECT * FROM attempts WHERE oem=? ORDER BY seq DESC LIMIT 1", (oem,)).fetchone()
            return self._arow(row) if row else None

    def last_for_serial(self, serial):
        """Latest attempt for a full serial in any session on this PC (cross-station detection is unavailable)."""
        with self._lock:
            r = self.db.execute("SELECT * FROM attempts WHERE serial=? ORDER BY seq DESC LIMIT 1", (serial,)).fetchone()
            return self._arow(r) if r else None

    def add_reading(self, aid, idx, data: dict):
        with self._lock:
            self.db.execute("INSERT OR REPLACE INTO readings(attempt_id,idx,data) VALUES(?,?,?)", (aid, idx, _dump(data)))

    def readings(self, aid):
        with self._lock:
            return [json.loads(r["data"]) for r in
                    self.db.execute("SELECT data FROM readings WHERE attempt_id=? ORDER BY idx", (aid,))]

    def reading_count(self, aid):
        with self._lock:
            return self.db.execute("SELECT COUNT(*) AS n FROM readings WHERE attempt_id=?", (aid,)).fetchone()["n"]

    def recover_open(self, now_iso):
        """Attempts found open at start are marked REVIEW (never resumed, never auto-started)."""
        with self._lock:
            ids = [r["id"] for r in self.db.execute("SELECT id FROM attempts WHERE status='open'")]
            for aid in ids:
                a = self.attempt(aid)
                self.finish_attempt(aid, status="done", result="REVIEW", interrupted=True, finished_at=now_iso,
                                    reasons=(a["reasons"] or []) + ["Interrupted: the application closed during this attempt. "
                                                                   "Verify the load is OFF and retest."])
            return ids

    def interrupted(self):
        with self._lock:
            return [self._arow(r) for r in self.db.execute("SELECT * FROM attempts WHERE interrupted=1 ORDER BY seq")]

    # ---------------------------------------------------------------- import
    def import_session(self, s: dict, attempts: list):
        """Atomic insert of a session with attempts and readings; raises sqlite3.IntegrityError on a clash."""
        with self._lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                self.insert_session(s)
                for a in attempts:
                    rd = a.pop("readings", [])
                    a["seq"] = self.next_seq()
                    self.insert_attempt(a)
                    for i, row in enumerate(rd):
                        self.add_reading(a["id"], i, row)
                self.db.execute("COMMIT")
            except Exception:
                self.db.execute("ROLLBACK")
                raise

