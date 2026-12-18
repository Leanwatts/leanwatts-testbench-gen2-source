import csv
import io
import re
import unittest
import zipfile
from xml.etree import ElementTree as ET

from leanwatts_can.pdi import exports
from leanwatts_can.tests.test_pdi_support import OEM, SERIAL, PdiTestCase

NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
PNG = bytes.fromhex("89504E470D0A1A0A0000000D49484452000000010000000108060000001F15C4890000000D49444154789C6360000002000001E221BC330000000049454E44AE426082")


def serial(n):
    return f"25A71226{n:04d}SB50AL", f"WO-S00479-1-{n:03d}"


class ExcelTests(PdiTestCase):
    def build(self, logo=False):
        b = self.bench()
        s = b.session(first=1, last=5)
        b.run(s, *serial(1))
        b.load_kw["collapse_a"] = None
        b.run(s, *serial(2))                 # REVIEW
        b.load_kw["collapse_a"] = 0.5
        b.run(s, *serial(1), confirm=True)   # retest of 1 -> still one row for serial 1
        if logo:
            (b.tmp / "akasa_logo.png").write_bytes(PNG)
        out = b.tmp / "r.xlsx"
        b.svc.export_akasa_xlsx(s.id, out, "2026-12-15")
        return b, s, out

    def sheet(self, out):
        with zipfile.ZipFile(out) as z:
            self.assertIsNone(z.testzip())
            return ET.fromstring(z.read("xl/worksheets/sheet1.xml")), z.namelist()

    def cells(self, root):
        out = {}
        for c in root.iter("{%s}c" % NS["m"]):
            t = c.find("m:is/m:t", NS)
            f = c.find("m:f", NS)
            v = c.find("m:v", NS)
            out[c.get("r")] = {"text": t.text if t is not None else None, "f": f.text if f is not None else None,
                               "v": v.text if v is not None else None}
        return out

    def test_valid_zip_with_sheet_xml_and_workbook(self):
        b, s, out = self.build()
        root, names = self.sheet(out)
        for n in ("[Content_Types].xml", "xl/workbook.xml", "xl/styles.xml", "xl/worksheets/sheet1.xml"):
            self.assertIn(n, names)
        for n in names:
            if n.endswith(".xml") or n.endswith(".rels"):
                ET.fromstring(zipfile.ZipFile(out).read(n))
        self.assertFalse(any("media" in n for n in names))  # logo is never bundled unless the local file exists

    def test_title_rows_headers_and_columns(self):
        b, s, out = self.build()
        root, _ = self.sheet(out)
        c = self.cells(root)
        self.assertEqual(c["A1"]["text"], "AKASA CLEAN ENERGY PVT.LTD.")
        self.assertEqual(c["A2"]["text"], "PDI REPORT – AKASA CHARGER")
        self.assertEqual(c["A3"]["text"], "DISPATCHED ON: 15-12-2026")
        self.assertEqual(c["A4"]["text"], "Charger specification:  57V 25A")
        merges = sorted(m.get("ref") for m in root.iter("{%s}mergeCell" % NS["m"]))
        self.assertEqual(merges, ["A1:S1", "A2:S2", "A3:S3", "A4:S4"])
        headers = [c[f"{col}5"]["text"] for col in "ABCDEFGHIJKLMNOPQRS"]
        self.assertEqual(headers, exports.HEADERS)
        self.assertEqual(len(headers), 19)
        self.assertEqual(headers[-1], "Session date and time")
        self.assertIn("Maximum Cut-Off Voltage ( V)", headers)
        self.assertEqual(len(list(root.iter("{%s}col" % NS["m"]))), 19)

    def test_data_from_row_6_one_latest_row_per_serial_with_formulas(self):
        b, s, out = self.build()
        c = self.cells(root := self.sheet(out)[0])
        rows = sorted({int(re.sub(r"\D", "", k)) for k in c if re.sub(r"\D", "", k) and int(re.sub(r"\D", "", k)) >= 6})
        self.assertEqual(rows, [6, 7])  # serial 1 (latest attempt) and serial 2: two rows only
        self.assertEqual((c["A6"]["v"], c["B6"]["text"], c["C6"]["text"]), ("1", serial(1)[0], OEM))
        self.assertEqual(c["B7"]["text"], serial(2)[0])
        self.assertEqual(c["F6"]["f"], 'IF(COUNT(D6:E6)=2,D6*E6,"")')
        self.assertIn("J6/(G6*H6)", c["I6"]["f"])
        self.assertAlmostEqual(float(c["I6"]["v"]), 0.99)
        self.assertAlmostEqual(float(c["J6"]["v"]), 55 * 24.5 / 0.95)
        self.assertEqual(c["K6"]["f"], 'IF(AND(ISNUMBER(F6),ISNUMBER(J6),J6>0),F6/J6*100,"")')
        self.assertEqual(c["O6"]["f"], 'IF(COUNT(M6:N6)=2,M6*N6,"")')
        self.assertEqual(c["Q6"]["f"], 'IF(COUNT(L6:N6)<3,"Review",IF(AND(N6>24,M6>=56.8,M6<=57.2),"Pass","Fail"))')
        self.assertEqual(c["Q6"]["v"], "Pass")
        self.assertAlmostEqual(float(c["D6"]["v"]), 55.0)
        self.assertAlmostEqual(float(c["E6"]["v"]), 24.5)
        self.assertAlmostEqual(float(c["F6"]["v"]), 55.0 * 24.5)
        self.assertAlmostEqual(float(c["L6"]["v"]), 57.3)
        self.assertAlmostEqual(float(c["M6"]["v"]), 57.1)
        self.assertAlmostEqual(float(c["N6"]["v"]), 24.6)
        self.assertAlmostEqual(float(c["K6"]["v"]), 95.0, 3)
        self.assertIsNone(c["P6"]["text"])  # AKASA person stays blank
        self.assertIsNone(c["R6"]["text"])
        # incomplete result stays Review, as plain text with no formula
        self.assertEqual((c["Q7"]["text"], c["Q7"]["f"]), ("Review", None))
        self.assertNotIn("M7", {k for k, v in c.items() if v["v"]})  # no cutoff for an incomplete run

    def test_limits_in_formula_come_from_the_attempt(self):
        b = self.bench()
        b.svc.save_recipe({"low": 56.9, "high": 57.15, "peak_min": 20})
        s = b.session()
        b.run(s, *serial(1))
        out = b.tmp / "x.xlsx"
        b.svc.export_akasa_xlsx(s.id, out, "2026-12-15")
        c = self.cells(self.sheet(out)[0])
        self.assertIn("N6>20", c["Q6"]["f"])
        self.assertIn("M6>=56.9", c["Q6"]["f"])
        self.assertIn("M6<=57.15", c["Q6"]["f"])

    def test_inconsistent_power_keeps_signed_watts_and_labels_ratio(self):
        b = self.bench()
        b.eic_kw = {"fixed": dict(t=0, ac_v=214.1, ac_a=6.855, ac_w=-1503.0, pf=1.0, hz=50.0, ac_kwh=0, dc_v=55, dc_a=24, dc_w=1300, dc_kwh=0)}
        s = b.session()
        r = b.run(s, *serial(1))
        self.assertEqual(r.result, "PASS", r.reasons)
        self.assertTrue(any("inconsistent" in w for w in r.warnings), r.warnings)
        self.assertIsNone(r.measurements["efficiency_pct"])
        out = b.tmp / "n.xlsx"
        b.svc.export_akasa_xlsx(s.id, out, "2026-12-15")
        c = self.cells(self.sheet(out)[0])
        self.assertAlmostEqual(float(c["J6"]["v"]), -1503)
        self.assertEqual(c["I6"]["v"], "VA/|W| 0.976")
        self.assertIn("G6*H6/ABS(J6)", c["I6"]["f"])
        self.assertIsNone(c["K6"]["v"])

    def test_logo_only_when_local_file_exists(self):
        b, s, out = self.build(logo=True)
        root, names = self.sheet(out)
        self.assertIn("xl/media/image1.png", names)
        self.assertIn("xl/drawings/drawing1.xml", names)
        self.assertIsNotNone(root.find("m:drawing", NS))

    def test_dispatch_date_formats(self):
        self.assertEqual(exports.dispatch_text("2026-12-15"), "15-12-2026")
        self.assertEqual(exports.dispatch_text("15-12-2026"), "15-12-2026")
        import datetime
        self.assertEqual(exports.dispatch_text(datetime.date(2026, 12, 5)), "05-12-2026")
        self.assertEqual(exports.dispatch_text(None), "")


class CsvTests(PdiTestCase):
    def test_full_and_range_csv(self):
        b = self.bench()
        s = b.session(first=1, last=5)
        b.run(s, *serial(1))
        b.run(s, *serial(3))
        full, rng = b.tmp / "f.csv", b.tmp / "r.csv"
        b.svc.export_full_csv(s.id, full)
        b.svc.export_range_csv(s.id, rng)
        text = full.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("﻿"))
        rows = list(csv.reader(io.StringIO(text.lstrip("﻿"))))
        self.assertEqual(rows[0], exports.FULL_HEADERS)
        self.assertEqual(len(rows), 3)
        self.assertEqual(len(rows[1]), len(exports.FULL_HEADERS))
        h = {k: i for i, k in enumerate(rows[0])}
        self.assertEqual(rows[1][h["Serial"]], serial(1)[0])
        self.assertEqual(rows[1][h["Result"]], "PASS")
        self.assertEqual(rows[1][h["Cutoff V"]], "57.1")
        self.assertEqual(rows[1][h["Range start"]], "0001")
        self.assertEqual(rows[1][h["Operator"]], "Test Operator (LW-131)")
        self.assertEqual(rows[1][h["Cutoff source"]], "Last stable loaded mean")
        rr = list(csv.reader(io.StringIO(rng.read_text(encoding="utf-8").lstrip("﻿"))))
        self.assertEqual(rr[0][2], "Session date and time")
        self.assertEqual([r[5] for r in rr[1:]], ["0001", "0003"])  # tested positions only
        self.assertEqual(rr[1][7], "PASS")
        self.assertRegex(rr[1][2], r"^\d{2}-\d{2}-\d{4} \d{2}:\d{2}$")
        self.assertEqual(rows[0][4], "Session date and time")
        self.assertEqual(rows[1][h["Session date and time"]], rr[1][2])

    def test_csv_formula_injection_guard(self):
        out = exports._csv([["=cmd", "+1", "ok", 5, None]])
        self.assertIn("\"'=cmd\"", out)
        self.assertIn("\"'+1\"", out)


if __name__ == "__main__":
    unittest.main()
