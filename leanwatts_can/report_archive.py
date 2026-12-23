"""Report files of the PDI sessions, queued for Ops, which keeps them for the long term in its Drive archive (asked by
the owner, 2026-12-23). Files only: no network, no instruments, no Google account on the bench.

``PdiService.save_reports`` rewrites one set of cumulative files after every attempt. ``ReportArchiver`` looks at those
folders and queues a snapshot of what changed: when a session ends, otherwise at most every two hours per folder, and
once after the app starts. The first start therefore also queues the reports already on this bench.

Nothing here is the only copy. The files stay in the reports folder, so whatever is not queued now is found later.
"""
from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import logging
import os
import re
import threading
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from .outbox import SCHEMA as OUTBOX_SCHEMA
from .outbox import Outbox, _atomic_write
from .pdi.report_files import FILES_LOCK

log = logging.getLogger(__name__)

STATE_SCHEMA = "leanwatts-report-archive/1"
MAX_FILE_BYTES = 8 * 1024 * 1024            # raw, as Ops accepts it
MAX_ARCHIVE_PAYLOAD_BYTES = 12 * 1024 * 1024  # the same file as base64, with its description
SNAPSHOT_SECONDS = 2 * 3600                 # an open session's folder is queued at most this often
SCAN_SECONDS = 300
MAX_WAITING = 20                            # queued copies kept on disk; the rest waits in the reports folder
MAX_DEPTH = 4
SESSION_EVIDENCE = ("pdi_backup", "pdi_full_csv", "pdi_range_csv")
# "WO-S00479-1_Full.csv"; older versions wrote plain "Full.csv" in a folder per session.
KINDS = (("Full.csv", "pdi_full_csv"), ("Range.csv", "pdi_range_csv"), ("AKASA.xlsx", "pdi_akasa_xlsx"),
         ("Summary.html", "pdi_summary_html"))
BACKUP_PREFIX = "LW-PDI-1_"
_LEGACY = re.compile(r"_\d{8,14}_[0-9a-f]{12}$")
_DAY = re.compile(r"\d{4}-\d{2}-\d{2}|undated")


class ArchiveOutbox(Outbox):
    """The same queue with a larger payload. A sent item keeps its description but not the copy of the file."""

    def write_file(self, body, client_file_id, *, now=None):
        existing = self._find(client_file_id)
        if existing is not None:
            return existing
        now = self._clock() if now is None else now
        payload = {"schema": OUTBOX_SCHEMA, "client_report_id": client_file_id, "session_id": "",
                   "created_at": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now)), "body": body, "html": None}
        encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        if len(encoded) > MAX_ARCHIVE_PAYLOAD_BYTES:
            raise ValueError("The file is too large to queue.")
        self._forget("pending", client_file_id)
        _atomic_write(self._path("pending", client_file_id), encoded)
        state = dict(self._state_defaults(client_file_id, payload, now), serial=body["filename"])
        _atomic_write(self._path("pending", client_file_id, ".state.json"),
                      json.dumps(state, ensure_ascii=False).encode("utf-8"))
        return self._item("pending", client_file_id)

    def mark_sent(self, item, result=None, now=None):
        sent = super().mark_sent(item, result, now)
        path = self._path("sent", item.client_report_id)
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            payload["body"].pop("content_base64", None)
            self._forget("sent", item.client_report_id)
            _atomic_write(path, json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        except (OSError, ValueError, KeyError, AttributeError):
            pass    # it was sent; only the disk space is not freed
        return sent


def file_kind(name):
    if name.startswith("."):
        return None
    if name.startswith(BACKUP_PREFIX) and name.endswith(".json"):
        return "pdi_backup"
    return next((kind for ending, kind in KINDS if name == ending or name.endswith("_" + ending)), None)


def client_file_id(name, sha256):
    return "file-" + hashlib.sha256(f"{name}\n{sha256}".encode("utf-8")).hexdigest()[:48]


def fingerprint(kind, data):
    """What the file says, without what changes on every save: the time of the export in a backup, and the times inside
    an xlsx. Rewriting the same results is not a new version."""
    try:
        if kind == "pdi_backup":
            document = json.loads(data.decode("utf-8"))
            document.pop("exported_at", None)
            data = json.dumps(document, sort_keys=True).encode("utf-8")
        elif kind == "pdi_akasa_xlsx":
            with zipfile.ZipFile(io.BytesIO(data)) as book:
                data = json.dumps(sorted((i.filename, i.CRC, i.file_size) for i in book.infolist())).encode("utf-8")
    except (ValueError, AttributeError, zipfile.BadZipFile):
        pass
    return hashlib.sha256(data).hexdigest()


class ReportArchiver:
    """``step`` runs on the archive service's worker thread, one folder at a time; ``request`` on the GUI thread."""

    def __init__(self, reports_root, state_path, outbox, *, station_name=lambda: "", tool_version="", clock=time.time):
        self.root, self.state_path, self.outbox = Path(reports_root), Path(state_path), outbox
        self._station_name, self._tool_version, self._clock = station_name, tool_version, clock
        self._guard = threading.Lock()
        self._forced, self._todo = [], []
        self._scanned_at = None     # None: not since the app started
        self._state = self._load_state()

    # ------------------------------------------------------------------ state
    def _load_state(self):
        try:
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
            if isinstance(state, dict) and state.get("schema") == STATE_SCHEMA and isinstance(state.get("files"), dict) \
                    and isinstance(state.get("folders"), dict):
                return state
        except (OSError, ValueError):
            pass
        # Lost or damaged: everything is looked at again. The outbox still knows what it holds by file id.
        return {"schema": STATE_SCHEMA, "files": {}, "folders": {}}

    def _save_state(self):
        _atomic_write(self.state_path, json.dumps(self._state, ensure_ascii=False).encode("utf-8"))

    def _key(self, path):
        return path.relative_to(self.root).as_posix()

    def too_large(self):
        """How many report files cannot be archived because of their size."""
        return sum(1 for entry in list(self._state["files"].values()) if entry.get("too_large"))

    # ------------------------------------------------------------------ what to look at
    def request(self, folder):
        """A session ended: queue its folder at the next step, whatever was queued before."""
        with self._guard:
            folder = Path(folder)
            if folder not in self._forced:
                self._forced.append(folder)

    def _files(self, folder):
        """[(path, kind, signature)] of one report folder and its backups."""
        found = []
        for place in (folder, folder / "_backup"):
            if not place.resolve().is_relative_to(self.root.resolve()):
                raise ValueError("Report folder outside reports root")
            try:
                with os.scandir(place) as entries:
                    for entry in entries:
                        kind = file_kind(entry.name)
                        if kind and entry.is_file(follow_symlinks=False):
                            status = os.stat(entry.path)
                            found.append((Path(entry.path), kind, [status.st_mtime_ns, status.st_size]))
            except FileNotFoundError:
                continue
        return sorted(found, key=lambda item: item[0].name)

    def _folders(self):
        for place, names, _files in os.walk(self.root):
            place = Path(place)
            if len(place.relative_to(self.root).parts) >= MAX_DEPTH:
                names[:] = []
            if "_backup" in names:
                names.remove("_backup")
            names.sort()
            if place != self.root:
                yield place

    def _changed(self, files):
        known = self._state["files"]
        return any((known.get(self._key(path)) or {}).get("signature") != signature for path, _kind, signature in files)

    def _due(self, now, starting):
        due = []
        for folder in self._folders():
            last = self._state["folders"].get(self._key(folder))
            waited = not isinstance(last, (int, float)) or not 0 <= now - last < SNAPSHOT_SECONDS
            try:
                if (starting or waited) and self._changed(self._files(folder)):
                    due.append(folder)
            except (OSError, ValueError):
                continue
        return due

    def _next(self, now):
        with self._guard:
            if self._forced:
                return self._forced.pop(0)
        if not self._todo and (self._scanned_at is None or not 0 <= now - self._scanned_at < SCAN_SECONDS):
            self._todo = self._due(now, self._scanned_at is None)
            self._scanned_at = now
        return self._todo.pop(0) if self._todo else None

    # ------------------------------------------------------------------ one folder
    def step(self, now=None):
        """Queue what changed in the next folder. Returns whether a folder was handled, so the caller asks again."""
        now = self._clock() if now is None else now
        if len(self.outbox.pending_items()) >= MAX_WAITING:
            return False
        folder = self._next(now)
        if folder is None:
            return False
        try:
            self._archive(folder, now)
        except (OSError, ValueError) as exc:
            log.warning("Report folder not queued for the archive: %s", type(exc).__name__)
        return True

    def _archive(self, folder, now):
        folder.relative_to(self.root)       # ValueError for a folder that is not one of ours
        read = []
        incomplete = False
        for path, kind, signature in self._files(folder):
            key = self._key(path)
            known = self._state["files"].get(key) or {}
            # Unchanged CSVs and backups can still disqualify a newly written summary.
            if known.get("signature") == signature and kind not in SESSION_EVIDENCE:
                continue
            if signature[1] > MAX_FILE_BYTES:
                if not known.get("too_large"):
                    log.warning("A report file is over 8 MiB and cannot be archived (%s).", kind)
                self._state["files"][key] = {"signature": signature, "fingerprint": "", "too_large": True}
                incomplete |= kind in SESSION_EVIDENCE
                continue
            try:
                with FILES_LOCK:    # Windows cannot replace a file that is open here
                    with path.open("rb") as stream:
                        data = stream.read(MAX_FILE_BYTES + 1)
                    status = os.stat(path)
                    if len(data) > MAX_FILE_BYTES or [status.st_mtime_ns, status.st_size] != signature:
                        raise OSError("Report changed during archive scan")
            except OSError:
                incomplete |= kind in SESSION_EVIDENCE
                continue            # in use or gone: looked at again at the next scan
            read.append((path, key, kind, [status.st_mtime_ns, status.st_size], data))
        work_order, held_back = self._about(folder, read)
        slots = MAX_WAITING - len(self.outbox.pending_items())
        queued = False
        for path, key, kind, signature, data in read:
            if incomplete and kind != "pdi_backup":
                continue  # retry when the evidence is readable, without marking these files archived
            mark = fingerprint(kind, data)
            known = self._state["files"].get(key) or {}
            if known.get("fingerprint") != mark and key not in held_back:
                if slots <= 0:
                    # Leave unqueued versions unmarked so a restart can resume this folder too.
                    self.request(folder)
                    break
                self._queue(path.name if "_" in path.name else f"{folder.name}_{path.name}", kind, data, signature, work_order, now)
                slots -= 1
                queued = True
            self._state["files"][key] = {"signature": signature, "fingerprint": mark}
        if queued:
            self._state["folders"][self._key(folder)] = now
        self._save_state()      # after the queue: a crash in between only finds the same file ids again

    def _about(self, folder, read):
        """(work order or None, keys of the files that hold simulated results). The cumulative files mix the sessions of a folder,
        so one simulated session keeps them all back; the real sessions of it still go out in their own backups."""
        sessions, held_back = [], set()
        for _path, key, kind, _signature, data in read:
            if kind != "pdi_backup":
                continue
            try:
                session = json.loads(data.decode("utf-8"))["session"]
                simulated = bool(session.get("simulation")) or any(
                    run.get("simulation") or run.get("result") == "SIMULATION"
                    for run in session.get("runs", []))
                sessions.append(session)
            except (ValueError, KeyError, TypeError, AttributeError):
                simulated = True    # not a readable backup of this app
            if simulated:
                held_back.add(key)
        mixed = bool(held_back)
        names = [s.get("work_order") for s in sessions if s.get("mode") == "wo"]
        for _path, _key, kind, _signature, data in read:
            if kind not in ("pdi_full_csv", "pdi_range_csv"):
                continue
            rows = csv.DictReader(io.StringIO(data.decode("utf-8-sig", "replace"), newline=""))
            try:
                for row in rows:
                    if not names and row.get("Work order"):
                        names.append(row["Work order"])
                    if (str(row.get("Simulation")).strip().lower() in ("true", "1", "yes")
                            or any(row.get(col) == "SIMULATION" for col in ("Result", "Latest result", "Previous result"))):
                        mixed = True
                        break
            except csv.Error:
                mixed = True
        if mixed:
            held_back |= {key for _path, key, kind, _signature, _data in read if kind != "pdi_backup"}
        name = next((n.strip() for n in names if isinstance(n, str) and n.strip()), "")
        if not name and not sessions and not _DAY.fullmatch(folder.name):
            name = _LEGACY.sub("", folder.name)
        return (None if name in ("", "Individual") else name[:80]), held_back

    def _queue(self, name, kind, data, signature, work_order, now):
        digest = hashlib.sha256(data).hexdigest()
        ending = Path(name).suffix
        name = Path(name).stem[:160 - len(ending)] + ending
        self.outbox.write_file({
            "work_order": work_order, "serial": None, "kind": kind, "filename": name, "sha256": digest,
            "content_base64": base64.b64encode(data).decode("ascii"), "station": self._station_name() or None,
            "tool_version": self._tool_version or None,
            "created_at": datetime.fromtimestamp(signature[0] / 1e9, timezone.utc).isoformat(timespec="seconds"),
        }, client_file_id(name, digest), now=now)
