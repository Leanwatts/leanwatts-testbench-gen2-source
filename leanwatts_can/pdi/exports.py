"""Exports: AKASA Excel (stdlib zip + XML), full CSV, range CSV, JSON backup LW-PDI-1. No Qt."""
from __future__ import annotations

import io
import json
import re
import zipfile
from datetime import date, datetime, timezone
from typing import Optional
from xml.sax.saxutils import escape

from . import serials as sr
from .summary import _fin

HEADERS = ["Sr. No.", "AKASA Sr. No.", "OEM Sr. No.", "Operating Voltage (V)", "Operating Current (A)",
           "Operating Power (W)", "AC Operating voltage (V)", "AC Operating current (A)", "PF",
           "AC Operating Power (W)", "Operating Effciency (%)- UUT1", "OCV (V)", "Maximum Cut-Off Voltage ( V)",
           "Maximum Current (A)", "Maximum Power (W)", "AKASA PDI Person Name", "Test Status",
           "Accessories – Warranty Card", "Session date and time"]
COLS = "ABCDEFGHIJKLMNOPQRS"
BACKUP_FORMAT = "LW-PDI-1"
_BAD = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f]")


def latest_per_serial(attempts: list) -> list:
    """One latest attempt per full serial, in order of first appearance (reference behaviour)."""
    seen = {}
    for a in attempts:
        seen[sr.identity(a)] = a
    return list(seen.values())


def session_start_text(created_at) -> str:
    """Session start in the PC's local time, DD-MM-YYYY HH:MM ('' when the stamp cannot be read)."""
    try:
        moment = datetime.strptime(str(created_at), "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return ""
    return moment.astimezone().strftime("%d-%m-%Y %H:%M")


def session_local_date(created_at) -> str:
    """Local calendar date (YYYY-MM-DD) of a session start; 'undated' when the stamp cannot be read."""
    text = session_start_text(created_at)
    return f"{text[6:10]}-{text[3:5]}-{text[0:2]}" if text else "undated"


def _sessions_of(session: dict, sessions) -> dict:
    return dict(sessions) if sessions else {session["id"]: session}


def _start_of(a: dict, by_id: dict, fallback: dict) -> str:
    return session_start_text((by_id.get(a.get("session_id")) or fallback).get("created_at"))


def _x(v) -> str:
    return escape(_BAD.sub("", str(v if v is not None else "")))


def dispatch_text(d) -> str:
    if isinstance(d, (date, datetime)):
        return d.strftime("%d-%m-%Y")
    s = str(d or "").strip()
    m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", s)
    return f"{m.group(3)}-{m.group(2)}-{m.group(1)}" if m else s


def _num(v) -> Optional[float]:
    return v if _fin(v) else None


def _va_over_w(point, watts):
    volts, amps = (point or {}).get("ac_v"), (point or {}).get("ac_a")
    if all(_fin(x) for x in (volts, amps, watts)) and volts > 0 and amps > 0 and watts:
        return volts * amps / abs(watts)
    return None


def _row_values(a: dict) -> dict:
    m, d = a.get("measurements") or {}, a.get("details") or {}
    p55 = m.get("v55") or {}
    return {"v55": p55.get("v"), "i55": p55.get("a"), "ac": p55.get("ac_v"), "amps": p55.get("ac_a"),
            "pf": p55.get("pf"), "pf_ok": bool(d.get("pf_ok")), "ocv": m.get("ocv_v"), "cutoff": m.get("cutoff_v"),
            "peak": m.get("peak_a")}


def akasa_workbook(session: dict, attempts: list, dispatch_date, logo_png: Optional[bytes] = None, sessions=None) -> bytes:
    """Build the AKASA PDI workbook: 4 merged title rows, 19 columns (the last is the session start), headers row 5,
    data from row 6. `sessions` maps session id to session when the attempts come from several sessions."""
    by_id = _sessions_of(session, sessions)
    records = latest_per_serial(attempts)
    labels = ["AKASA CLEAN ENERGY PVT.LTD.", "PDI REPORT – AKASA CHARGER",
              "DISPATCHED ON: " + dispatch_text(dispatch_date), "Charger specification:  57V 25A"]
    widths = [7, 24, 22, 17.38, 17.38, 17, 19.88, 19.63, 19, 19.75, 21, 15, 23.75, 17.63, 17.25, 19.75, 13, 19, 21]

    def txt(ref, s, v):
        return f'<c r="{ref}" s="{s}" t="inlineStr"><is><t xml:space="preserve">{_x(v)}</t></is></c>'

    def numc(ref, s, v):
        return f'<c r="{ref}" s="{s}"><v>{repr(float(v)) if not isinstance(v, int) else v}</v></c>' if _num(v) is not None \
            else f'<c r="{ref}" s="{s}"/>'

    def fcell(ref, s, formula, value):
        if value is None or value == "":
            return f'<c r="{ref}" s="{s}" t="str"><f>{_x(formula)}</f><v></v></c>'
        if isinstance(value, str):
            return f'<c r="{ref}" s="{s}" t="str"><f>{_x(formula)}</f><v>{_x(value)}</v></c>'
        return f'<c r="{ref}" s="{s}"><f>{_x(formula)}</f><v>{repr(float(value))}</v></c>'

    rows_xml = []
    for r, label in enumerate(labels, 1):
        sty = 1 if r == 1 else 2
        cells = txt(f"A{r}", sty, label) + "".join(f'<c r="{c}{r}" s="{sty}"/>' for c in COLS[1:])
        rows_xml.append(f'<row r="{r}" ht="{54.75 if r == 1 else 15.75}" customHeight="1">{cells}</row>')
    rows_xml.append('<row r="5" ht="31.5" customHeight="1">' + "".join(txt(f"{c}5", 3, h) for c, h in zip(COLS, HEADERS)) + "</row>")
    cf = []
    for i, a in enumerate(records):
        j = i + 6
        v = _row_values(a)
        rec = a.get("recipe") or {}
        d = a.get("details") or {}
        c = []
        c.append(numc(f"A{j}", 4, i + 1))
        c.append(txt(f"B{j}", 4, a["serial"]))
        c.append(txt(f"C{j}", 4, a.get("oem") or ""))
        c.append(numc(f"D{j}", 5, v["v55"]))
        c.append(numc(f"E{j}", 5, v["i55"]))
        fval = v["v55"] * v["i55"] if _num(v["v55"]) is not None and _num(v["i55"]) is not None else None
        c.append(fcell(f"F{j}", 6, f'IF(COUNT(D{j}:E{j})=2,D{j}*E{j},"")', fval))
        c.append(numc(f"G{j}", 5, v["ac"]))
        c.append(numc(f"H{j}", 5, v["amps"]))
        if "analyzer_pf55" in d:
            watts = d.get("ac_w55")
            jv = watts if v["pf_ok"] else None
            if v["pf_ok"]:
                c.append(fcell(f"I{j}", 5, f'IF(AND(COUNT(G{j}:H{j},J{j})=3,G{j}>0,H{j}>0,J{j}>0,J{j}<=G{j}*H{j}),J{j}/(G{j}*H{j}),"")', v["pf"]))
            else:
                ratio = _va_over_w({"ac_v": v["ac"], "ac_a": v["amps"]}, watts)
                if ratio is not None and ratio < 1:
                    formula = f'IFERROR("VA/|W| "&TEXT(G{j}*H{j}/ABS(J{j}),"0.000"),"Check PF")'
                    c.append(fcell(f"I{j}", 5, formula, f"VA/|W| {ratio:.3f}"))
                else:
                    c.append(txt(f"I{j}", 5, "Check PF" if watts is not None else ""))
            c.append(numc(f"J{j}", 6, watts))
        else:  # preserve the original calculation for historical records
            c.append(numc(f"I{j}", 5, v["pf"]))
            jv = None
            if v["pf_ok"]:
                jv = v["ac"] * v["amps"] * abs(v["pf"])
                c.append(fcell(f"J{j}", 6, f'IF(AND(COUNT(G{j}:I{j})=3,G{j}>0,H{j}>0,ABS(I{j})>0,ABS(I{j})<=1),G{j}*H{j}*ABS(I{j}),"")', jv))
            else:
                c.append(f'<c r="J{j}" s="6"/>')
        kv = fval / jv * 100 if fval is not None and jv else None
        if "analyzer_pf55" in d and not v["pf_ok"]:
            c.append(numc(f"K{j}", 6, None))
        else:
            c.append(fcell(f"K{j}", 6, f'IF(AND(ISNUMBER(F{j}),ISNUMBER(J{j}),J{j}>0),F{j}/J{j}*100,"")', kv))
        c.append(numc(f"L{j}", 5, v["ocv"]))
        c.append(numc(f"M{j}", 5, v["cutoff"]))
        c.append(numc(f"N{j}", 5, v["peak"]))
        ov = v["cutoff"] * v["peak"] if _num(v["cutoff"]) is not None and _num(v["peak"]) is not None else None
        c.append(fcell(f"O{j}", 6, f'IF(COUNT(M{j}:N{j})=2,M{j}*N{j},"")', ov))
        c.append(f'<c r="P{j}" s="4"/>')
        res = {"PASS": "Pass", "FAIL": "Fail"}.get(a.get("result"), "Review")
        if a.get("result") in ("PASS", "FAIL") and rec:
            f = (f'IF(COUNT(L{j}:N{j})<3,"Review",IF(AND(N{j}>{rec["peak_min"]:g},M{j}>={rec["low"]:g},'
                 f'M{j}<={rec["high"]:g}),"Pass","Fail"))')
            c.append(fcell(f"Q{j}", 4, f, res))
        else:
            c.append(txt(f"Q{j}", 4, res))
        c.append(f'<c r="R{j}" s="4"/>')
        c.append(txt(f"S{j}", 4, _start_of(a, by_id, session)))
        rows_xml.append(f'<row r="{j}" ht="23" customHeight="1">{"".join(c)}</row>')
        cf.append(f'<conditionalFormatting sqref="K{j}"><cfRule type="expression" dxfId="0" priority="{i + 1}">'
                  f'<formula>AND(ISNUMBER(K{j}),OR(K{j}&lt;{rec.get("warning", 90):g},K{j}&gt;100))</formula></cfRule></conditionalFormatting>')
    n = len(records)
    if n:
        cf.append(f'<conditionalFormatting sqref="I6:I{n + 5}"><cfRule type="expression" dxfId="0" priority="{n + 1}">'
                  f'<formula>OR(NOT(ISNUMBER(I6)),I6&lt;0,NOT(ISNUMBER(J6)))</formula></cfRule></conditionalFormatting>')
    cols = "<cols>" + "".join(f'<col min="{i}" max="{i}" width="{w}" customWidth="1"/>' for i, w in enumerate(widths, 1)) + "</cols>"
    merges = "<mergeCells count=\"4\">" + "".join(f'<mergeCell ref="A{r}:S{r}"/>' for r in range(1, 5)) + "</mergeCells>"
    drawing = '<drawing r:id="rId1"/>' if logo_png else ""
    NS = ('xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
          'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"')
    sheet = (f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><worksheet {NS}><sheetPr><pageSetUpPr fitToPage="1"/></sheetPr>'
             f'<sheetViews><sheetView workbookViewId="0"/></sheetViews><sheetFormatPr defaultRowHeight="15"/>{cols}'
             f'<sheetData>{"".join(rows_xml)}</sheetData>{merges}{"".join(cf)}'
             f'<pageMargins left="0.5" right="0.5" top="0.5" bottom="0.5" header="0.3" footer="0.3"/>'
             f'<pageSetup orientation="landscape" fitToHeight="0"/>{drawing}</worksheet>')
    return _pack_xlsx(sheet, _pdi_styles(), "PDI", logo_png)


def _pdi_styles():
    return ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
              '<numFmts count="1"><numFmt numFmtId="164" formatCode="0.000"/></numFmts>'
              '<fonts count="3"><font><sz val="11"/><name val="Calibri"/></font><font><b/><sz val="18"/><name val="Calibri"/></font>'
              '<font><b/><sz val="11"/><name val="Calibri"/></font></fonts>'
              '<fills count="3"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill>'
              '<fill><patternFill patternType="solid"><fgColor rgb="FFDDE7EE"/></patternFill></fill></fills>'
              '<borders count="2"><border><left/><right/><top/><bottom/><diagonal/></border>'
              '<border><left style="thin"/><right style="thin"/><top style="thin"/><bottom style="thin"/><diagonal/></border></borders>'
              '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
              '<cellXfs count="7"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
              '<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1" applyAlignment="1"><alignment horizontal="center" vertical="center"/></xf>'
              '<xf numFmtId="0" fontId="2" fillId="0" borderId="0" xfId="0" applyFont="1" applyAlignment="1"><alignment horizontal="center"/></xf>'
              '<xf numFmtId="0" fontId="2" fillId="2" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment horizontal="center" vertical="center" wrapText="1"/></xf>'
              '<xf numFmtId="0" fontId="0" fillId="0" borderId="1" xfId="0" applyBorder="1" applyAlignment="1"><alignment horizontal="center" vertical="center"/></xf>'
              '<xf numFmtId="164" fontId="0" fillId="0" borderId="1" xfId="0" applyNumberFormat="1" applyBorder="1" applyAlignment="1"><alignment horizontal="center" vertical="center"/></xf>'
              '<xf numFmtId="2" fontId="0" fillId="0" borderId="1" xfId="0" applyNumberFormat="1" applyBorder="1" applyAlignment="1"><alignment horizontal="center" vertical="center"/></xf>'
              '</cellXfs><cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
              '<dxfs count="1"><dxf><fill><patternFill><bgColor rgb="FFFFC7CE"/></patternFill></fill></dxf></dxfs></styleSheet>')


def _pack_xlsx(sheet, styles, title, logo_png=None):
    NS = ('xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
          'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"')
    ct = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
          '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
          '<Default Extension="xml" ContentType="application/xml"/>' + ('<Default Extension="png" ContentType="image/png"/>' if logo_png else "") +
          '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
          '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
          '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>' +
          ('<Override PartName="/xl/drawings/drawing1.xml" ContentType="application/vnd.openxmlformats-officedocument.drawing+xml"/>' if logo_png else "") +
          '</Types>')
    parts = {
        "[Content_Types].xml": ct,
        "_rels/.rels": '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>',
        "xl/workbook.xml": f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><workbook {NS}><sheets><sheet name="{_x(title)}" sheetId="1" r:id="rId1"/></sheets><calcPr fullCalcOnLoad="1"/></workbook>',
        "xl/_rels/workbook.xml.rels": '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/><Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/></Relationships>',
        "xl/styles.xml": styles,
        "xl/worksheets/sheet1.xml": sheet,
    }
    if logo_png:
        parts["xl/worksheets/_rels/sheet1.xml.rels"] = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/drawing" Target="../drawings/drawing1.xml"/></Relationships>')
        parts["xl/drawings/_rels/drawing1.xml.rels"] = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="../media/image1.png"/></Relationships>')
        parts["xl/drawings/drawing1.xml"] = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><xdr:wsDr xmlns:xdr="http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                                           '<xdr:oneCellAnchor><xdr:from><xdr:col>0</xdr:col><xdr:colOff>95250</xdr:colOff><xdr:row>0</xdr:row><xdr:rowOff>95250</xdr:rowOff></xdr:from><xdr:ext cx="1600000" cy="560000"/>'
                                           '<xdr:pic><xdr:nvPicPr><xdr:cNvPr id="2" name="Logo"/><xdr:cNvPicPr/></xdr:nvPicPr><xdr:blipFill><a:blip r:embed="rId1"/><a:stretch><a:fillRect/></a:stretch></xdr:blipFill>'
                                           '<xdr:spPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="1600000" cy="560000"/></a:xfrm><a:prstGeom prst="rect"><a:avLst/></a:prstGeom></xdr:spPr></xdr:pic><xdr:clientData/></xdr:oneCellAnchor></xdr:wsDr>')
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in parts.items():
            z.writestr(name, data)
        if logo_png:
            z.writestr("xl/media/image1.png", logo_png)
    return buf.getvalue()


# ------------------------------------------------------------------- CSV
def _csv(rows) -> str:
    def cell(v):
        t = "" if v is None else str(v)
        if isinstance(v, str) and re.match(r"^[=+@\-\t\r]", t):
            t = "'" + t
        return '"' + t.replace('"', '""') + '"'
    return "﻿" + "\r\n".join(",".join(cell(v) for v in row) for row in rows) + "\r\n"


FULL_HEADERS = ["Work order", "Stage", "Operator", "Session UTC", "Session date and time", "Serial", "OEM", "Run number", "Result", "OCV V",
                "Cutoff V", "53 V avg A", "55 V avg A", "55 V AKASA efficiency %", "55 V mean AC W", "End UTC", "Recipe",
                "53 V mean V", "53 V mean DC W", "53 V mean AC W", "53 V efficiency %", "55 V mean V", "55 V mean DC W",
                "Mode", "Range start", "Range end", "Serial attempt", "Retest", "Previous result", "Previous run UTC",
                "Run UTC", "Status", "Reason", "Endpoint", "OFF verified", "Local verified", "Max A", "Max W", "Max AC W",
                "55 V AC V", "55 V AC A", "Sample count", "53 V PF", "55 V PF", "53 V Hz", "55 V Hz", "53 V EIC DC A",
                "55 V EIC DC A", "Peak taper V", "Zero current V", "Last loaded V", "Last stable mean A",
                "Zero observed at setting A", "Taper endpoint", "55 V validated measured efficiency %", "Measured peak W",
                "55 V PF-adjusted AC W", "Last stable setting A", "Recipe settings", "Cutoff source", "Simulation",
                "Warnings", "Attempt ID", "53 V analyzer PF", "55 V analyzer PF",
                "53 V VA/|W| (diagnostic)", "55 V VA/|W| (diagnostic)"]


def full_csv(session: dict, attempts: list, sessions=None) -> str:
    by_id = _sessions_of(session, sessions)
    out = [FULL_HEADERS]
    for i, a in enumerate(latest_per_serial(attempts), 1):
        m, d = a.get("measurements") or {}, a.get("details") or {}
        rec = a.get("recipe") or {}
        # Each row names the operator who ran that attempt (a session can change hands between shifts).
        op = (by_id.get(a.get("session_id")) or session).get("operator") or {}
        ao = a.get("operator") if isinstance(a.get("operator"), dict) and a["operator"].get("name") else op
        opname = ao.get("name", "") + (f" ({ao['employee_id']})" if ao.get("employee_id") else "")
        own = by_id.get(a.get("session_id")) or session
        rng = (sr.pad(own["range_first"]), sr.pad(own["range_last"])) if own.get("range_first") is not None else ("", "")
        out.append([own.get("work_order") or "", own["stage"], opname, own["id"], _start_of(a, by_id, session), a["serial"], a.get("oem") or "", i,
                    a.get("result"), m.get("ocv_v"), m.get("cutoff_v"), d.get("i53"), d.get("i55"), m.get("efficiency_pct"),
                    d.get("ac_w55"), a.get("finished_at"), "AKASA " + str(rec.get("recipe", "")), d.get("v53"), d.get("w53"),
                    d.get("ac_w53"), d.get("eff53_pct"), d.get("v55"), d.get("w55"), "wo" if own["mode"] == "wo" else "single",
                    rng[0], rng[1], a["attempt_no"], "YES" if a.get("retest") else "NO", a.get("previous_result"),
                    a.get("previous_attempt_id"), a["id"], a.get("status"), "; ".join(a.get("reasons") or []), d.get("event"),
                    d.get("off_verified"), d.get("local_verified"), m.get("peak_a"), m.get("max_power_w"), d.get("max_ac_w"),
                    (m.get("v55") or {}).get("ac_v"), (m.get("v55") or {}).get("ac_a"), d.get("reading_count"), d.get("pf53"),
                    d.get("pf55"), d.get("hz53"), d.get("hz55"), d.get("eic_dc_a53"), d.get("eic_dc_a55"), d.get("peak_taper_v"),
                    d.get("zero_v"), d.get("last_loaded_v"), d.get("last_stable_a"), d.get("cutoff_set_a"), d.get("endpoint"),
                    d.get("measured_eff55_pct"), d.get("measured_peak_w"), d.get("calculated_ac_w55"), d.get("last_set_a"),
                    json.dumps(rec, sort_keys=True), d.get("cutoff_source"), "YES" if a.get("simulation") else "",
                    "; ".join(a.get("warnings") or []), a["id"], d.get("analyzer_pf53"), d.get("analyzer_pf55"),
                    _va_over_w(m.get("v53"), d.get("ac_w53")), _va_over_w(m.get("v55"), d.get("ac_w55"))])
    return _csv(out)


def range_csv(session: dict, attempts: list, sessions=None) -> str:
    """Work-order range sheet. With `sessions` (id -> session) it covers every session of the work order."""
    by_id = _sessions_of(session, sessions)
    out = [["Work order", "Stage", "Session date and time", "Start", "End", "Number", "Scanned serial", "Latest result",
            "Attempts in WO", "Repeat", "Last test UTC", "Previous result", "Range changes UTC"]]
    if session.get("range_first") is None:
        return _csv(out)
    changes = []
    for sid in sorted(by_id, key=lambda k: by_id[k].get("created_at") or ""):
        changes.extend(by_id[sid].get("changes") or [])
    slots = {}
    for a in attempts:
        own = by_id.get(a.get("session_id")) or session
        n = sr.position(a, own.get("worklist"))
        if n is not None:
            key = (n, sr.identity(a))
            prev = slots.get(key)
            slots[key] = (a, (prev[1] if prev else 0) + 1)
    for (n, _), (a, cnt) in sorted(slots.items()):
        own = by_id.get(a.get("session_id")) or session
        first, last = own.get("range_first"), own.get("range_last")
        if first is None or not first <= n <= last:
            continue
        out.append([own.get("work_order") or "", own["stage"], _start_of(a, by_id, session), sr.pad(first), sr.pad(last),
                    sr.pad(n), a.get("oem") or a["serial"], a.get("result") or "PENDING", cnt,
                    "YES" if a.get("retest") or cnt > 1 else "", a["id"], a.get("previous_result"),
                    json.dumps(changes) if len(out) == 1 else ""])
    return _csv(out)


# ------------------------------------------------------------------ backup
def backup_dict(session: dict, attempts: list, readings_of, exported_at: str) -> dict:
    runs = []
    for a in attempts:
        r = dict(a)
        r["readings"] = readings_of(a["id"])
        runs.append(r)
    s = {k: session[k] for k in ("id", "mode", "work_order", "stage", "operator", "range_first", "range_last",
                                  "initial_first", "initial_last", "changes", "worklist", "created_at", "ended_at", "simulation")}
    s["mode"] = "wo" if session["mode"] == "wo" else "single"
    s["runs"] = runs
    return {"format": BACKUP_FORMAT, "exported_at": exported_at, "session": s}


def validate_backup(doc) -> tuple:
    """Return (session dict ready for the store, attempts list). Raises ValueError with a clear message."""
    bad = "Choose a session JSON from this application."
    if not isinstance(doc, dict) or doc.get("format") != BACKUP_FORMAT or not isinstance(doc.get("session"), dict):
        raise ValueError(bad)
    s = doc["session"]
    if not isinstance(s.get("id"), str) or not s["id"] or s.get("mode") not in ("wo", "single", "individual") \
            or s.get("stage") not in ("pdi", "pre_potting", "post_potting") or not isinstance(s.get("runs"), list) \
            or not isinstance(s.get("operator"), dict):
        raise ValueError(bad)
    if s["mode"] == "wo":
        if not isinstance(s.get("work_order"), str) or s.get("range_first") is None:
            raise ValueError(bad)
        sr.validate_range(str(s["range_first"]), str(s["range_last"]))
    runs = []
    for r in s["runs"]:
        if not (isinstance(r, dict) and isinstance(r.get("id"), str) and isinstance(r.get("serial"), str) and (sr.normalise(r["serial"]) or (isinstance(r.get("oem"), str) and sr.normalise(r["oem"])))
                and r.get("session_id") == s["id"] and isinstance(r.get("readings", []), list)
                and all(isinstance(t, dict) for t in r.get("readings", []))
                and r.get("result") in ("PASS", "FAIL", "REVIEW", "SIMULATION") and isinstance(r.get("recipe"), dict)
                and isinstance(r.get("attempt_no"), int) and isinstance(r.get("started_at"), str)):
            raise ValueError("Invalid attempt data")
        runs.append(r)
    sess = {k: s.get(k) for k in ("id", "work_order", "stage", "operator", "range_first", "range_last", "initial_first",
                                   "initial_last", "changes", "worklist", "created_at", "ended_at", "simulation")}
    sess["mode"] = "wo" if s["mode"] == "wo" else "individual"
    sess["changes"] = s.get("changes") or []
    sess["created_at"] = s.get("created_at") or s["id"]
    sess["simulation"] = bool(s.get("simulation"))
    return sess, runs
