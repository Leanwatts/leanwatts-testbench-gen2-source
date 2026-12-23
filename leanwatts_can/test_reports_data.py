"""Test reports from Ops: check the answers, and turn them into the words and rows the screens show.

Pure Python, no Qt, no network, nothing written except a file the operator asked to save. Results, limits, counts,
order and suggestions are decided by Ops; nothing here works them out again (asked by the owner, 2026-12-22).
"""
from __future__ import annotations

import math
import os
import re
import tempfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from .dashboard_client import DashboardError
from .serial_numbers import split_serial_parts
from .work_order_list import valid_reference
from .work_order_list import _clean, _count, _stamp  # the same strict checks as the work-order list
from .worklist import normalise_scan

MAX_SERIALS = 5000
MAX_ATTEMPTS = 200
MAX_LINES = 50          # reasons, warnings, causes... of one attempt
DASH = "—"
RESULTS = ("pass", "fail", "review")
RESULT_TEXT = {"pass": "Pass", "fail": "Fail", "review": "Needs review", None: "Not tested"}
STATUS_KEY = {"pass": "PASS", "fail": "FAIL", "review": "REVIEW", None: "NOT_RUN"}   # theme.STATUS
SYMBOL = {"pass": "✔", "fail": "✖", "review": "◐", None: DASH}
FILTERS = (("all", "All"), ("pass", "Passed"), ("fail", "Failed"), ("review", "Needs review"), ("untested", "Not tested"))
COLUMNS = ("Serial", "Tested", "Bench", "Open-circuit V", "Cutoff V", "Peak A", "Result", "")
NOT_UNDERSTOOD = "Ops sent a report this app does not understand."


# ------------------------------------------------------------------ checks
def _number(value):
    """A finite number or None. Anything else is a bad row: a wrong number is never shown."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError("number")
    return float(value)


def _result(value, allowed=RESULTS + (None,)):
    if value is not None and not isinstance(value, str) or value not in allowed:
        raise ValueError("result")
    return value


def _serial(value):
    text = _clean(value, 161)
    if not text or len(text) > 160:
        raise ValueError("serial")
    return text


def _lines(value):
    if value is None:
        return ()
    if not isinstance(value, list):
        raise ValueError("lines")
    return tuple(t for t in (_clean(v, 500) for v in value[:MAX_LINES]) if t)


def _seq(value):
    return None if value is None else _count(value)


@dataclass(frozen=True)
class SerialRow:
    serial: str
    seq: int | None
    product: str
    result: str | None
    tested_at: str | None
    station: str
    ocv_v: float | None
    cutoff_v: float | None
    peak_a: float | None
    attempts: int
    reason: str
    is_buffer_stock: bool = False
    rejected: bool = False
    reworked: bool = False
    replaced_by_serial: str = ""


@dataclass(frozen=True)
class WorkOrderReport:
    wo_number: str
    order: str
    customer: str
    products: tuple
    as_of: str
    signed_off_at: str | None
    units: int
    tested: int
    passed: int
    failed: int
    review: int
    untested: int
    first_passed: int
    first_of: int
    first_pct: float | None
    rows: tuple
    skipped: int


def _parse_row(raw):
    if not isinstance(raw, dict):
        raise ValueError("row")
    return SerialRow(serial=_serial(raw.get("serial")), seq=_seq(raw.get("seq")), product=_clean(raw.get("product")),
                     result=_result(raw["result"]), tested_at=_stamp(raw.get("tested_at")), station=_clean(raw.get("station"), 120),
                     ocv_v=_number(raw.get("ocv_v")), cutoff_v=_number(raw.get("cutoff_v")), peak_a=_number(raw.get("peak_a")),
                     attempts=_count(raw.get("attempts", 0)), reason=_clean(raw.get("reason"), 500), **_flags(raw))


def _flags(raw):
    return {"is_buffer_stock": raw.get("is_buffer_stock") is True, "rejected": raw.get("rejected") is True,
            "reworked": raw.get("reworked") is True, "replaced_by_serial": _clean(raw.get("replaced_by_serial"), 160)}


def _signed_off(value):
    """When the work order was signed off. Extra information: a shape this app does not know is simply not shown."""
    try:
        return _stamp(value.get("signed_off_at")) if isinstance(value, dict) else None
    except ValueError:
        return None


def parse_work_order_report(payload):
    """The checked report, rows in the server's order. ValueError when the answer as a whole is not usable; a bad or
    repeated row is left out and counted in `skipped`."""
    try:
        number, summary, serials = payload["wo_number"], payload["summary"], payload["serials"]
        if not valid_reference(number) or not isinstance(serials, list):
            raise ValueError("report")
        counts = {k: _count(summary[k]) for k in ("units", "tested", "passed", "failed", "review", "untested")}
        first = summary["first_time_pass"]
        first_passed, first_of, pct = _count(first["passed"]), _count(first["of"]), _number(first["pct"])
        if any(n > counts["units"] for n in counts.values()) or first_passed > first_of or (pct is not None and not 0 <= pct <= 100):
            raise ValueError("counts")
        as_of = _stamp(payload["as_of"], required=True)
        products = _lines(payload.get("products"))
    except (KeyError, TypeError, ValueError, AttributeError):
        raise ValueError(NOT_UNDERSTOOD) from None
    rows, seen, skipped = [], set(), 0
    for raw in serials:
        try:
            row = _parse_row(raw)
        except (KeyError, TypeError, ValueError):
            row = None
        if row is None or row.serial.upper() in seen or len(rows) >= MAX_SERIALS:
            skipped += 1
            continue
        seen.add(row.serial.upper())
        rows.append(row)
    return WorkOrderReport(number.strip(), _clean(payload.get("order"), 40), _clean(payload.get("customer")), products, as_of,
                           _signed_off(payload.get("signoff")), **counts, first_passed=first_passed, first_of=first_of,
                           first_pct=pct, rows=tuple(rows), skipped=skipped)


@dataclass(frozen=True)
class Reading:
    label: str
    text: str           # "" = not measured
    limit: str          # "" = no pass limit
    result: str | None


@dataclass(frozen=True)
class Suggestion:
    title: str
    meaning: str
    causes: tuple
    steps: tuple
    same_in_work_order: int


@dataclass(frozen=True)
class Attempt:
    no: int
    of: int
    stage: str
    result: str
    recorded_at: str | None
    station: str
    operator: str
    tool_version: str
    session_id: str
    attempt_id: str
    readings: tuple
    reasons: tuple
    info: tuple
    warnings: tuple
    suggestion: Suggestion | None


@dataclass(frozen=True)
class SerialReport:
    serial: str
    akasa_serial: str
    wo_number: str
    customer: str
    product: str
    result: str | None
    has_eol_report: bool
    log_note: str
    attempts: tuple = field(default=())     # newest first
    skipped: int = 0
    is_buffer_stock: bool = False
    rejected: bool = False
    reworked: bool = False
    replaced_by_serial: str = ""


def _parse_reading(raw):
    label = _clean(raw["label"], 80)
    if not label:
        raise ValueError("label")
    return Reading(label, _clean(raw["text"], 80), _clean(raw["limit"], 80), _result(raw["result"], ("pass", "fail", None)))


def _parse_suggestion(raw):
    if raw is None:
        return None
    title = _clean(raw["title"], 300)
    if not title:
        raise ValueError("suggestion")
    same = raw.get("same_in_work_order")
    return Suggestion(title, _clean(raw.get("meaning"), 1000), _lines(raw.get("causes")), _lines(raw.get("steps")),
                      0 if same is None else _count(same))


def _parse_attempt(raw):
    name, number = _clean(raw.get("operator"), 120), _clean(raw.get("operator_employee_id"), 64)
    who = f"{name} ({number})" if name and number else name or number
    if not isinstance(raw["readings"], list):
        raise ValueError("readings")
    return Attempt(no=_count(raw["no"]), of=_count(raw["of"]), stage=_clean(raw.get("stage_label"), 60) or _clean(raw.get("stage"), 60),
                   result=_result(raw["result"], RESULTS), recorded_at=_stamp(raw.get("recorded_at")),
                   station=_clean(raw.get("station"), 120), operator=who, tool_version=_clean(raw.get("tool_version"), 40),
                   session_id=_clean(raw.get("session_id")), attempt_id=_clean(raw.get("attempt_id")),
                   readings=tuple(_parse_reading(r) for r in raw["readings"][:MAX_LINES]), reasons=_lines(raw.get("reasons")),
                   info=_lines(raw.get("info")), warnings=_lines(raw.get("warnings")), suggestion=_parse_suggestion(raw.get("suggestion")))


def parse_serial_report(payload):
    """The checked report of one serial. An attempt that cannot be read is left out and counted."""
    try:
        serial, result, attempts = _serial(payload["serial"]), _result(payload["result"]), payload["attempts"]
        if not isinstance(attempts, list):
            raise ValueError("attempts")
    except (KeyError, TypeError, ValueError, AttributeError):
        raise ValueError(NOT_UNDERSTOOD) from None
    good, skipped = [], max(0, len(attempts) - MAX_ATTEMPTS)
    for raw in attempts[:MAX_ATTEMPTS]:
        try:
            good.append(_parse_attempt(raw))
        except (KeyError, TypeError, ValueError, AttributeError):
            skipped += 1
    return SerialReport(serial=serial, akasa_serial=_clean(payload.get("akasa_serial"), 160), wo_number=_clean(payload.get("wo_number"), 40),
                        customer=_clean(payload.get("customer")), product=_clean(payload.get("product")), result=result,
                        has_eol_report=bool(payload.get("eol_report_id")), log_note=_clean(payload.get("log_note"), 300),
                        attempts=tuple(good), skipped=skipped, **_flags(payload))


# ------------------------------------------------------------------ list: filter, search, order
def _filter_key(row):
    return row.result or "untested"


def filter_counts(rows):
    counts = {key: 0 for key, _ in FILTERS}
    counts["all"] = len(rows)
    for row in rows:
        counts[_filter_key(row)] += 1
    return counts


def visible_rows(rows, which="all", search="", column=None, descending=False):
    """The rows to show. Without a sorted column they stay in the server's order; a missing value is always last."""
    needle = scanned_serial(search).upper()
    shown = [r for r in rows if (which == "all" or _filter_key(r) == which) and needle in r.serial.upper()]
    key = SORT_KEYS.get(column)
    if key is None:
        return shown
    known = [r for r in shown if key(r) is not None]
    return sorted(known, key=key, reverse=descending) + [r for r in shown if key(r) is None]


SORT_KEYS = {
    0: lambda r: [int(p) if i % 2 else p for i, p in enumerate(re.split(r"([0-9]+)", r.serial.upper()))],
    1: lambda r: datetime.fromisoformat(r.tested_at) if r.tested_at else None,
    2: lambda r: r.station.lower() or None,
    3: lambda r: r.ocv_v,
    4: lambda r: r.cutoff_v,
    5: lambda r: r.peak_a,
    6: lambda r: {"fail": 0, "review": 1, "pass": 2}.get(r.result),
}


def scanned_serial(text):
    """The serial in a scan. A link (a QR that opens the unit in Ops) gives its ?serial= or its last part; anything else
    goes through the app's own scan clean-up unchanged."""
    value = normalise_scan(str(text or "")[:2048])
    if value.lower().startswith(("https://", "http://")):
        try:
            link = urlsplit(value)
        except ValueError:
            return ""
        named = parse_qs(link.query).get("serial")
        value = normalise_scan(named[0] if named else unquote(link.path.rstrip("/").rsplit("/", 1)[-1]))
    return value


def serial_to_open(text, rows):
    """The serial Enter should open: an exact one from the list (any case), or any text with the shape of a serial.
    '' when the text is only something to search for."""
    value = scanned_serial(text)
    for row in rows:
        if value and row.serial.upper() == value.upper():
            return row.serial
    return value.upper() if split_serial_parts(value.upper()) else ""


# ------------------------------------------------------------------ words
def when(value):
    """'22 Dec 11:04' in this laptop's time, or a dash."""
    try:
        return datetime.fromisoformat(value).astimezone().strftime("%d %b %H:%M")
    except (TypeError, ValueError):
        return DASH


def value_text(value):
    return DASH if value is None else f"{value:.3f}"


def cells(row):
    return (row.serial, when(row.tested_at), row.station or DASH, value_text(row.ocv_v), value_text(row.cutoff_v),
            value_text(row.peak_a), result_text(row.result), "View report")


def result_text(result):
    return f"{SYMBOL[result]} {RESULT_TEXT[result]}" if result else RESULT_TEXT[None]


def flag_texts(item):
    """Plain words for a unit that is not an ordinary one."""
    out = []
    if item.rejected:
        out.append("Rejected")
    if item.replaced_by_serial:
        out.append("Replaced by " + item.replaced_by_serial)
    if item.reworked:
        out.append("Reworked")
    if item.is_buffer_stock:
        out.append("Buffer stock")
    return out


def row_tip(row):
    lines = [row.serial] + ([row.product] if row.product else [])
    if row.attempts:
        lines.append(f"{row.attempts} attempt{'' if row.attempts == 1 else 's'}")
    return "\n".join(lines + ([row.reason] if row.reason else []) + flag_texts(row))


def tiles(report):
    """(key, caption, value, small text) of the six tiles, in order."""
    pct = report.first_pct
    return (("tested", "Tested", str(report.tested), f"of {report.units}"), ("passed", "Passed", str(report.passed), ""),
            ("failed", "Failed", str(report.failed), ""), ("review", "Needs review", str(report.review), ""),
            ("untested", "Not tested yet", str(report.untested), ""),
            ("first", "First-time pass", DASH if pct is None else f"{pct:g}%", ""))


def headline(report):
    products = ", ".join(report.products[:3]) + (f" and {len(report.products) - 3} more" if len(report.products) > 3 else "")
    parts = [report.wo_number, report.customer, products, f"{report.units} unit{'' if report.units == 1 else 's'}"]
    if report.signed_off_at:
        parts.append("signed off " + when(report.signed_off_at))
    return " · ".join(p for p in parts if p)


def footer(report, shown):
    text = f"Showing {shown} of {len(report.rows)} serials."
    if report.skipped:
        text += f" {report.skipped} row{' was' if report.skipped == 1 else 's were'} left out: the data from Ops could not be read."
    return text


def unsent_text(pending, refused=0):
    parts = []
    if pending:
        parts.append("1 result on this bench is not sent to Ops yet." if pending == 1 else
                     f"{pending} results on this bench are not sent to Ops yet.")
    if refused:
        parts.append(f"{refused} {'was' if refused == 1 else 'were'} refused by Ops.")
    return " ".join(parts)


def unsent_files_text(pending, refused=0):
    parts = []
    if pending:
        parts.append("1 report file is waiting to be sent to the archive." if pending == 1 else
                     f"{pending} report files are waiting to be sent to the archive.")
    if refused:
        parts.append(f"{refused} report file{' was' if refused == 1 else 's were'} not archived: refused by Ops or over 8 MB.")
    return " ".join(parts)


def drive_folder(answer, work_order):
    """The Drive folder of a work order from Ops's answer, or ValueError with what to tell the operator. Only an address
    on drive.google.com is ever opened."""
    if answer.get("connected") is not True:
        raise ValueError("Ops is not connected to Google Drive yet. Ask an admin.")
    url = answer.get("folder_url")
    if not url:
        raise ValueError(f"The files of {work_order} are waiting to be saved in Drive. Try again later." if answer.get("files")
                         else f"No files of {work_order} are in Drive yet.")
    try:
        parts = urlsplit(url) if isinstance(url, str) and url.isascii() and url.isprintable() and "\\" not in url else None
        safe = parts is not None and parts.scheme == "https" and parts.netloc == "drive.google.com"
    except ValueError:
        safe = False
    if not safe:
        raise ValueError("Ops sent an address that is not a Google Drive folder. It was not opened.")
    return url


# ------------------------------------------------------------------ failures
@dataclass(frozen=True)
class Failure:
    kind: str   # setup, auth, network, not_deployed, not_found, bad_data, server
    text: str


def failure_of(exc, subject="this report"):
    """Plain words for why nothing came back."""
    if isinstance(exc, DashboardError):
        if exc.kind == "auth":
            return Failure("auth", "Ops refused this bench's key. Check it in Settings > Dashboard." if exc.status == 401 else
                           "Ops does not allow this bench's key to read test reports. Ask an admin.")
        if exc.kind == "network":
            return Failure("network", exc.message if exc.status else "No connection to Ops. Check this laptop's network.")
        if exc.kind == "not_deployed":
            return Failure("not_deployed", exc.message)
        if exc.kind == "not_found":
            return Failure("not_found", f"Ops does not have {subject}.")
        if exc.kind == "throttled":
            return Failure("throttled", "Ops is busy. Try again in a minute.")
        return Failure("server", exc.message)
    if isinstance(exc, NotSetUp):
        return Failure("setup", "Ops is not set up on this bench. " + str(exc))
    if isinstance(exc, OSError):
        return Failure("file", "The file could not be saved. Check the folder and the free space.")
    if isinstance(exc, ValueError):
        return Failure("bad_data", str(exc) or NOT_UNDERSTOOD)
    return Failure("server", "Something went wrong. Try again.")


class NotSetUp(ValueError):
    """The dashboard address or key is missing on this station."""


def client_from(provider):
    """The dashboard client, or NotSetUp with the settings page's own plain reason."""
    if provider is None:
        raise NotSetUp("See Settings > Dashboard.")
    try:
        return provider()
    except ValueError as exc:
        raise NotSetUp(str(exc)) from None


# ------------------------------------------------------------------ files
_RESERVED = re.compile(r"(?i)(con|prn|aux|nul|com[0-9]|lpt[0-9])(\..*)?")


def file_name(subject, extension):
    """'WO-S00473-test-report.pdf': safe on Windows whatever the serial or number holds."""
    stem = re.sub(r"[^A-Za-z0-9._-]+", "-", str(subject)).strip("-. ")[:100] or "report"
    if _RESERVED.fullmatch(stem):
        stem = "report-" + stem
    return f"{stem}-test-report.{extension}"


def free_path(folder, name):
    """A path that does not exist yet: name.pdf, name (2).pdf, ..."""
    path, n = Path(folder) / name, 2
    while path.exists():
        path = Path(folder) / f"{Path(name).stem} ({n}){Path(name).suffix}"
        n += 1
    return path


def save_bytes(path, data):
    """Whole file or nothing: written beside the target and moved into place."""
    path = Path(path)
    handle = tempfile.NamedTemporaryFile(dir=path.parent, delete=False, prefix=".", suffix=".tmp")
    temporary = Path(handle.name)
    try:
        with handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    return path
