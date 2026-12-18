"""Build the debug bundle a bench sends to Ops. No Qt. Everything passes through redact; every file is capped."""
from __future__ import annotations

import csv
import io
import json
import platform
import sys
import zipfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

from . import applog, redact
from .version import RELEASE_DATE, VERSION

MAX_FILE_BYTES = 400 * 1024
MAX_TOTAL_BYTES = 1024 * 1024
LOG_LINES = 2000
MAX_ATTEMPT_ROWS = 200
MAX_READING_ROWS = 5000
MAX_NOTE_CHARS = 4000
CONTEXT_KEYS = ("work_order", "serial", "session_id", "attempt_id")
SETTINGS_ALLOWED = ("base_url", "station_name", "work_order_recipes")


@dataclass
class DebugSources:
    """Where the bundle reads from. All optional; a missing source just leaves its file out."""
    data_dir: Any = None
    dashboard_settings: Any = None                     # DashboardSettings
    store: Optional[Callable[[], Any]] = None          # () -> pdi Store or None
    onscreen: Optional[Callable[[], str]] = None       # () -> on-screen log text
    recipe: Optional[Callable[[], Any]] = None         # () -> PDI recipe dict or None
    ports: Optional[Callable[[], Any]] = None          # () -> instrument ports/devices (json-able)
    context: Optional[Callable[[], dict]] = None       # () -> default context (open session)
    client: Optional[Callable[[], Any]] = None         # () -> DashboardClient (raises ValueError when not configured)


_default = {"sources": None}


def register(sources):
    _default["sources"] = sources


def default_sources():
    return _default["sources"]


def _station(sources):
    try:
        return (sources.dashboard_settings.settings().get("station_name") or "").strip()
    except Exception:
        return ""


def _secrets(sources):
    try:
        key = sources.dashboard_settings.api_key()
    except Exception:
        key = None
    return (key,) if key else ()


def _cap(text, limit, name):
    """Keep the newest part of the text; say so at the top when the start was cut."""
    data = text.encode("utf-8")
    if len(data) <= limit:
        return text
    tail = data[-limit:].decode("utf-8", errors="ignore")
    cut = tail.find("\n")
    if 0 <= cut < 2000:
        tail = tail[cut + 1:]
    return f"[{name}: older content removed, the newest {len(tail.encode('utf-8'))} bytes are kept]\n" + tail


def _clean_context(context):
    out = {}
    for key in CONTEXT_KEYS:
        value = (context or {}).get(key)
        if value not in (None, ""):
            out[key] = redact.redact(str(value))[:120]
    return out


def _json(value):
    return json.dumps(value, indent=2, ensure_ascii=False, default=str, sort_keys=True)


def _csv(rows, fields):
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(fields)
    for row in rows:
        writer.writerow([_cell(row.get(f)) for f in fields])
    return out.getvalue()


def _cell(value):
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)
    return "" if value is None else value


def _system(sources, station):
    info = {"os": platform.platform(), "python": sys.version.split()[0], "app_version": VERSION,
            "release_date": RELEASE_DATE, "station_name": station}
    try:
        info["work_order_recipes_setting"] = "on" if sources.dashboard_settings.work_order_recipes() else "off"
    except Exception:
        info["work_order_recipes_setting"] = "unknown"
    for name in ("ports", "recipe"):
        provider = getattr(sources, name)
        if provider is None:
            continue
        try:
            info["instrument_ports" if name == "ports" else "pdi_recipe_in_force"] = provider()
        except Exception as exc:
            info[name + "_error"] = type(exc).__name__
    return redact.redact_obj(info)


def _settings(sources):
    try:
        values = dict(sources.dashboard_settings.settings())
        values["work_order_recipes"] = bool(sources.dashboard_settings.work_order_recipes())
        values["api_key_storage"] = sources.dashboard_settings.key_storage()
    except Exception:
        return None
    return {k: values[k] for k in values if k in SETTINGS_ALLOWED or k == "api_key_storage"}


def _session_files(sources, context):
    """session.json, attempts.csv, readings.csv from the PDI records, scoped to the serial when one is given."""
    try:
        store = sources.store() if sources.store else None
    except Exception:
        store = None
    if store is None:
        return {}
    serial = context.get("serial")
    sid = context.get("session_id")
    aid = context.get("attempt_id")
    attempts = []
    try:
        if aid:
            one = store.attempt(aid)
            if one:
                attempts, sid = [one], sid or one["session_id"]
        if not attempts and sid:
            attempts = store.attempts(sid)
        if serial and not aid:
            attempts = [a for a in attempts if serial in (a.get("serial"), a.get("oem"))]
            if not attempts:
                last = store.last_for_serial(serial)
                if last:
                    attempts, sid = [last], sid or last["session_id"]
        if not sid and not attempts:
            return {}
        session = store.session(sid) if sid else None
    except Exception:
        return {}
    files = {}
    if session:
        session = dict(session)
        session.pop("worklist", None)  # the full serial list is large and not needed
        files["session.json"] = _json(redact.redact_obj(session))
    attempts = attempts[-MAX_ATTEMPT_ROWS:]
    fields = ["id", "session_id", "seq", "serial", "oem", "attempt_no", "retest", "status", "result", "reasons",
              "warnings", "measurements", "details", "simulation", "shutdown_verified", "interrupted",
              "started_at", "finished_at"]
    files["attempts.csv"] = _csv(attempts, fields)
    chosen = next((a for a in reversed(attempts) if aid and a["id"] == aid), attempts[-1] if attempts else None)
    if chosen:
        try:
            readings = store.readings(chosen["id"])
        except Exception:
            readings = []
        note = ""
        if len(readings) > MAX_READING_ROWS:
            note = f"# only the last {MAX_READING_ROWS} of {len(readings)} readings are kept\n"
            readings = readings[-MAX_READING_ROWS:]
        keys = []
        for row in readings:
            for k in row:
                if k not in keys:
                    keys.append(k)
        files["readings.csv"] = note + f"# attempt {chosen['id']} serial {chosen['serial']}\n" + _csv(readings, keys)
    return files


def build_bundle(note, context, now, sources=None):
    """Return {"station","app_version","note","context","files"}. `now` is a timezone-aware datetime."""
    sources = sources or default_sources() or DebugSources()
    secrets = _secrets(sources)
    station = redact.redact(_station(sources), secrets)
    context = _clean_context(context)
    note = redact.redact((note or "").strip(), secrets)[:MAX_NOTE_CHARS]
    raw = {}
    path = None
    if sources.data_dir is not None:
        path = applog.log_path(sources.data_dir)
    lines = applog.read_tail(LOG_LINES, path)
    if lines:
        raw["app.log"] = "\n".join(lines) + "\n"
    if sources.onscreen is not None:
        try:
            text = sources.onscreen()
        except Exception:
            text = ""
        if text and text.strip():
            raw["onscreen.log"] = text if text.endswith("\n") else text + "\n"
    raw["system.json"] = _json(_system(sources, station) | {"report_created": now.isoformat(timespec="seconds")})
    settings = _settings(sources)
    if settings is not None:
        raw["settings.json"] = _json(settings)
    raw.update(_session_files(sources, context))
    files = {name: redact.redact(_cap(text, MAX_FILE_BYTES, name), secrets) for name, text in raw.items()}
    _fit_total(files)
    return {"station": station, "app_version": VERSION, "note": note, "context": context, "files": files}


def _fit_total(files):
    """Shrink the biggest files (newest part kept) until the sum fits the total cap."""
    def total():
        return sum(len(t.encode("utf-8")) for t in files.values())
    guard = 0
    while total() > MAX_TOTAL_BYTES and guard < 20:
        name = max(files, key=lambda n: len(files[n].encode("utf-8")))
        size = len(files[name].encode("utf-8"))
        keep = max(1024, size - (total() - MAX_TOTAL_BYTES) - 512)
        files[name] = _cap(files[name], min(keep, size - 1), name)
        guard += 1


def file_sizes(bundle):
    return {name: len(text.encode("utf-8")) for name, text in bundle["files"].items()}


def summary_text(bundle):
    parts = [f"{name}  ({size / 1024:.1f} KB)" for name, size in file_sizes(bundle).items()]
    return "\n".join(parts)


def save_zip(bundle, folder, now):
    """Write the report as a zip in `folder`; returns the path. The zip has the note and context as report.json."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    stamp = now.strftime("%Y%m%d-%H%M%S")
    station = "".join(c if c.isalnum() or c in "-_" else "_" for c in bundle.get("station") or "station")[:40]
    path = folder / f"debug-report-{station}-{stamp}.zip"
    head = {k: bundle[k] for k in ("station", "app_version", "note", "context")}
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("report.json", _json(head))
        for name, text in bundle["files"].items():
            archive.writestr(name, text)
    return path
