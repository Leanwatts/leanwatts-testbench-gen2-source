"""Rolling log file for this station. Every line carries version, station and time, and passes through redact."""
from __future__ import annotations

import logging
import sys
import threading
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

from . import redact
from .version import VERSION

LOG_DIR_NAME = "logs"
LOG_FILE = "leanwatts-testbench.log"
MAX_BYTES = 1_000_000
BACKUPS = 5
ONSCREEN = logging.getLogger("leanwatts.onscreen")
PHASE = logging.getLogger("leanwatts.phase")
_state = {"handler": None, "path": None, "station": lambda: "", "hooks": None}


class _Formatter(logging.Formatter):
    def format(self, record):
        now = time.monotonic()
        if now - _state.get("station_at", -99) > 5:  # the station name is read at most every 5 seconds
            try:
                _state["station_cached"] = _state["station"]() or "-"
            except Exception:
                _state["station_cached"] = "-"
            _state["station_at"] = now
        station = _state["station_cached"]
        record.station = str(station).replace(" ", "_")
        record.app_version = VERSION
        return redact.redact(super().format(record))


def log_path(data_dir):
    return Path(data_dir) / LOG_DIR_NAME / LOG_FILE


def current_path():
    return _state["path"]


def setup(data_dir, station=lambda: "", *, level=logging.INFO, max_bytes=MAX_BYTES, backups=BACKUPS):
    """Attach the rolling file handler to the root logger once; a second call only updates the station name."""
    _state["station"] = station if callable(station) else (lambda: station)
    _state["station_at"] = -99
    if _state["handler"] is not None:
        return _state["path"]
    path = log_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(path, maxBytes=max_bytes, backupCount=backups, encoding="utf-8")
    handler.setFormatter(_Formatter("%(asctime)s v%(app_version)s [%(station)s] %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.addHandler(handler)
    if root.level == logging.NOTSET or root.level > level:
        root.setLevel(level)
    _state.update(handler=handler, path=path)
    _install_hooks()
    logging.getLogger("leanwatts").info("Application log started")
    return path


def shutdown():
    """Detach and close the handler (tests, and a clean exit)."""
    handler, _state["handler"] = _state["handler"], None
    if handler is not None:
        logging.getLogger().removeHandler(handler)
        handler.close()
    hooks, _state["hooks"] = _state["hooks"], None
    if hooks:
        sys.excepthook, threading.excepthook = hooks


def _install_hooks():
    previous = (sys.excepthook, threading.excepthook)
    _state["hooks"] = previous

    def on_exception(kind, value, trace):
        logging.getLogger("leanwatts.crash").critical("Uncaught exception", exc_info=(kind, value, trace))
        previous[0](kind, value, trace)

    def on_thread_exception(args):
        name = args.thread.name if args.thread else "?"
        logging.getLogger("leanwatts.crash").critical("Uncaught exception in thread %s", name,
                                                      exc_info=(args.exc_type, args.exc_value, args.exc_traceback))
        previous[1](args)

    sys.excepthook = on_exception
    threading.excepthook = on_thread_exception


def onscreen(text):
    """One line shown in the on-screen log."""
    ONSCREEN.info("%s", text)


def phase(name, state):
    PHASE.info("phase %s -> %s", name, state)


def read_tail(max_lines=2000, path=None):
    """The newest lines of the rolling log (older rotated files are used when the current one is short)."""
    path = Path(path) if path is not None else _state["path"]
    if path is None:
        return []
    lines = []
    files = [path] + [Path(str(path) + "." + str(n)) for n in range(1, BACKUPS + 1)]
    for file in files:  # newest first
        try:
            chunk = file.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        lines = chunk + lines
        if len(lines) >= max_lines:
            break
    return lines[-max_lines:]
