"""Offline print report. No external assets or script."""
from html import escape

from .exports import session_start_text


def txt(v):
    return escape(str(v)) if v is not None and v != "" else "—"


def num(v, digits=2):
    return f"{v:.{digits}f}" if isinstance(v, (int, float)) else "—"


def render(session, rows, by_id):
    parts = ["""<!doctype html><html lang="en"><meta charset="utf-8">
<title>Leanwatts | BAXY 16S inspection</title>
<style>
*{box-sizing:border-box}body{max-width:950px;margin:auto;padding:24px;color:#142f46;
font:15px/1.45 'Segoe UI',sans-serif;background:#edf3f6}
article{background:white;padding:4%;margin-bottom:24px;border-top:6px solid #008477}
header,footer{display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap}
header,b{color:#086a63;font-weight:700;letter-spacing:1px}h1{font-size:23px;overflow-wrap:anywhere}
h2{font-size:16px;margin:22px 0 6px}p,footer{color:#526778}
strong{color:#994500;border:2px solid;padding:3px 14px;border-radius:5px}
.pass{color:#00704c}.fail{color:#b42c26}table{width:100%;border-collapse:collapse;font-size:14px}
td,th{padding:7px;text-align:right;border-bottom:1px solid #d6e1e7}th{background:#f0f6f9}
td:first-child,th:first-child{text-align:left}footer{font-size:12px;margin-top:24px}
@page{size:A4;margin:12mm}@media print{body{background:white;padding:0;font-size:13px}
article{break-before:page;margin:0;padding:3% 0}article:first-of-type{break-before:auto}}
</style><body>"""]
    if not rows:
        parts.append("<article>No completed inspections recorded.</article>")
    for i, a in enumerate(rows, 1):
        own = by_id.get(a.get("session_id")) or session
        d, m, r = a.get("details") or {}, a.get("measurements") or {}, a.get("recipe") or {}
        c = d.get("can") or {}
        result = "SIMULATION" if a.get("simulation") else a.get("result") or "PENDING"
        style = {"PASS": "pass", "FAIL": "fail"}.get(result, "")
        operator = (a.get("operator") or own.get("operator") or {}).get("name")
        parts.append(f"""<article><header><b>LEANWATTS &nbsp; / &nbsp; BAXY 16S</b>
        <strong class="{style}">{txt(result)}</strong></header>
        <h1>{txt(a.get("oem"))}</h1>
        <p>Gen2 4855 LCD &nbsp; · &nbsp; {txt(own.get("work_order") or "Individual inspection")}
        &nbsp; · &nbsp; {txt(operator)} &nbsp; · &nbsp; {txt(session_start_text(a.get("finished_at") or ""))} local</p>
        <h2>01 &nbsp; Charger identity and open circuit</h2>
        Firmware {txt(c.get("firmware"))} &nbsp; · &nbsp; OCV {num(m.get("ocv_v"),3)} V
        &nbsp; · &nbsp; Target {num(r.get("request_v"),1)} V &nbsp; · &nbsp; Trip {num(r.get("trip_v"),1)} V
        <p>CAN IDs &nbsp; {txt(c.get("ids"))}<br>Reported serial &nbsp; {txt(c.get("serial"))}</p>
        <h2>02 &nbsp; Load measurements</h2>
        <table><tr><th>CV target</th><th>Request A</th><th>DC V</th><th>DC A</th><th>DC W</th><th>AC W¹</th><th>PF¹</th></tr>""")
        for j, k in enumerate(("53", "55"), 1):
            t = m.get("v"+k) or {}
            parts.append(f'<tr><td>{num(r.get("cv"+str(j)),1)} V</td>' +
                         "".join(f"<td>{num(x)}</td>" for x in (r.get("current"), t.get("v"), t.get("a"),
                                 d.get("w"+k), d.get("ac_w"+k), t.get("pf"))) + "</tr>")
        parts.append("</table><p>¹ EIC reference data. AC power retains its recorded sign. A dash indicates unavailable data.</p>")
        unload = " → ".join(num(x["measured"]) for x in c.get("unload", []))
        parts.append(f'<h2>03 &nbsp; Control and shutdown</h2><p>Verified unload current (A) &nbsp; {txt(unload)}</p><table>')
        checks = [("CAN identity", c.get("verified"), "Firmware and serial"),
                  ("LCD confirmed", c.get("lcd_confirmed"), "SOC echoes (%)  " + " / ".join(map(str, c.get("soc_echoes", [])))),
                  ("CAN timeout", c.get("timeout_verified"), num(c.get("timeout_v"),3)+" V"),
                  ("Restart", c.get("restart_verified"), num(c.get("restart_v"),3)+" V"),
                  ("Final STOP", c.get("stopped"), num(c.get("final_v"),3)+" V"),
                  ("Maynuo OFF", d.get("off_verified"), "Local control " + txt(d.get("local_verified")))]
        for name, ok, detail in checks:
            parts.append(f"<tr><td>{name}</td><td>{txt(detail)}</td><td>{ {True:'Verified',False:'Unverified'}.get(ok,'—') }</td></tr>")
        parts.append("</table>")
        for note in (a.get("reasons") or []) + (a.get("warnings") or []) + c.get("eic_notes", []):
            parts.append(f"<p>{txt(note)}</p>")
        parts.append(f"""<footer><span>Latest inspection per serial · Attempt {txt(a.get("attempt_no"))}
        · {txt(a.get("id"))}</span><span>{i} / {len(rows)}</span></footer></article>""")
    return "".join(parts) + "</body></html>"
