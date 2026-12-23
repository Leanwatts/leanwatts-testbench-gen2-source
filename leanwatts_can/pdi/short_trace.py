"""M8437B observation-only short trace. A load record cannot certify CAN continuity."""
from dataclasses import dataclass
import csv
from io import StringIO
from itertools import groupby
from math import isfinite
from pathlib import Path

from .protection import short_evidence

SHORT_MODE = 0x3B1A
CV_MODE = 0x3B02


@dataclass(frozen=True)
class Reading:
    t: float
    v: float
    a: float
    input_on: bool
    short_active: bool
    cv: float | None
    unreg: bool


def _flag(value):
    if value not in ("True", "False"):
        raise ValueError("Missing Maynuo state")
    return value == "True"


def read_csv(path):
    with Path(path).open("rb") as f:
        raw = f.read(2_000_001)
    if len(raw) > 2_000_000:
        raise ValueError("Capture exceeds 2 MB")
    source = csv.DictReader(StringIO(raw.decode("utf-8-sig")), strict=True)
    required = {"elapsed_s", "mode_code", "terminal_V", "current_A", "input_on", "CV_setting_V", "UNREG", "faults"}
    if not source.fieldnames or not required.issubset(source.fieldnames) or len(set(source.fieldnames)) != len(source.fieldnames):
        raise ValueError("Expected a Maynuo read-only CSV")
    rows = []
    for item in source:
        if None in item or None in item.values() or item["faults"].strip():
            raise ValueError("Incomplete data or load fault")
        code = int(item["mode_code"], 16)
        if code not in (SHORT_MODE, CV_MODE):
            raise ValueError("Unexpected load mode")
        t, v, a = (float(item[k]) for k in ("elapsed_s", "terminal_V", "current_A"))
        if not all(isfinite(x) for x in (t, v, a)) or t < 0 or (rows and not 0 < t - rows[-1].t <= 2.5):
            raise ValueError("Invalid readings or gap in recording")
        cv = float(item["CV_setting_V"]) if code == CV_MODE else None
        if cv is not None and not 0 < cv <= 59:
            raise ValueError("Invalid CV setting")
        rows.append(Reading(t, v, a, _flag(item["input_on"]), code == SHORT_MODE, cv, _flag(item["UNREG"])))
    return rows


def _steady(rows, cv, amps, r):
    start = None
    count = 0
    for sample in rows:
        if (not sample.input_on or sample.cv != cv or sample.unreg
                or abs(sample.v-cv) > r.voltage_tolerance or abs(sample.a-amps) > r.current_tolerance):
            start, count = None, 0
            continue
        if start is None:
            start = sample.t
        count += 1
        if count >= 5 and sample.t-start >= 4:
            return start
    return None


def review_maynuo(path, r):
    rows = read_csv(path)
    parts = [(k, list(g)) for k, g in groupby(rows, lambda x: x.short_active)]
    lines = ["Maynuo recording  /  Observations only", "No CAN data or automatic AFT verdict.",
             f"Reference limits   {r.short_s:g} s short, {r.recovery_s:g} s recovery, {r.short_zero_a:g} A shutdown threshold"]
    if any(q.v >= r.trip_v or q.v < 0 or q.a > r.maximum or q.a < -.05 or q.a*q.v > r.max_w for q in rows):
        lines.append("Recording exceeds the selected recipe limits.")
    number = 0
    for i, (active, during) in enumerate(parts):
        if not active:
            continue
        number += 1
        before = parts[i-1][1] if i else []
        after = parts[i+1][1] if i+1 < len(parts) else []
        measured = short_evidence(during, after, r.short_zero_a)
        lines.append(f"\nShort {number} at {during[0].t:.3f} s")
        if before:
            base = before[-1]
            lines.append(f"Before short   CV {base.cv:g} V, measured {base.v:.3f} V / {base.a:.3f} A")
        if "zero_delay_s" in measured:
            lines.append(f"Current reached shutdown threshold after {measured['zero_delay_s']:.3f} s")
        else:
            lines.append("Shutdown threshold unconfirmed")
        if not after or not before:
            lines.append("Incomplete mode transition")
            continue
        elapsed = measured["short_s"]
        lines.append(f"Short to CV   {elapsed:.3f} s" + ("   (over limit)" if elapsed > r.short_s else ""))
        returned = _steady(after, base.cv, base.a, r) if base.input_on and not base.unreg and base.a > r.short_zero_a else None
        if returned is not None:
            lines.append(f"Output returned to baseline range after {returned-after[0].t:.3f} s from CV")
        else:
            lines.append("Sustained return to baseline unconfirmed")
        until = returned+4 if returned is not None else after[-1].t
        if any(not q.input_on for q in during) or any(not q.input_on for q in after if q.t <= until):
            lines.append("Recovery interrupted by input OFF")
    if not number:
        lines.append("No Short mode observed")
    return "\n".join(lines)
