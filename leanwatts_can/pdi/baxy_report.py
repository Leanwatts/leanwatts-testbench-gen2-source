"""Leanwatts AFT. Single offline batch table, one latest outcome per serial."""
from collections import Counter
from html import escape

from .exports import session_start_text
from .protection import COLUMNS, PROTECTION_SPEC, report_values
from .summary import firmware_hex, firmware_version, point_estimate, _fin


def text(value):
    return escape(str(value)) if value is not None and value != "" else "—"


def num(value, places=2):
    return f"{value:.{places}f}" if _fin(value) else "—"


def specification(recipe):
    r = recipe or {}
    def v(k):
        x = r.get(k)
        return f"{x:g}" if _fin(x) else "—"
    # Always use this attempt's snapshot, even when exporting several recipe revisions together.
    def tolerance(key, unit):
        return f"±{v(key)} {unit}" if _fin(r.get(key)) else f"{unit} unavailable"
    voltage = tolerance("voltage_tolerance", "V")
    current = tolerance("current_tolerance", "A")
    def point(n, amps):
        value = f"{v('cv'+n)} V, {amps} A"
        keys = [unit+n+"_"+edge for unit in ("v", "a") for edge in ("min", "max")]
        if all(_fin(r.get(k)) for k in keys):
            vl, vh, al, ah = map(v, keys)
            value += f"  /  {vl}–{vh} V, {al}–{ah} A"
        return value
    checks = list(PROTECTION_SPEC)
    if "short_s" in r:
        checks = [
            ("Short / recovery", f"≤ {v('short_s')} s / ≤ {v('recovery_s')} s, zero ≤ {v('zero_a')} A"),
            ("Current limiting", f"60 A request → {v('clamp_min')}–{v('clamp_max')} A, output stays ON"),
            ("Voltage limiting", f"60 V request and CV, OFF, peak ≤ {v('max_voltage')} V"),
            ("Cutoff detection", f"{v('cutoff_low')}–{v('cutoff_high')} V, 0.1 V steps × 5 readings"),
        ]
    return (
        ("Firmware / OCV and transition tolerances", f"{firmware_version(r.get('firmware')) or '—'}   /   {voltage}, {current}"),
        ("Open-circuit voltage", f"{v('request_v')} V {voltage}"),
        ("Setpoint 1", point("1", v("current"))),
        ("Setpoint 2", point("2", v("current2") if r.get("current2") else v("current"))),
        ("Protection limits", f"< {v('trip_v')} V, ≤ {v('maximum')} A, ≤ {v('max_w')} W"),
        ("SOC display and echo", f"{v('soc1')}% then {v('soc2')}%"),
        ("CAN timeout", f"{v('pause_s')} s pause, then restart"),
        ("Final STOP", "≤ 0.10 V for five readings"),
        *checks,
    )


def verdict(a):
    result = "SIMULATION" if a.get("simulation") else a.get("result") or "PENDING"
    if result != "PASS":
        return result
    evidence = (a.get("details") or {}).get("protection") or {}
    statuses = [(evidence.get(k) or {}).get("status") for k in ("short", "clamp", "voltage", "cutoff")]
    if "FAIL" in statuses:
        return "FAIL"
    return "PASS" if all(x == "PASS" for x in statuses) else "INCOMPLETE"


def check(v):
    return {True: "Pass", False: "Check"}.get(v, "—")


def render(session, rows, by_id, lead="", station="", *, customer="", inspector="", process="", inspection_date="", work_order=""):
    counts = Counter(map(verdict, rows))
    operators, dates, specs = set(), set(), {}
    parts = []
    for a in rows:
        own = by_id.get(a.get("session_id")) or session
        name = (a.get("operator") or own.get("operator") or {}).get("name")
        if name:
            operators.add(name)
        date = session_start_text(a.get("finished_at") or own.get("created_at"))
        if date:
            dates.add(date.split()[0])
        spec = specification(a.get("recipe"))
        specs.setdefault(spec, len(specs) + 1)
    summary = "   /   ".join(f"{k} {counts[k]}" for k in dict.fromkeys(["PASS", "FAIL", "REVIEW", *counts]))
    parts.append("""<!doctype html><html lang="en"><meta charset="utf-8">
<title>Leanwatts AFT batch report</title><style>
*{box-sizing:border-box}body{margin:22px;color:#123049;font:14px/1.45 'Segoe UI',sans-serif}
header{display:flex;justify-content:space-between;align-items:center;gap:12px;padding:10px;flex-wrap:wrap}
header,th{background:#123049;color:white}header{font-size:17px;font-weight:600}
.meta td{min-width:0;text-align:left;overflow-wrap:anywhere;padding:6px}.meta td:nth-child(odd){background:#e1f2f0;color:#035852;font-weight:bold}.meta{table-layout:fixed}b{color:#075f5b}strong{color:#8a370a}
table{border-collapse:collapse;width:100%;font-size:13px}th,td{padding:8px 6px;text-align:center}
td{border-bottom:1px solid #cadbe1}tr:nth-child(even){background:#f1f7f7}
td:first-child,td:last-child{text-align:left;overflow-wrap:anywhere}
td:first-child{min-width:175px}td:last-child{min-width:140px}th{overflow-wrap:anywhere}
.pass{color:#046353;background:#def3ed}.hold{color:#8a370a;background:#ffedcf}
.spec{background:#e1f2f0;color:#035852;font-size:13px;padding:10px}tr{break-inside:avoid}
@page{size:A4 landscape;margin:8mm}@media print{body{margin:0;font-size:8pt}
table,.spec{font-size:6.5pt}header{font-size:11pt}th,td{padding:4px 2px}td:first-child,td:last-child{min-width:0}
*{print-color-adjust:exact}thead{display:table-header-group}}
</style><body>""")
    qualification = "<span>Protection checks pending qualification</span>" if counts["INCOMPLETE"] else ""
    parts.append(f"""<header><span>LEANWATTS &nbsp; Automated Functional Test (AFT)</span>
    <span>BAXY 16S &nbsp; Gen2 4855 LCD</span><span>{text(station)}</span>
    <span>Test date &nbsp; {text(", ".join(sorted(dates)))}</span><span>Assumed PF 1.00</span>{qualification}</header>""")
    left = (("Work order no.", session.get("work_order") or work_order), ("Customer name", customer),
            ("Tested by", ", ".join(sorted(operators))), ("Line lead", lead))
    right = (("Customer PDI inspector", inspector), ("Inspection process", process),
             ("Inspection date", inspection_date), ("Total " + str(len(rows)), summary))
    if not specs:
        specs[specification(None)] = 1
    parts.append('<table class="meta"><tbody>')
    for i in range(4):
        parts.append("<tr>")
        key, value = left[i]
        parts.append(f"<td>{text(key)}</td><td>{text(value)}</td>")
        for j in (i, i + 4):
            label = next(iter(specs))[j][0]
            values = "<br>".join((f"Spec {n} / " if len(specs) > 1 else "") + text(spec[j][1])
                                 for spec, n in specs.items())
            parts.append(f"<td>{text(label)}</td><td>{values}</td>")
        key, value = right[i]
        parts.append(f"<td>{text(key)}</td><td>{text(value)}</td>")
        name = next(iter(specs))[8+i][0]
        requirements = "<br>".join((f"Spec {n} / " if len(specs) > 1 else "") + text(spec[8+i][1])
                                    for spec, n in specs.items())
        parts.append(f"<td>{text(name)}</td><td>{requirements}</td></tr>")
    parts.append("</tbody></table>")
    parts.append("<table><thead><tr><th>Work order number</th><th>Final barcode serial number</th>")
    if len(specs) > 1:
        parts.append("<th>Spec</th>")
    def headings(n):
        return [f"Point {n} {label}" for label in ("DC V", "DC A", "DC W", "AC V", "AC A", "est. eff. %")]

    def operating_values(pt):
        dc = pt.get("paired_dc_w")
        if dc is None and _fin(pt.get("v")) and _fin(pt.get("a")):
            dc = pt["v"] * pt["a"]
        return [num(pt.get("v"), 3), num(pt.get("a"), 3), num(dc), num(pt.get("ac_v")),
                num(pt.get("ac_a")), num(point_estimate(pt)[1])]

    columns = ("FW (hex)", "OCV V", "CAN", "SOC / LCD", *headings(1), *COLUMNS[:3], *headings(2),
               "Max. DC V", *COLUMNS[3:], "Timeout", "Restart", "STOP", "AFT result", "Remarks")
    parts.append("".join(f"<th>{text(x)}</th>" for x in columns) + "</tr></thead><tbody>")
    for a in rows:
        d, m, r = a.get("details") or {}, a.get("measurements") or {}, a.get("recipe") or {}
        c = d.get("can") or {}
        t, u = m.get("v53") or {}, m.get("v55") or {}
        peak = max((x for x in (c.get("peak_v"), c.get("load_peak_v")) if _fin(x)), default=None)
        result = verdict(a)
        notes = list(a.get("reasons") or [])
        if _fin(c.get("dc_v")) and _fin(r.get("trip_v")) and c["dc_v"] >= r["trip_v"]:
            notes.insert(0, f'CAN {num(c["dc_v"],1)} V')
        soc = c.get("soc_echoes") or []
        screen = "—"
        if soc:
            screen = check(c.get("lcd_confirmed")) if soc == [r.get("soc1"), r.get("soc2")] else "Check"
            if screen == "—":
                screen = "Echo only"
        # Historical basic runs cannot pass the extended protection qualification.
        evidence = d.get("protection") or {}
        protection = [num(x, 3) if _fin(x) else x for x in report_values(evidence)]
        short = evidence.get("short") or {}
        if _fin(short.get("short_s")):
            notes.append(f"Short {short['short_s']:.2f} s")
        if _fin(short.get("zero_delay_s")):
            notes.append(f"Zero current after {short['zero_delay_s']:.2f} s")
        if short.get("reason"):
            notes.append(str(short["reason"]))
        if result == "INCOMPLETE":
            notes.append("Protection qualification pending")
        elif result == "FAIL" and a.get("result") == "PASS":
            notes.append("Protection check failed")
        own = by_id.get(a.get("session_id")) or session
        values = [own.get("work_order") or work_order, a.get("oem") or a.get("serial")]
        if len(specs) > 1:
            values.append(specs[specification(r)])
        values.extend([firmware_hex(c.get("firmware")), num(m.get("ocv_v"),3), check(c.get("verified")), screen,
                       *operating_values(t), *protection[:3], *operating_values(u),
                       num(peak, 3), *protection[3:],
                       check(c.get("timeout_verified")) if "timeout_verified" in c else "Not run",
                       check(c.get("restart_verified")) if "restart_verified" in c else "Not run",
                       check(c.get("stopped"))])
        style = "pass" if result == "PASS" else "hold"
        parts.append("<tr>" + "".join(f"<td>{text(x)}</td>" for x in values)
                     + f'<td class="{style}">{text(result)}</td><td>{text(" / ".join(notes))}</td></tr>')
    return "".join(parts) + "</tbody></table></body></html>"
