"""Leanwatts AFT. Single offline batch table, one latest outcome per serial."""
from collections import Counter
from html import escape

from .exports import session_start_text, _pack_xlsx, _pdi_styles, _x
from .aft import PROTECTIONS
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
        threshold = v("short_zero_a") if "short_zero_a" in r else v("zero_a")
        gap = f", CAN {v('short_can_s')} s" if "short_can_s" in r else ""
        checks = [
            ("Short / recovery", f"≤ {v('short_s')} s / ≤ {v('recovery_s')} s, shutdown ≤ {threshold} A{gap}"),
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
        ("SOC display and echo", "Disabled in recipe" if r.get("run_soc") is False else
         f"{v('soc1')}% then {v('soc2')}%" + (" (LCD skipped)" if r.get("run_lcd") is False else "")),
        ("CAN timeout", "Disabled in recipe" if r.get("run_timeout") is False else
         f"{v('pause_s')} s pause" + (", no restart" if r.get("run_restart") is False else ", then restart")),
        ("Final STOP", "≤ 0.10 V for five readings"),
        *((label, "Disabled in recipe" if r.get("run_" + key) is False else value)
          for key, (label, value) in zip(PROTECTIONS, checks)),
    )


def verdict(a):
    result = "SIMULATION" if a.get("simulation") else a.get("result") or "PENDING"
    if result != "PASS":
        return result
    evidence = (a.get("details") or {}).get("protection") or {}
    statuses = [(evidence.get(k) or {}).get("status") for k in ("short", "clamp", "voltage", "cutoff")]
    if "FAIL" in statuses:
        return "FAIL"
    if any(s.get("state") == "SKIPPED" for s in ((a.get("details") or {}).get("aft_steps") or {}).values()):
        return "INCOMPLETE"
    return "PASS" if all(x == "PASS" for x in statuses) else "INCOMPLETE"


def check(v):
    return {True: "Pass", False: "Check"}.get(v, "—")


def _batch(session, rows, by_id, lead="", station="", *, customer="", inspector="", process="", inspection_date="", work_order=""):
    counts = Counter(map(verdict, rows))
    operators, dates, specs = set(), set(), {}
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
    left = (("Work order no.", session.get("work_order") or work_order), ("Customer name", customer),
            ("Tested by", ", ".join(sorted(operators))), ("Line lead", lead))
    right = (("Customer PDI inspector", inspector), ("Inspection process", process),
             ("Inspection date", inspection_date), ("Total " + str(len(rows)), summary))
    if not specs:
        specs[specification(None)] = 1
    def headings(n):
        return [f"Point {n} {label}" for label in ("DC V", "DC A", "DC W", "AC V", "AC A", "est. eff. %")]

    def operating_values(pt):
        dc = pt.get("paired_dc_w")
        if dc is None and _fin(pt.get("v")) and _fin(pt.get("a")):
            dc = pt["v"] * pt["a"]
        return [pt.get("v"), pt.get("a"), dc, pt.get("ac_v"), pt.get("ac_a"), point_estimate(pt)[1]]

    columns = ("FW (hex)", "OCV V", "CAN", "SOC / LCD", *headings(1), *COLUMNS[:3], *headings(2),
               "Max. DC V", *COLUMNS[3:], "Timeout", "Restart", "STOP", "AKASA serial", "CAN serial",
               "CAN serial comparison", "AFT result", "Remarks")
    headers = ["Work order number", "Work-order serial"]
    if len(specs) > 1:
        headers.append("Spec")
    headers.extend(columns)
    records = []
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
        skipped = {key for key, step in (d.get("aft_steps") or {}).items() if step.get("state") == "SKIPPED"}
        if r.get("basic_stop"):
            notes.append("Point 2 STOP " + (d.get("aft_steps") or {}).get("point_stop", {}).get("state", "not run"))
            notes.append("Unload SKIPPED")
        elif "unload" in skipped:
            notes.append("Unload checkpoints SKIPPED")
        if _fin(c.get("unload_elapsed_s")):
            notes.append(f"Controlled unload {c['unload_elapsed_s']:.1f} s")
        if "soc" in skipped:
            screen = "SKIPPED"
        elif "lcd" in skipped:
            screen = "Echo only / LCD SKIPPED"
        elif soc:
            screen = check(c.get("lcd_confirmed")) if soc == [r.get("soc1"), r.get("soc2")] else "Check"
            if screen == "—":
                screen = "Echo only"
        # Historical basic runs cannot pass the extended protection qualification.
        evidence = d.get("protection") or {}
        protection = report_values(evidence)
        short = evidence.get("short") or {}
        if _fin(short.get("short_s")):
            notes.append(f"Short {short['short_s']:.2f} s")
        if _fin(short.get("zero_delay_s")):
            notes.append(f"Shutdown threshold after {short['zero_delay_s']:.2f} s")
        if _fin(c.get("short_can_peak_a")):
            notes.append(f"Short CAN peak {c['short_can_peak_a']:g} A")
        if _fin(short.get("minimum_a")):
            notes.append(f"Short minimum {short['minimum_a']:.3f} A")
        if short.get("reason"):
            notes.append(str(short["reason"]))
        if result == "INCOMPLETE":
            notes.append("Protection qualification pending")
        elif result == "FAIL" and a.get("result") == "PASS":
            notes.append("Protection check failed")
        own = by_id.get(a.get("session_id")) or session
        mode = r.get("scan_mode")
        values = [own.get("work_order") or work_order, a.get("oem")]
        if len(specs) > 1:
            values.append(specs[specification(r)])
        values.extend([firmware_hex(c.get("firmware")), m.get("ocv_v"), check(c.get("verified")), screen,
                       *operating_values(t), *protection[:3], *operating_values(u),
                       peak, *protection[3:],
                       "SKIPPED" if "timeout" in skipped else check(c.get("timeout_verified")) if "timeout_verified" in c else "Not run",
                       "SKIPPED" if "restart" in skipped else check(c.get("restart_verified")) if "restart_verified" in c else "Not run",
                       check(c.get("stopped")), a.get("serial") or (a.get("oem") if mode == "shared" else ""),
                       c.get("serial"), c.get("serial_check") or ("SKIPPED" if mode == "work_order" else "")])
        records.append(values + [result, " / ".join(dict.fromkeys(notes))])
    return dates, left, right, specs, headers, records


def render(session, rows, by_id, lead="", station="", **inspection):
    """Legacy in-memory preview for prior report clients."""
    dates, left, right, specs, headers, records = _batch(session, rows, by_id, lead, station, **inspection)
    parts = []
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
    qualification = "<span>Protection checks pending qualification</span>" if any(verdict(a) == "INCOMPLETE" for a in rows) else ""
    parts.append(f"""<header><span>LEANWATTS &nbsp; Automated Functional Test (AFT)</span>
    <span>BAXY 16S &nbsp; Gen2 4855 LCD</span><span>{text(station)}</span>
    <span>Test date &nbsp; {text(", ".join(sorted(dates)))}</span><span>Assumed PF 1.00</span>{qualification}</header>""")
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
    parts.append("<table><thead><tr><th>Work order number</th><th>Work-order serial</th>")
    if len(specs) > 1:
        parts.append("<th>Spec</th>")
    parts.append("".join(f"<th>{text(x)}</th>" for x in headers[2 + (len(specs) > 1):]) + "</tr></thead><tbody>")
    for values in records:
        result, notes = values[-2:]
        style = "pass" if result == "PASS" else "hold"
        def display(label, value):
            if _fin(value) and label != "Spec":
                return num(value, 2 if label.endswith((" W", "AC V", "AC A", "%")) else 3)
            return value
        parts.append("<tr>" + "".join(f"<td>{text(display(k, x))}</td>" for k, x in zip(headers, values[:-2]))
                     + f'<td class="{style}">{text(result)}</td><td>{text(notes)}</td></tr>')
    return "".join(parts) + "</tbody></table></body></html>"


def workbook(session, rows, by_id, lead="", station="", **inspection):
    """Emit a native workbook with the same per-attempt specifications as the preview."""
    dates, left, right, specs, headers, records = _batch(session, rows, by_id, lead, station, **inspection)

    def col(n):
        return (col((n-1)//26) if n > 26 else "") + chr(65 + (n-1) % 26)

    def cell(ref, value, style=0):
        if _fin(value):
            return f'<c r="{ref}" s="{style}"><v>{value}</v></c>'
        # Always store barcodes and free text literally, including leading "=".
        return f'<c r="{ref}" s="{style}" t="inlineStr"><is><t xml:space="preserve">{_x(value)}</t></is></c>'

    lines, merges = [], []

    def row(cells, height):
        lines.append(f'<row r="{len(lines)+1}" ht="{height}" customHeight="1">{cells}</row>')

    def banner(label, value):
        n = len(lines) + 1
        merges.append(f'<mergeCell ref="B{n}:F{n}"/>')
        row(cell(f"A{n}", label, 3) + cell(f"B{n}", value, 3), 32)

    banner("LEANWATTS", "Automated Functional Test (AFT)   /   BAXY 16S Gen2 4855 LCD")
    banner(station, ", ".join(sorted(dates)) + "   /   Assumed PF 1.00")
    banner(*right[-1])
    # Keep the result and reason beside the barcode when scrolling.
    # Keep the first four columns stable for historical imports. Put both
    # barcode fields together when exporting the new separate scan modes.
    dual = any((a.get("recipe") or {}).get("scan_mode") in ("both", "work_order", "akasa") for a in rows)
    order = [0, 1, len(headers)-2, len(headers)-1, *range(2, len(headers)-2)]
    if dual:
        order.remove(headers.index("AKASA serial"))
        order.insert(2, headers.index("AKASA serial"))
    labels = [headers[i] for i in order]
    widths = [26, 46] + [17] * (len(headers)-2)
    widths[labels.index("Remarks")] = 48
    for i, name in enumerate(labels):
        if name in ("AKASA serial", "CAN serial", "CAN serial comparison"):
            widths[i] = 42
    row("".join(cell(f"{col(j)}4", label, 3) for j, label in enumerate(labels, 1)), 40)
    # Preserve gaps without inventing scans, results or entries in counts.
    if session.get("mode") == "wo" and session.get("range_first") is not None and session.get("range_last") is not None:
        from .serials import position
        positions = {}
        extra = []
        lo, hi = session["range_first"], session["range_last"]
        for attempt, record in zip(rows, records):
            pos = position(attempt, (by_id.get(attempt.get("session_id")) or session).get("worklist"))
            if pos is not None and lo <= pos <= hi:
                positions.setdefault(pos, []).append(record)
            else:
                extra.append(record)
        records = [r for pos in range(lo, hi+1) for r in positions.get(pos, [None])] + extra
    for n, record in enumerate(records, 5):
        if record is None:
            row("", 26)
            continue
        cells = []
        for j, i in enumerate(order, 1):
            value = record[i]
            style = 4
            if headers[i] == "Remarks":
                style = 3
            elif _fin(value) and headers[i] != "Spec":
                style = 6 if headers[i].endswith((" W", "AC V", "AC A", "%")) else 5
            cells.append(cell(f"{col(j)}{n}", value, style))
        row("".join(cells), max(26, min(400, 18 * (1 + len(record[-1]) // 36))))
    last = len(lines)
    row("", 9)
    for label, value in (*left, *right[:-1]):
        banner(label, value)
    for spec, index in specs.items():
        row("", 9)
        banner(f"Spec {index}", "Saved test requirements")
        for label, value in spec:
            banner(label, value)

    cols = "".join(f'<col min="{j}" max="{j}" width="{w}" customWidth="1"/>' for j, w in enumerate(widths, 1))
    sheet = ('<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
             '<sheetPr><pageSetUpPr fitToPage="1"/></sheetPr>'
             '<sheetViews><sheetView workbookViewId="0" showGridLines="0">'
             '<pane xSplit="2" ySplit="4" topLeftCell="C5" activePane="bottomRight" state="frozen"/>'
             '</sheetView></sheetViews>'
             f'<cols>{cols}</cols><sheetData>{"".join(lines)}</sheetData>'
             f'<autoFilter ref="A4:{col(len(headers))}{last}"/>'
             f'<mergeCells count="{len(merges)}">{"".join(merges)}</mergeCells>'
             '<pageSetup orientation="landscape" fitToWidth="1" fitToHeight="0"/></worksheet>')
    return _pack_xlsx(sheet, _pdi_styles(), "AFT")
