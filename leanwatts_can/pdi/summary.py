"""Derive report measurements from the raw readings of one cycle (port of the reference calc())."""
from __future__ import annotations

import math


def _fin(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def firmware_hex(raw):
    return f"0x{raw:02X}" if type(raw) is int and 0 <= raw <= 255 else None


def firmware_version(raw):
    # Only the confirmed 16S version has a known display mapping. Preserve legacy codes.
    return "6.6" if raw == 0x42 else firmware_hex(raw)


def firmware_label(raw):
    code = firmware_hex(raw)
    return f"6.6 ({code})" if code == "0x42" else code or "—"


def _avg(rows, k, count=5):
    return sum(r[k] for r in rows) / count if len(rows) == count and all(_fin(r.get(k)) for r in rows) else None


def _round(x, n=3):
    return None if x is None else round(x, n)


def power_factor(volts, amps, watts):
    """Absolute true PF from simultaneous RMS voltage, RMS current and active power (sign ignored)."""
    if not all(_fin(x) for x in (volts, amps, watts)) or volts <= 0 or amps <= 0:
        return None
    va = volts * amps
    return abs(watts) / va if _fin(va) and va > 0 and abs(watts) <= va else None


def unity_estimate(ac_v, ac_a, dc_v, dc_a):
    """BAXY uses the product of the stable means, with assumed single-phase PF 1."""
    if not all(_fin(x) and x > 0 for x in (ac_v, ac_a)):
        return None, None
    watts = ac_v * ac_a
    if not _fin(watts) or watts <= 0:
        return None, None
    if not all(_fin(x) and x >= 0 for x in (dc_v, dc_a)):
        return watts, None
    efficiency = 100 * dc_v * dc_a / watts
    return watts, efficiency if _fin(efficiency) else None


def paired_estimate(rows):
    """BAXY only. Pair volts and amps before averaging to account for changes in line voltage."""
    if len(rows) != 5:
        return {}
    pairs = [unity_estimate(*(q.get(k) for k in ("ac", "amps", "v", "i"))) for q in rows]
    if any(w is None or eff is None for w, eff in pairs):
        return {"paired_ac_w": None, "paired_dc_w": None}
    return {"paired_ac_w": sum(w for w, _ in pairs) / len(rows),
            "paired_dc_w": sum(q["v"] * q["i"] for q in rows) / len(rows),
            "ac_min_v": min(q["ac"] for q in rows), "ac_max_v": max(q["ac"] for q in rows)}


def point_estimate(point):
    if "paired_ac_w" in point:
        ac, dc = point["paired_ac_w"], point.get("paired_dc_w")
        if _fin(ac) and ac > 0 and _fin(dc) and dc >= 0:
            return ac, 100 * dc / ac
        return None, None
    # Historical runs stored means only.
    return unity_estimate(*(point.get(k) for k in ("ac_v", "ac_a", "v", "a")))


def _stable_pf(samples, count=5):
    if any(power_factor(t.get("ac"), t.get("amps"), t.get("input")) is None for t in samples):
        return None
    return power_factor(_avg(samples, "ac", count), _avg(samples, "amps", count), _avg(samples, "input", count))


def summarise(rows: list, outcome, complete: bool, *, point_count=5) -> tuple:
    """Return (measurements dict as in contract A2, details dict). `complete` gates the cutoff value."""
    def avg(samples, field):
        return _avg(samples, field, point_count)
    a = [r for r in rows if r.get("stable") and r.get("point", 1 if r.get("step") == "CV 53 V" else 0) == 1]
    b = [r for r in rows if r.get("stable") and r.get("point", 2 if r.get("step") == "CV 55 V" else 0) == 2]
    ok = [r["i"] for r in rows if r.get("on") and not r.get("flags") and _fin(r.get("i"))]
    peak_a = round(max(ok), 3) if ok else None
    pw = [r["power"] for r in rows if r.get("on") and not r.get("flags") and _fin(r.get("power"))]
    pi = [r["input"] for r in rows if r.get("on") and not r.get("flags") and _fin(r.get("input"))]
    pf53, pf55 = _stable_pf(a, point_count), _stable_pf(b, point_count)
    acw55 = avg(b, "input")
    pf_ok = pf55 is not None and pf55 > 0 and all(t["input"] != 0 for t in b)
    calculated = abs(acw55) if pf_ok else None
    v55, i55 = avg(b, "v"), avg(b, "i")
    eff = 100 * v55 * i55 / calculated if calculated and calculated > 0 and v55 is not None and i55 is not None else None
    w55 = avg(b, "power")
    measured_eff = 100 * w55 / acw55 if avg(b, "eff") is not None and acw55 and acw55 > 0 else None
    w53, acw53 = avg(a, "power"), avg(a, "input")
    eff53 = 100 * w53 / acw53 if avg(a, "eff") is not None and acw53 and acw53 > 0 else None
    cutoff = None
    if complete and outcome.cutoff_set_a and outcome.cutoff_set_a > 0 and outcome.event and _fin(outcome.last_v) \
            and outcome.last_stable_a and outcome.last_stable_a > 0:
        cutoff = round(outcome.last_v, 3)

    def pt(rr):
        if not rr or avg(rr, "v") is None:
            return None
        return {"v": avg(rr, "v"), "a": avg(rr, "i"), "ac_v": avg(rr, "ac"), "ac_a": avg(rr, "amps"), "pf": _stable_pf(rr, point_count)}

    m = {"ocv_v": outcome.ocv, "v53": pt(a), "v55": pt(b), "cutoff_v": cutoff, "peak_a": peak_a,
         "max_power_w": cutoff * peak_a if cutoff is not None and peak_a is not None else None,
         "efficiency_pct": eff, "efficiency_validated": False}
    d = {"i53": avg(a, "i"), "i55": i55, "v53": avg(a, "v"), "v55": v55, "w53": w53, "w55": w55, "ac_w53": acw53,
         "ac_w55": acw55, "eff53_pct": eff53, "measured_eff55_pct": measured_eff, "pf_ok": pf_ok,
         "calculated_ac_w55": calculated, "hz53": avg(a, "hz"), "hz55": avg(b, "hz"), "pf53": pf53,
         "analyzer_pf53": avg(a, "pf"), "analyzer_pf55": avg(b, "pf"),
         "pf55": pf55, "eic_dc_a53": avg(a, "di"), "eic_dc_a55": avg(b, "di"),
         "max_ac_w": max(pi) if pi else None, "measured_peak_w": max(pw) if pw else None,
         "peak_taper_v": outcome.peak_v, "zero_v": outcome.zero_v, "last_loaded_v": outcome.last_v,
         "last_stable_a": outcome.last_stable_a, "last_set_a": outcome.last_set_a,
         "cutoff_set_a": outcome.cutoff_set_a, "event": outcome.event, "off_verified": outcome.off,
         "local_verified": outcome.local, "reading_count": len(rows),
         "endpoint": "CONFIRMED" if cutoff is not None and outcome.event and outcome.off and outcome.local else "UNCONFIRMED",
         "cutoff_source": "Last stable loaded mean"}
    return m, d
