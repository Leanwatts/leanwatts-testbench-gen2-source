"""BAXY/CE 4855 inspection in a separate station store, with the common PDI session lifecycle."""
from dataclasses import dataclass
from pathlib import Path
import json

from . import exports
from .. import maynuo
from .station import Profile, StationCycle
from .grading import Verdict
from .load import MaynuoPdiLoad
from .recipe import Recipe
from .service import PdiService

FIELDS = (
    ("cv1", "First CV (V)", 53, 50, 55, 0.1),
    ("cv2", "Second CV (V)", 55, 51, 55.5, 0.1),
    ("current", "BMS current (A)", 55, 1, 55, 0.1),
    ("request_v", "BMS voltage limit (V)", 0, 0, 59, 0.1),
    ("minimum", "Minimum stable current (A)", 0, 0, 55, 0.1),
    ("maximum", "Maximum current (A)", 55, 1, 55, 0.1),
    ("firmware", "Firmware byte", 5, 0, 255, 1),
    ("index", "CAN adapter index", 0, 0, 31, 1),
    ("timeout", "OCV timeout (s)", 120, 30, 240, 1),
)


@dataclass(frozen=True)
class CanRecipe(Recipe):
    cv1: float = 53
    cv2: float = 55
    current: float = 55
    request_v: float = 0
    minimum: float = 0
    maximum: float = 55
    firmware: int = 5
    index: int = 0

    def to_dict(self):
        return {"recipe": "BAXY-CE-4855-R5", **{k: getattr(self, k) for k, *_ in FIELDS}}

    @classmethod
    def parse(cls, data):
        values = {}
        for k, label, default, lo, hi, step in FIELDS:
            x = data.get(k, default)
            if type(x) not in (int, float) or not lo <= x <= hi or abs(round(x / step) - x / step) > 1e-6:
                raise ValueError(f"Check {label}")
            values[k] = int(x) if step == 1 else x
        r = cls(**values, peak_min=values["minimum"] - 0.000001)
        if not 50 <= r.cv1 < r.cv2 < r.request_v <= 59:
            raise ValueError("Set the approved BMS voltage above both increasing CV points.")
        if not 0 < r.minimum <= r.current <= r.maximum <= 55:
            raise ValueError("Set the approved minimum and maximum around the requested current.")
        return r


class StationLoad(MaynuoPdiLoad):
    required = (55, 59, 3100)

    @classmethod
    def for_port(cls, port, **kw):
        return cls(maynuo.MaynuoLoad(maynuo.SerialSettings(port=port), 59, 55, 3100), **kw)


class CanInspection(PdiService):
    variant = "baxy"
    fields = FIELDS
    sections = (("Test points", ("cv1", "cv2", "current", "timeout")),
                ("Limits", ("request_v", "minimum", "maximum")),
                ("CAN", ("firmware", "index")))
    required_limits = ("request_v", "minimum")
    description = "Local CAN profile required. Verify OEM and firmware, measure OCV and both CV points, then stop."

    def __init__(self, data_dir, *, monitor_factory=None, load_factory=StationLoad.for_port, **kwargs):
        super().__init__(data_dir, load_factory=load_factory, **kwargs)
        self.monitor_factory = monitor_factory

    def recipe(self):
        row = self.store.db.execute("SELECT value FROM meta WHERE key='baxy'").fetchone()
        if row:
            try:
                return CanRecipe.parse(json.loads(row["value"]))
            except (ValueError, AttributeError, TypeError):
                pass
        return CanRecipe()

    def validate_run(self):
        profile = Profile.read()
        CanRecipe.parse(self.recipe().to_dict())
        return profile

    def make_cycle(self, oem, load, eic, recipe, **kwargs):
        return StationCycle(load, eic, recipe, profile=self._profile, serial=oem,
                            factory=self.monitor_factory, **kwargs)

    def grade_can(self, recipe, meas, det, outcome, simulation):
        info = det["can"] = getattr(outcome, "station", {})
        det["endpoint"] = "CAN STOP" if info.get("stopped") else "UNVERIFIED"
        det["cutoff_source"] = None
        meas["max_power_w"] = max((q["power"] for q in outcome.rows if q.get("on") and q.get("power") is not None), default=None)
        reasons = [outcome.why] if outcome.why else []
        if not (outcome.off and outcome.local and info.get("stopped")):
            reasons.append("Check charger stop, load OFF and local control")
        if not info.get("verified"):
            reasons.append("CAN identity unverified")
        if outcome.status != "complete" or reasons:
            return Verdict("SIMULATION" if simulation else "REVIEW", reasons)
        for n, k in enumerate(("i53", "i55"), 1):
            if det.get(k) is None or not recipe.minimum <= det[k] <= recipe.maximum:
                reasons.append(f"Point {n} outside current limits")
        return Verdict("SIMULATION" if simulation else "FAIL" if reasons else "PASS", reasons)

    def save_recipe(self, values):
        recipe = CanRecipe.parse({**self.recipe().to_dict(), **values})
        self.store.db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('baxy',?)", (json.dumps(recipe.to_dict()),))
        return recipe

    def _run_locked(self, sess, sc, cb, stop):
        self._profile = self.validate_run()
        return super()._run_locked(sess, sc, cb, stop)

    def report_basename(self, session_id):
        return "LW_PDI_BAXY_4855_" + super().report_basename(session_id)

    def export_full_csv(self, session_id, dest):
        session, rows, by_id = self._scope_data(session_id)
        header = ["Variant", "Work order", "Session", "Session date and time", "OEM serial", "Operator", "Attempt", "Retest", "Finished UTC",
                  "Result", "Expected firmware", "Read firmware", "Charger IDs", "Read serial", "CAN verified",
                  "CAN stopped", "Charger temperature C", "Requested A", "BMS limit V", "Min A", "Max A", "OCV V"]
        for n in (1, 2):
            header.extend(f"Point {n} {field}" for field in ("Target V", "DC V", "DC A", "DC W", "AC V", "AC A", "AC W", "Hz", "PF", "Efficiency %"))
        header.extend(["Peak A", "Peak W", "Load off", "Local control", "Reasons", "Warnings", "Attempt ID"])
        report = [header]
        for a in exports.latest_per_serial(rows):
            d, m, r = a["details"] or {}, a["measurements"] or {}, a["recipe"]
            can = d.get("can", {})
            own = by_id.get(a["session_id"]) or session
            row = ["BAXY/CE Gen2 4855 LCD", own.get("work_order"), own["id"], exports.session_start_text(own["created_at"]),
                   a["oem"], (a.get("operator") or own["operator"]).get("name"), a["attempt_no"], a["retest"],
                   a.get("finished_at"), a["result"], r.get("firmware"), can.get("firmware"), can.get("ids"),
                   can.get("serial"), can.get("verified"), can.get("stopped"), can.get("temperature_c"),
                   r.get("current"), r.get("request_v"), r.get("minimum"), r.get("maximum"), m.get("ocv_v")]
            for n, suffix in enumerate(("53", "55"), 1):
                pt = m.get("v" + suffix) or {}
                dc, ac = d.get("w" + suffix), d.get("ac_w" + suffix)
                row.extend([r.get(f"cv{n}"), pt.get("v"), pt.get("a"), dc, pt.get("ac_v"), pt.get("ac_a"), ac,
                            d.get("hz" + suffix), pt.get("pf"), 100 * dc / abs(ac) if ac and dc is not None and pt.get("pf") else None])
            report.append(row + [m.get("peak_a"), m.get("max_power_w"), d.get("off_verified"), d.get("local_verified"),
                                 " | ".join(a["reasons"] or []), " | ".join(a["warnings"] or []), a["id"]])
        Path(dest).write_text(exports._csv(report), encoding="utf-8", newline="")
