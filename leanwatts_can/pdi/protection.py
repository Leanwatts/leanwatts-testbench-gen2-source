"""BAXY protection evaluation shared by the station and the capture viewer.

This module never owns a CAN adapter or electronic load. A requested value
in a trace is evidence of an external stimulus, never a station command.
"""
from dataclasses import dataclass
from itertools import groupby
from math import isfinite
from statistics import fmean


ORDER = (
    "Identity, CAN START, OCV and SOC display",
    "Setpoint 1   53 V, 55 A   /   Rated output and efficiency",
    "Short-circuit shutdown and recovery from rated load",
    "Current limiting   60 A request, 55 A output, stays ON",
    "Setpoint 2   57 V, 50 A   /   Verify 50 A before raising voltage",
    "Controlled unloading",
    "Output voltage limiting and zero-current cutoff",
    "CAN timeout, restart and verified STOP",
)
PROTECTION_SPEC = (
    ("Short-circuit protection", "Shutdown and recovery"),
    ("Current limiting", "60 A request → 55 A, output stays ON"),
    ("Voltage limiting", "60 V request and CV"),
    ("Cutoff detection", "58.3 V up by 0.1 V, five stable readings"),
)
COLUMNS = ("Short shutdown", "Recovery s", "60 A request (A)", "60 V request peak V", "Cutoff V")
NOT_RUN = "Not run"


@dataclass(frozen=True)
class Observation:
    t: float
    v: float
    a: float
    request_v: float
    request_a: float
    cv: float
    # These must be instrument readbacks, not the commanded state.
    short_active: bool = False
    stopped: bool = False
    input_on: bool = True
    valid: bool = True


@dataclass(frozen=True)
class Limits:
    # None means no approved acceptance limit. Never infer one from a trace.
    zero_a: float | None = None
    short_s: float | None = None
    recovery_s: float | None = None
    max_voltage: float | None = None
    cutoff_band: tuple | None = None
    clamp_band: tuple = (53, 55)
    short_zero_a: float | None = None

    @classmethod
    def from_recipe(cls, r):
        return cls(r.zero_a, r.short_s, r.recovery_s, r.max_voltage, (r.cutoff_low, r.cutoff_high),
                   (r.clamp_min, r.clamp_max), r.short_zero_a)


def _checked(samples):
    rows = list(samples)
    for i, s in enumerate(rows):
        if not s.valid or not all(isfinite(v) for v in
                                  (s.t, s.v, s.a, s.request_a, s.request_v, s.cv)):
            raise ValueError("Invalid instrument data")
        if i and not 0 < s.t - rows[i-1].t <= 2.5:
            raise ValueError("Duplicate, stale or out-of-order readings")
        if s.v < 0 or s.a < -.05 or s.v >= 59 or s.a > 56 or s.v * s.a > 3100:
            raise ValueError("Station protection limit reached")
    return rows


def _stable(rows, attr, band):
    if len(rows) != 5 or rows[-1].t - rows[0].t < 4:
        return False
    values = [getattr(s, attr) for s in rows]
    return max(values) - min(values) <= band + 1e-9


def _rated(rows, request):
    return (_stable(rows, "a", .1)
            and all(s.input_on and not s.short_active and not s.stopped and s.request_a == request
                    and s.request_v == 58.4 and s.cv == 53 and abs(s.v-53) <= 1
                    and 53 <= s.a <= 56 for s in rows))


def current_limit(samples, limits=Limits()):
    low, high = limits.clamp_band
    rows = _checked(samples)
    if not rows:
        return {"status": NOT_RUN}
    if any(s.request_a != 60 or s.request_v != 58.4 or s.cv != 53 or not s.input_on
           or s.short_active for s in rows):
        raise ValueError("Missing 60 A request at rated load")
    peak = max(s.a for s in rows)
    if any(s.stopped or s.v <= .1 or s.a <= 0 for s in rows):
        return {"status": "FAIL", "peak_a": peak, "stayed_on": "No",
                "reason": "Output interrupted during 60 A request"}
    result = {"status": "REVIEW", "peak_a": peak, "stayed_on": "Yes"}
    if peak > high:
        result.update(status="FAIL", reason=f"Output exceeded {high:g} A")
    if _stable(rows[-5:], "a", .1):
        result.update(limit_a=fmean(s.a for s in rows[-5:]),
                      status="PASS" if _rated(rows[-5:], 60) and peak <= high
                      and min(s.a for s in rows[-5:]) >= low else "FAIL")
    return result


def short_evidence(during, after, zero_a):
    """Observed milestones, independent of whether recovery is eligible for grading."""
    result = {"minimum_a": min(abs(s.a) for s in during)}
    if after:
        result["short_s"] = after[0].t - during[0].t
    if zero_a is not None and 0 < zero_a <= 1:
        first = next((s for s in during if s.input_on and abs(s.a) <= zero_a), None)
        if first is not None:
            result.update(zero_delay_s=first.t - during[0].t, shutdown="Observed")
        else:
            result["shutdown"] = "Unverified"
    return result


def short_recovery(samples, limits):
    rows = _checked(samples)
    if not rows:
        return {"status": NOT_RUN}
    sections = [(state, list(group)) for state, group in groupby(rows, lambda s: s.short_active)]
    if [state for state, _ in sections] != [False, True, False]:
        raise ValueError("Expected one confirmed short and release")
    before, during, after = [group for _, group in sections]
    threshold = limits.short_zero_a if limits.short_zero_a is not None else limits.zero_a
    result = dict(short_evidence(during, after, threshold), status="REVIEW")
    if not _rated(before[-5:], 55):
        return dict(result, reason="Rated baseline missing")
    if not all(s.input_on for s in during + after):
        return dict(result, interrupted=True, reason="Load input turned OFF during short or recovery")
    if not all(s.request_a == 55 and s.request_v == 58.4 for s in rows):
        return dict(result, interrupted=True, reason="CAN request changed during short or recovery")
    if any(x is None or not isfinite(x) or x <= 0 for x in
           (threshold, limits.short_s, limits.recovery_s)) or threshold > 1:
        return result
    if result["short_s"] > limits.short_s:
        return dict(result, status="FAIL", reason="Short duration exceeded")
    if result.get("shutdown") != "Observed":
        return dict(result, status="FAIL", reason=f"Short current never reached {threshold:g} A or less")
    for i in range(len(after)-4):
        if _rated(after[i:i+5], 55):
            delay = after[i].t - after[0].t
            return dict(result, recovery_s=delay, status="PASS" if delay <= limits.recovery_s else "FAIL")
    return dict(result, status="FAIL" if after[-1].t-after[0].t >= limits.recovery_s else "REVIEW",
                reason="Rated output not confirmed")


def voltage_limit(samples, limits, *, require_shutdown=False):
    rows = list(samples)
    if not rows:
        return {"status": NOT_RUN}
    peak = max(s.v for s in rows)
    try:
        _checked(rows)
    except ValueError as exc:
        return {"status": "REVIEW", "reason": str(exc), "peak_v": peak if isfinite(peak) else None}
    # A shutdown needs an active baseline before the 60 V stimulus. A disconnected load is not a pass.
    stimulus = rows
    if require_shutdown:
        first = next((i for i, s in enumerate(rows) if s.request_v == 60 and s.cv == 60), len(rows))
        stimulus = rows[first:]
        if not stimulus or any(s.short_active or not s.input_on for s in rows[:first]):
            raise ValueError("Missing active baseline or voltage stimulus")
    if any(s.request_v != 60 or s.cv != 60 or s.short_active or not s.input_on for s in stimulus):
        raise ValueError("60 V request and 60 V CV readback required")
    result = {"status": "REVIEW", "peak_v": peak}
    if limits.max_voltage is not None and 0 < limits.max_voltage < 59:
        if peak > limits.max_voltage:
            result["status"] = "FAIL"
        elif require_shutdown:
            tail = stimulus[-5:]
            if (_stable(tail, "v", .05) and _stable(tail, "a", .1)
                    and limits.zero_a is not None and 0 < limits.zero_a < 1):
                off = all(s.v <= .1 and abs(s.a) <= limits.zero_a for s in tail)
                active = first > 0 and rows[first-1].v > 45 and not rows[first-1].stopped and rows[first-1].a > limits.zero_a
                if not off:
                    result.update(status="FAIL", reason="Output still present at 60 V CV")
                elif active:
                    result.update(status="PASS", shutdown="Observed", final_v=tail[-1].v)
                else:
                    result["reason"] = "Missing active baseline before shutdown"
        elif _stable(rows[-5:], "v", .05) and all(s.v > 0 and not s.stopped for s in rows[-5:]):
            result["status"] = "PASS"
    return result


def cutoff(samples, limits):
    rows = _checked(samples)
    if not rows:
        return {"status": NOT_RUN}
    if any(s.request_v != 60 or s.request_a <= 0 or s.request_a != rows[0].request_a
           or s.short_active or not s.input_on for s in rows):
        raise ValueError("Missing continuous voltage request or load readback")
    result = {"status": "REVIEW", "peak_v": max(s.v for s in rows)}
    if limits.zero_a is None or not 0 < limits.zero_a < 1:
        return result
    loaded = None
    for step, (cv, section) in enumerate(groupby(rows, lambda s: s.cv)):
        if abs(cv - (583+step)/10) > .001 or cv > 60:
            raise ValueError("Expected contiguous 0.1 V steps from 58.3 V")
        data = list(section)
        group = data[-5:]
        if not _stable(group, "v", .05) or not _stable(group, "a", .1):
            return dict(result, reason="Five stable readings missing")
        if all(s.a > limits.zero_a and not s.stopped and abs(s.v-cv) <= .1 for s in group):
            loaded = fmean(s.v for s in group)
            continue
        if loaded is None or not all(abs(s.a) <= limits.zero_a for s in group):
            return dict(result, reason="No verified loaded-to-zero transition")
        result.update(zero_cv=cv, last_loaded_v=loaded, zero_v=fmean(s.v for s in group))
        # Loss of load regulation by itself is not evidence of charger shutdown.
        if not all(s.stopped or s.v <= .1 for s in group):
            return dict(result, reason="Zero current without independent shutdown evidence")
        result["cutoff_v"] = loaded
        if limits.cutoff_band:
            lo, hi = limits.cutoff_band
            result["status"] = "PASS" if lo <= loaded <= hi else "FAIL"
        return result
    return dict(result, reason="No cutoff observed")


def replay(*, short=(), clamp=(), voltage=(), sweep=(), limits=Limits()):
    """Independent recorded phases, never evidence for changing a live verdict."""
    results = {}
    for key, fn, args in (("short", short_recovery, (short, limits)), ("clamp", current_limit, (clamp, limits)),
                          ("voltage", voltage_limit, (voltage, limits)), ("cutoff", cutoff, (sweep, limits))):
        try:
            results[key] = fn(*args)
        except ValueError as exc:
            results[key] = {"status": "REVIEW", "reason": str(exc)}
    return results


def report_values(results):
    def value(key, field):
        item = results.get(key) or {}
        return item.get(field, item.get("status", NOT_RUN))
    # Keep the full observation in evidence. A steady reading alone can hide an earlier shutdown.
    clamp = results.get("clamp") or {}
    reading = clamp.get("status", NOT_RUN)
    if reading == "PASS":
        reading = clamp.get("limit_a", "REVIEW")
    elif reading == "FAIL":
        if clamp.get("stayed_on") == "No":
            reading = "FAIL (OFF)"
        elif clamp.get("peak_a", 0) > 55:
            reading = f"FAIL ({clamp['peak_a']:.3f} A peak)"
        elif clamp.get("limit_a") is not None:
            reading = f"FAIL ({clamp['limit_a']:.3f} A)"
    short = results.get("short") or {}
    recovery = "Interrupted" if short.get("interrupted") else value("short", "recovery_s")
    return [value("short", "shutdown"), recovery, reading,
            value("voltage", "peak_v"), value("cutoff", "cutoff_v")]


def review_capture(path):
    """Offline evidence only. No writes to the station, history, or report database."""
    import json
    from pathlib import Path
    with Path(path).open("rb") as f:
        data = f.read(2_000_001)
    if len(data) > 2_000_000:
        raise ValueError("Capture exceeds 2 MB")
    payload = json.loads(data.decode("utf-8-sig"))
    keys = ("short", "clamp", "voltage", "sweep")
    if not isinstance(payload, dict) or set(payload) - {*keys, "limits", "serial"}:
        raise ValueError("Expected a single BAXY AFT capture")
    serial = payload.get("serial")
    if not isinstance(serial, str) or not serial.strip() or len(serial) > 100 or not serial.isprintable():
        raise ValueError("Missing or invalid serial")
    supplied = payload.get("limits", {})
    if not isinstance(supplied, dict) or set(supplied) - set(Limits.__annotations__):
        raise ValueError("Unknown limit")
    def numeric(x):
        return type(x) in (int, float) and isfinite(x)
    for k, v in supplied.items():
        if k == "clamp_band":
            if not (isinstance(v, list) and len(v) == 2 and all(numeric(x) for x in v)
                    and 53 <= v[0] <= v[1] <= 55):
                raise ValueError("Invalid clamp band")
        elif k == "cutoff_band":
            if not (isinstance(v, list) and len(v) == 2 and all(numeric(x) for x in v)
                    and 0 < v[0] <= v[1] < 59):
                raise ValueError("Invalid cutoff band")
        elif (not numeric(v) or v <= 0 or (k == "zero_a" and v >= 1)
              or (k == "short_zero_a" and v > 1) or (k == "max_voltage" and v >= 59)):
            raise ValueError("Invalid capture limit")
    phases = {}
    flags = ("short_active", "stopped", "input_on", "valid")
    for key in keys:
        samples = payload.get(key, [])
        if not isinstance(samples, list):
            raise ValueError("Expected a list of observations")
        phases[key] = []
        for row in samples:
            if not isinstance(row, dict) or set(row) != set(Observation.__annotations__):
                raise ValueError("Missing or unexpected observation field")
            if not all(type(v) is bool if k in flags else numeric(v) for k, v in row.items()):
                raise ValueError("Invalid observation value")
            phases[key].append(Observation(**row))
    if not any(phases.values()):
        raise ValueError("No observations found")
    results = replay(**phases, limits=Limits(**supplied))
    lines = [f"Offline capture for {serial}", "No station results were changed."]
    for (title, _), item in zip(PROTECTION_SPEC, results.values()):
        lines.append(f"\n{title}    {item['status']}")
        for key, value in item.items():
            if key == "status":
                continue
            label = key.replace("_", " ")
            if key.endswith(("_v", "_a", "_s")):
                unit = {"v":"V", "a":"A", "s":"s"}[key[-1]]
                label = label[:-2]
                value = f"{value:.3f} {unit}" if value is not None else "Unavailable"
            lines.append(f"{label.capitalize()}    {value}")
    return "\n".join(lines)
