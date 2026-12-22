"""Background work for the test-report screens: network and file writes never run on the GUI thread, and the answer to an
older request is dropped. Also the one way these screens save a file."""
from __future__ import annotations

import threading
from pathlib import Path

from PySide6.QtCore import QObject, QStandardPaths, Signal
from PySide6.QtWidgets import QFileDialog

from . import test_reports_data as trd
from .session_page import _FetchJob

FILE_TYPES = {"pdf": "PDF (*.pdf)", "csv": "CSV (*.csv)"}


class LatestJobs(QObject):
    """start("report", work, done): `work` runs on a worker, `done(value, failure)` on the GUI thread. Starting the same
    slot again makes the earlier answer (and an earlier job that has not begun) count for nothing.

    The workers are daemon threads: an Ops that accepts a call and never answers must not keep a closed app, and its
    station lock, alive until the download times out."""
    _finished = Signal(str, int, object, object)

    def __init__(self, parent=None, threads=3):
        super().__init__(parent)
        self._room = threading.BoundedSemaphore(threads)
        self._writing = threading.Lock()
        self._generation, self._done, self._closing = {}, {}, False
        self._finished.connect(self._deliver)

    def start(self, slot, work, done, subject="this report"):
        if self._closing:
            return
        generation = self._generation[slot] = self._generation.get(slot, 0) + 1
        self._done[slot] = done

        def run():
            if self._closing or generation != self._generation.get(slot):
                return None, None   # replaced before it began; the answer is dropped anyway
            try:
                return work(), None
            except Exception as exc:
                return None, trd.failure_of(exc, subject)

        def deliver(result, _error):
            if self._closing:
                return
            value, failure = result
            self._finished.emit(slot, generation, value, failure)
        job, room = _FetchJob(run, deliver), self._room

        def worker():
            with room:
                job.run()
        threading.Thread(target=worker, name="test-reports-" + slot, daemon=True).start()

    def start_save(self, path, fetch, done, subject="this report"):
        """Slot "save": fetch the bytes, then write the file. Once closing has begun no write starts."""
        def work():
            data = fetch()
            with self._writing:
                return None if self._closing else trd.save_bytes(path, data)
        self.start("save", work, done, subject)

    def running(self, slot):
        return slot in self._done

    def cancel(self, slot):
        """Whatever is running for the slot no longer counts."""
        self._generation[slot] = self._generation.get(slot, 0) + 1
        self._done.pop(slot, None)

    def _deliver(self, slot, generation, value, failure):
        if self._closing or generation != self._generation.get(slot):
            return
        done = self._done.pop(slot, None)
        if done is not None:
            done(value, failure)

    def close(self):
        self._closing = True
        self._done.clear()
        if self._writing.acquire(timeout=5):    # a file being written is finished, not left half done
            self._writing.release()


def downloads_folder():
    places = QStandardPaths.StandardLocation
    folder = QStandardPaths.writableLocation(places.DownloadLocation) or QStandardPaths.writableLocation(places.DocumentsLocation)
    return Path(folder) if folder and Path(folder).is_dir() else Path.home()


def choose_path(parent, name, busy):
    """Where to save, or None when the operator cancels. While a test runs no save window opens, because it would cover
    the Stop button: the file goes to the Downloads folder under a new name."""
    if busy:
        return trd.free_path(downloads_folder(), name)
    extension = name.rsplit(".", 1)[-1]
    chosen, _ = QFileDialog.getSaveFileName(parent, "Save report", str(downloads_folder() / name), FILE_TYPES[extension])
    if not chosen:
        return None
    if chosen.lower().endswith("." + extension):
        return Path(chosen)
    # The window asked about overwriting the name as typed, not the name with the ending added.
    path = Path(chosen + "." + extension)
    return trd.free_path(path.parent, path.name)
