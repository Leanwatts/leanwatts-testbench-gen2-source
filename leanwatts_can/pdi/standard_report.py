"""Model-neutral ATF. All limits and setpoints come from the recorded attempt."""
import json
import math
from . import exports

HEADERS = (
    "OEM serial", "Result", "Model", "Work order", "Operator", "Finished UTC", "Attempt",
    "OCV (V)", "P1 target (V)", "P1 DC (V)", "P1 DC (A)", "P2 target (V)", "P2 DC (V)", "P2 DC (A)",
    "Peak (A)", "Cutoff (V)", "P2 AC (V)", "P2 AC (A)", "P2 AC (W)", "P2 PF", "P2 efficiency (%)",
    "Load OFF", "Local control", "Remarks", "Previous result", "OCV min (V)", "OCV max (V)",
    "Peak above (A)", "Cutoff min (V)", "Cutoff max (V)", "Tolerance (± V)", "DC ceiling (V)",
    "Max CV (A)", "Efficiency warning (%)", "Nominal (V)", "Rated (A)", "P1 AC (V)", "P1 AC (A)",
    "P1 AC (W)", "P1 PF", "P1 efficiency (%)", "Attempt ID",
)


def records(session, rows, by_id, *, history=False):
    yield HEADERS + (("Recipe settings",) if history else ())
    for a in rows if history else exports.latest_per_serial(rows):
        m, d, r = (a.get(key) or {} for key in ("measurements", "details", "recipe"))
        own = by_id.get(a.get("session_id")) or session
        op = a.get("operator") or own.get("operator") or {}
        p, q = m.get("v53") or {}, m.get("v55") or {}
        notes = (a.get("reasons") or []) + (a.get("warnings") or [])
        row = (a.get("oem"), "SIMULATION" if a.get("simulation") else a.get("result") or "REVIEW",
               r.get("model"), own.get("work_order"), op.get("name"), a.get("finished_at"), a.get("attempt_no"),
               m.get("ocv_v"), r.get("cv1"), p.get("v"), p.get("a"), r.get("cv2"), q.get("v"), q.get("a"),
               m.get("peak_a"), m.get("cutoff_v"), q.get("ac_v"), q.get("ac_a"), d.get("ac_w55"), q.get("pf"),
               d.get("measured_eff55_pct"), "Verified" if d.get("off_verified") else "Unverified",
               "Verified" if d.get("local_verified") else "Unverified", " · ".join(map(str, notes)),
               a.get("previous_result"), r.get("ocv_min"), r.get("ocv_max"), r.get("peak_min"), r.get("low"),
               r.get("high"), r.get("tolerance"), r.get("ceiling"), r.get("max_a"), r.get("warning"),
               r.get("nominal"), r.get("rated"), p.get("ac_v"), p.get("ac_a"), d.get("ac_w53"), p.get("pf"),
               d.get("eff53_pct"), a.get("id"))
        yield row + ((json.dumps(r, sort_keys=True),) if history else ())


def _col(n):
    return (chr(64 + (n - 1) // 26) if n > 26 else "") + chr(65 + (n - 1) % 26)


def _cell(ref, value, style=4):
    if type(value) in (int, float) and math.isfinite(value):
        return f'<c r="{ref}" s="5"><v>{value}</v></c>'
    return f'<c r="{ref}" s="{style}" t="inlineStr"><is><t>{exports._x(value)}</t></is></c>'


def workbook(session, rows, by_id, model):
    title = _cell("A1", "LEANWATTS   /   Standard ATF   /   " + model, 1)
    lines = [f'<row r="1" ht="32" customHeight="1">{title}</row>']
    widths = {1: 30, 2: 16, 3: 26, 4: 20, 5: 23, 6: 28, 24: 68, 42: 38}
    cols = "".join(f'<col min="{n}" max="{n}" width="{widths.get(n, 15)}" customWidth="1"/>'
                   for n in range(1, len(HEADERS) + 1))
    for i, row in enumerate(records(session, rows, by_id), 2):
        cells = "".join(_cell(f"{_col(n)}{i}", val, 3 if i == 2 else 4) for n, val in enumerate(row, 1))
        lines.append(f'<row r="{i}" ht="{38 if i == 2 else 22}" customHeight="1">{cells}</row>')
    sheet = ('<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
             '<sheetViews><sheetView workbookViewId="0" showGridLines="0">'
             '<pane xSplit="2" ySplit="2" topLeftCell="C3" activePane="bottomRight" state="frozen"/>'
             '</sheetView></sheetViews>'
             f'<cols>{cols}</cols><sheetData>{"".join(lines)}</sheetData>'
             f'<autoFilter ref="A2:{_col(len(HEADERS))}{len(lines)}"/>'
             '<mergeCells count="1"><mergeCell ref="A1:G1"/></mergeCells>'
             f'<conditionalFormatting sqref="B3:B{max(3,len(lines))}">'
             '<cfRule type="expression" dxfId="0" priority="1"><formula>B3&lt;&gt;"PASS"</formula></cfRule>'
             '</conditionalFormatting><pageSetup orientation="landscape"/></worksheet>')
    return exports._pack_xlsx(sheet, exports._pdi_styles(), "Standard ATF")
