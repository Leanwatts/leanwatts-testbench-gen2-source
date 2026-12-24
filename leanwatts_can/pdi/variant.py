"""BAXY/CE 4855 inspection in a separate station store, with the common PDI session lifecycle."""
from dataclasses import dataclass
from pathlib import Path
import json

from . import exports
from .. import maynuo
from ..can_monitor import MonitorClient
from .summary import firmware_hex, firmware_version, paired_estimate, point_estimate
from .protection import COLUMNS, ORDER, report_values
from .station import Profile, StationCycle, verify_station_driver
from .grading import Verdict
from .load import MaynuoPdiLoad
from .recipe import Recipe
from .service import Callbacks, PdiService

EXPECTED_FIRMWARE = 0x42  # Confirmed BAXY 16S firmware byte.
SCAN_MODES = {"shared": "Single shared barcode (legacy)", "both": "Work-order + AKASA serials",
              "work_order": "Work-order serial only", "akasa": "AKASA serial only"}

# Keep the editor, summary, snapshots and validation in execution order.
STEPS = (
    ("1  CAN + EIC", "Check the adapter, Maynuo and EIC. START at up to 5 A with the load OFF. "
     "Work-order serial checks Ops. AKASA serial checks CAN. Shared uses one label for both.", (
        ("index", "CAN adapter index", 0, 0, 31, 1),
        ("identity_s", "CAN identification timeout (s)", 12, 5, 12, 1),
        ("firmware", "Expected firmware", EXPECTED_FIRMWARE, 0, 255, 1),
        ("request_v", "START voltage / OCV target (V)", 58.4, 51, 58.4, 0.1),
        ("trip_v", "Voltage trip (V)", 59, 52, 59, 0.1),
        ("maximum", "Maximum measured current (A)", 12, 1, 56, 0.1),
        ("max_w", "Maximum DC power (W)", 710, 50, 3100, 1),
        ("minimum", "Stable current floor (A)", 8, 0.1, 55, 0.1),
    )),
    ("2  OCV", "Keep the load OFF until the voltage stabilizes. OCV and transition limits are separate from the two grading ranges.", (
        ("count", "Stable OCV readings", 5, 5, 10, 1),
        ("band", "Maximum spread (V)", 0.05, 0.01, 0.2, 0.01),
        ("timeout", "OCV timeout (s)", 120, 30, 240, 1),
        ("voltage_tolerance", "OCV and transition tolerance (± V)", 1, 0.1, 2, 0.1),
    )),
    ("3  SOC", "LCD confirmation requires both SOC echoes. CAN identity and electrical trips always run.", (
        ("run_soc", "Run SOC echo test", True, 0, 1, 1),
        ("run_lcd", "Confirm SOC on LCD after shutdown", True, 0, 1, 1),
        ("soc1", "First display (%)", 25, 0, 100, 1),
        ("soc2", "Second display (%)", 75, 0, 100, 1),
        ("soc_s", "Timeout per SOC echo (s)", 8, 3, 8, 1),
    )),
    ("4  Point 1", "Average five stable readings. Grade voltage and current independently. EIC efficiency assumes PF 1.", (
        ("cv1", "Setpoint 1 voltage (V)", 52, 50, 55, 0.1),
        ("current", "Setpoint 1 current (A)", 10, 1, 55, 0.1),
        ("v1_min", "Minimum voltage (V)", 51, 45, 59, 0.1),
        ("v1_max", "Maximum voltage (V)", 53, 45, 59, 0.1),
        ("a1_min", "Minimum current (A)", 8, 0.1, 56, 0.1),
        ("a1_max", "Maximum current (A)", 12, 0.1, 56, 0.1),
        ("point1_s", "Point 1 timeout (s)", 120, 10, 120, 1),
    )),
    ("5  Short + limit", "Clear a test to skip it. Skipped tests leave AFT incomplete. "
     "The 60 A check requires a compatible bridge. Electrical trips always apply.", (
        ("run_short", "Run short circuit and recovery", True, 0, 1, 1),
        ("short_s", "Maximum short duration (s)", 3, 0.1, 3, 0.1),
        ("recovery_s", "Maximum recovery time (s)", 6, 0.1, 30, 0.1),
        ("short_can_s", "Short and recovery CAN timeout (s)", 5, 1.5, 5, 0.1),
        ("short_zero_a", "Short shutdown threshold (A)", 0.05, 0.01, 1, 0.01),
        ("run_clamp", "Run current limiting test", True, 0, 1, 1),
        ("clamp_min", "Minimum limited output (A)", 53, 53, 55, 0.1),
        ("clamp_max", "Maximum limited output (A)", 55, 53, 55, 0.1),
    )),
    ("6  Point 2", "Reduce current before raising voltage. Brief dips during reduction must recover before raising CV. Zero seconds stops on the first dip.", (
        ("cv2", "Setpoint 2 voltage (V)", 54, 51, 57, 0.1),
        ("current2", "Setpoint 2 current (A)", 0, 0, 55, 0.1),
        ("v2_min", "Minimum voltage (V)", 53, 45, 59, 0.1),
        ("v2_max", "Maximum voltage (V)", 55, 45, 59, 0.1),
        ("a2_min", "Minimum current (A)", 8, 0.1, 56, 0.1),
        ("a2_max", "Maximum current (A)", 12, 0.1, 56, 0.1),
        ("point2_s", "Point 2 timeout (s)", 120, 10, 120, 1),
        ("transition_dip_s", "Current reduction dip window (s)", 1.5, 0, 2, 0.1),
    )),
    ("7  Unload", "Basic tests only sends CAN STOP at Point 2 and verifies shutdown before load OFF. Otherwise the monitored ramp runs, with optional checkpoint targets.", (
        ("basic_stop", "Basic tests only · STOP at Point 2 without unload", False, 0, 1, 1),
        ("run_unload", "Run unload checkpoint test", True, 0, 1, 1),
        ("down1", "First reduction (A)", 40, 8, 50, 1),
        ("down2", "Second reduction (A)", 25, 7, 45, 1),
        ("down3", "Third reduction (A)", 10, 6, 40, 1),
        ("down4", "Final current (A)", 5, 3, 5, 1),
        ("current_tolerance", "Transition and unload tolerance (± A, capped at 2)", 2, 0.1, 5, 0.1),
        ("down_s", "Timeout per step (s)", 8, 4, 15, 1),
        ("unload_dip_s", "Voltage dip window per step (s)", 1.5, 0, 2, 0.1),
        ("unload_step_a", "Maximum reduction per request (A)", 3, 2, 4, 1),
    )),
    ("8  Voltage + cutoff", "Clear a test to skip it. Skipped tests leave AFT incomplete. "
     "The station voltage trip always applies.", (
        ("run_voltage", "Run voltage limiting test", True, 0, 1, 1),
        ("run_cutoff", "Run voltage cutoff test", True, 0, 1, 1),
        ("zero_a", "Voltage and cutoff zero threshold (A)", 0.05, 0.01, 0.5, 0.01),
        ("max_voltage", "Maximum regulated voltage (V)", 58.6, 58.3, 58.9, 0.1),
        ("cutoff_low", "Minimum cutoff voltage (V)", 58.3, 58.0, 58.8, 0.1),
        ("cutoff_high", "Maximum cutoff voltage (V)", 58.6, 58.3, 58.9, 0.1),
    )),
    ("9  Timeout + STOP", "Restart requires verified timeout and discharge. Load OFF, STOP, local control and output verification always run.", (
        ("run_timeout", "Run CAN timeout test", True, 0, 1, 1),
        ("run_restart", "Test restart after verified timeout", True, 0, 1, 1),
        ("off_wait_s", "Load OFF recovery timeout (s)", 8, 4, 15, 1),
        ("pause_s", "CAN pause (s)", 15, 5, 30, 1),
        ("decay_s", "Extra discharge time (s)", 5, 1, 12, 1),
        ("restart_s", "Restart timeout (s)", 15, 5, 15, 1),
    )),
)
FIELDS = tuple(field for _, _, group in STEPS for field in group)


@dataclass(frozen=True)
class CanRecipe(Recipe):
    scan_mode: str = "shared"
    cv1: float = 52
    cv2: float = 54
    voltage_tolerance: float = 1
    current_tolerance: float = 2
    peak_min: float = 7.999999
    current: float = 10
    current2: float = 0  # Older recipes use one current at both voltages.
    request_v: float = 58.4
    minimum: float = 8
    maximum: float = 12
    trip_v: float = 59
    max_w: int = 710
    soc1: int = 25
    soc2: int = 75
    v1_min: float = 51
    v1_max: float = 53
    a1_min: float = 8
    a1_max: float = 12
    v2_min: float = 53
    v2_max: float = 55
    a2_min: float = 8
    a2_max: float = 12
    clamp_min: float = 53
    clamp_max: float = 55
    identity_s: int = 12
    soc_s: int = 8
    point1_s: int = 120
    point2_s: int = 120
    restart_s: int = 15
    short_s: float = 3
    run_short: bool = True
    run_clamp: bool = True
    run_voltage: bool = True
    run_cutoff: bool = True
    run_soc: bool = True
    run_lcd: bool = True
    run_timeout: bool = True
    run_restart: bool = True
    off_wait_s: int = 8
    unload_step_a: int = 3
    short_can_s: float = 5
    short_zero_a: float = 0.05
    recovery_s: float = 6
    zero_a: float = 0.05
    max_voltage: float = 58.6
    cutoff_low: float = 58.3
    cutoff_high: float = 58.6
    run_unload: bool = True
    basic_stop: bool = False
    down1: int = 40
    down2: int = 25
    down3: int = 10
    down4: int = 5
    down_s: int = 8
    transition_dip_s: float = 1.5
    unload_dip_s: float = 1.5
    pause_s: int = 15
    decay_s: int = 5
    firmware: int = EXPECTED_FIRMWARE
    index: int = 0
    adapter: str = "waveshare"

    @property
    def second_current(self):
        return self.current2 or self.current

    @property
    def setpoints(self):
        return (f"Setpoint 1  {self.cv1:g} V, {self.current:g} A   /   "
                f"Setpoint 2  {self.cv2:g} V, {self.second_current:g} A")

    def bounds(self, n):
        return tuple(getattr(self, f"{unit}{n}_{edge}") for unit in ("v", "a") for edge in ("min", "max"))

    def to_dict(self):
        return {"recipe": "BAXY-CE-4855-R5", "adapter": self.adapter, "scan_mode": self.scan_mode,
                **{k: getattr(self, k) for k, *_ in FIELDS}}

    @classmethod
    def parse(cls, data):
        # Previously saved profiles without an adapter used ZLG and a fixed 3100 W ceiling.
        legacy = data.get("recipe") == "BAXY-CE-4855-R5" and "max_w" not in data
        if legacy:
            if not {"request_v", "current", "minimum", "maximum", "cv1", "cv2"} <= data.keys():
                raise ValueError("Review and save all test limits before using this older recipe.")
            data = dict(data, max_w=3100)
        adapter = data.get("adapter", "zlg" if legacy else "waveshare")
        if adapter not in ("zlg", "waveshare"):
            raise ValueError("Select a supported CAN adapter.")
        # Older recipes had one shutdown threshold for both short and cutoff.
        if "short_zero_a" not in data and "zero_a" in data:
            data = dict(data, short_zero_a=data["zero_a"])
        mode = data.get("scan_mode", "shared")
        if not isinstance(mode, str) or mode not in SCAN_MODES:
            raise ValueError("Choose a serial scan mode.")
        values = {"adapter": adapter, "scan_mode": mode}
        for k, label, default, lo, hi, step in FIELDS:
            x = data.get(k, default)
            if type(default) is bool:
                if type(x) is not bool:
                    raise ValueError(f"Check {label}")
                values[k] = x
                continue
            if type(x) not in (int, float) or not lo <= x <= hi or abs(round(x / step) - x / step) > 1e-6:
                raise ValueError(f"Check {label}")
            values[k] = int(x) if step == 1 else x
        # Migrate old recipes by intersecting their tolerances with station limits.
        for n in (1, 2):
            amps = values["current"] if n == 1 else values["current2"] or values["current"]
            for unit, target, spread, low, high in (
                ("v", values[f"cv{n}"], values["voltage_tolerance"], 45, values["trip_v"]),
                ("a", amps, values["current_tolerance"], values["minimum"], values["maximum"]),
            ):
                for edge, bound in (("min", max(low, target-spread)), ("max", min(high, target+spread))):
                    key = f"{unit}{n}_{edge}"
                    if key not in data:
                        values[key] = round(bound, 6)
        if values["basic_stop"] and any(v for k, v in values.items() if k.startswith("run_")):
            raise ValueError("STOP at Point 2 requires Basic tests only. Clear it to run optional checks.")
        if not values["run_soc"]:
            values["run_lcd"] = False
        if not values["run_timeout"]:
            values["run_restart"] = False
        r = cls(**values, peak_min=values["minimum"] - 0.000001)
        if not 50 <= r.cv1 < r.cv2 < r.request_v < r.trip_v <= 59:
            raise ValueError("Set increasing CV points below START voltage and keep START below the voltage trip.")
        if not max(1, r.minimum) <= r.second_current <= r.current <= r.maximum <= 56:
            raise ValueError("Set the approved minimum and maximum around the requested current.")
        if r.run_unload and not r.down1 > r.down2 > r.down3 > r.down4:
            raise ValueError("Set strictly decreasing unload currents.")
        if r.cv2 > 55.5 and r.second_current > 50:
            raise ValueError("Limit the second setpoint to 50 A above 55.5 V.")
        if max(r.cv1 * r.current, r.cv2 * r.second_current) > r.max_w:
            raise ValueError("The requested load exceeds the DC power limit.")
        for n, cv, amps in ((1, r.cv1, r.current), (2, r.cv2, r.second_current)):
            vl, vh, al, ah = r.bounds(n)
            if not vl <= cv <= vh <= r.trip_v or not r.minimum <= al <= amps <= ah <= r.maximum:
                raise ValueError(f"Point {n} ranges must contain the setpoints and stay within station limits.")
        if r.clamp_min > r.clamp_max:
            raise ValueError("Check current limiting range.")
        if r.cutoff_low > r.cutoff_high:
            raise ValueError("Check the cutoff voltage range.")
        if r.soc1 == r.soc2:
            raise ValueError("Use two different SOC values to check the display.")
        return r


class StationLoad(MaynuoPdiLoad):
    required = (55, 59, 3100)

    def __init__(self, load, *args, short_controller=None, **kwargs):
        super().__init__(load, *args, **kwargs)
        self.short_controller = short_controller

    def _sample(self, reading):
        from dataclasses import replace
        from .short_trace import SHORT_MODE
        sample = super()._sample(reading)
        if (reading.model_code, reading.firmware_code, reading.mode_code) == (140, 42, SHORT_MODE):
            return replace(sample, mode="SHORT")
        return sample

    @classmethod
    def for_port(cls, port, **kw):
        return cls(maynuo.MaynuoLoad(maynuo.SerialSettings(port=port), 59, 56, 3100), **kw)


class CanInspection(PdiService):
    variant = "baxy"
    fields = FIELDS
    qualification_order = ORDER
    operating_preset = dict(cv1=53, current=55, cv2=57, current2=50, minimum=48, maximum=56,
                            request_v=58.4, trip_v=59, max_w=3100, voltage_tolerance=1, current_tolerance=2)
    sections = tuple((title, tuple(f[0] for f in fields)) for title, _, fields in STEPS)
    instructions = tuple(note for _, note, _ in STEPS)
    required_limits = ()
    description = "BAXY 16S   /   Follow the numbered steps. Each test saves its own settings."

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
        return CanRecipe.parse({})

    def validate_run(self):
        row = self.store.db.execute("SELECT value FROM meta WHERE key='baxy'").fetchone()
        if not row:
            raise ValueError("Review and save the BAXY recipe limits before testing.")
        profile = Profile.read()
        if profile.soc_id is None:
            raise ValueError("Install the local 16S profile with SOC support in Recipes.")
        try:
            CanRecipe.parse(json.loads(row["value"]))
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValueError("Check and save the BAXY recipe before testing.") from exc
        verify_station_driver()
        return profile

    def check_instruments(self, load_port, eic_port):
        profile, r = self.validate_run(), self.recipe()
        bus = self.monitor_factory() if self.monitor_factory else MonitorClient(adapter=r.adapter)
        try:
            bus.open(index=r.index, channel=0)
            bus.start(bitrate=profile.rate, listen_only=True)
        finally:
            bus.close()
        check = super().check_instruments(load_port, eic_port)
        check.messages.insert(0, f"CAN adapter OK ({r.adapter}, index {r.index}). Charger checked after START.")
        return check

    def make_cycle(self, oem, load, eic, recipe, **kwargs):
        return StationCycle(load, eic, recipe, profile=self._profile, serial=oem,
                            factory=self.monitor_factory, **kwargs)

    def grade_can(self, recipe, meas, det, outcome, simulation):
        info = det["can"] = getattr(outcome, "station", {})
        det["endpoint"] = "CAN STOP" if info.get("stopped") else "UNVERIFIED"
        det["cutoff_source"] = None
        det["protection"] = info.get("protection", {})
        det["aft_steps"] = info.get("aft_steps", {})
        if det["protection"].get("cutoff", {}).get("cutoff_v") is not None:
            meas["cutoff_v"] = det["protection"]["cutoff"]["cutoff_v"]
            det["cutoff_source"] = "Last stable loaded voltage before verified cutoff"
        meas["max_power_w"] = max((q["power"] for q in outcome.rows if q.get("on") and q.get("power") is not None), default=None)
        det["assumed_pf"] = 1.0
        for n, key in enumerate(("53", "55"), 1):
            point = meas.get("v" + key) or {}
            if point:
                point.update(paired_estimate([q for q in outcome.rows if q.get("stable") and q.get("point") == n]))
            watts, eff = point_estimate(point)
            det["estimated_input_w" + key] = watts
            det["estimated_eff_pct" + key] = eff
        meas["efficiency_pct"] = det["estimated_eff_pct55"]
        meas["efficiency_validated"] = False
        reasons = [outcome.why] if outcome.why else []
        if not (outcome.off and outcome.local and info.get("stopped") and info.get("output_low")):
            reasons.append("Check charger stop, load OFF and local control")
        if not info.get("verified"):
            reasons.append("CAN identity unverified")
        if outcome.status == "complete":
            if recipe.basic_stop and not info.get("point_stop_verified"):
                reasons.append("Point 2 STOP unverified")
            if ((recipe.run_soc and info.get("soc_echoes") != [recipe.soc1, recipe.soc2])
                    or (recipe.run_lcd and not info.get("lcd_confirmed"))):
                reasons.append("Check the SOC echo and LCD")
            if ((recipe.run_timeout and not info.get("timeout_verified"))
                    or (recipe.run_restart and not info.get("restart_verified"))):
                reasons.append("CAN timeout or restart unverified")
            for key in ("soc", "lcd", "timeout", "restart", "unload"):
                if not getattr(recipe, "run_" + key) and det["aft_steps"].get(key, {}).get("state") != "SKIPPED":
                    reasons.append(f"Missing skip record for {key}")
            for point in (1, 2):
                samples = [q for q in outcome.rows if q.get("stable") and q.get("point") == point]
                if len(samples) != 5:
                    reasons.append(f"Point {point} requires five stable DC readings")
        failures = [key for key, entry in det["aft_steps"].items() if entry.get("state") == "FAIL"]
        if failures:
            reasons.extend(f"{key} failed" for key in failures)
            return Verdict("SIMULATION" if simulation else "FAIL", reasons)
        if outcome.status != "complete" or reasons:
            return Verdict("SIMULATION" if simulation else "REVIEW", reasons)
        if outcome.ocv is None or abs(outcome.ocv - recipe.request_v) > recipe.voltage_tolerance:
            reasons.append("Open-circuit voltage outside tolerance")
        for n, k in enumerate(("i53", "i55"), 1):
            vl, vh, al, ah = recipe.bounds(n)
            measured = (meas.get("v" + k[1:]) or {}).get("v")
            if measured is None or not vl <= round(measured, 9) <= vh:
                reasons.append(f"Point {n} voltage outside tolerance")
            if det.get(k) is not None and not al <= round(det[k], 9) <= ah:
                reasons.append(f"Point {n} current outside tolerance")
            if det.get(k) is None or not recipe.minimum <= round(det[k], 9) <= recipe.maximum:
                reasons.append(f"Point {n} outside current limits")
        return Verdict("SIMULATION" if simulation else "FAIL" if reasons else "PASS", reasons)

    def save_recipe(self, values):
        data = self.recipe().to_dict()
        # Old callers update targets without providing bounds. Preserve explicitly saved ranges otherwise.
        for n in (1, 2):
            for unit, keys in (("v", {f"cv{n}"}), ("a", {"current", "current2", "minimum", "maximum"})):
                if keys.intersection(values):
                    for edge in ("min", "max"):
                        data.pop(f"{unit}{n}_{edge}", None)
        recipe = CanRecipe.parse({**data, **values})
        self.store.db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('baxy',?)", (json.dumps(recipe.to_dict()),))
        return recipe

    def _run_locked(self, sess, sc, cb, stop):
        if cb.on_prompt is Callbacks.on_prompt:
            raise ValueError("An operator must confirm the charger and recipe current.")
        self._profile = self.validate_run()
        return super()._run_locked(sess, sc, cb, stop)

    def report_basename(self, session_id):
        return "LW_PDI_BAXY_4855_" + super().report_basename(session_id)

    def export_summary(self, session_id, dest, lead="", **inspection):
        from .baxy_report import workbook
        session, rows, by_id = self._scope_data(session_id)
        batch = exports.latest_per_serial(rows)
        Path(dest).write_bytes(workbook(session, batch, by_id, lead, self.station, **inspection))

    def export_full_csv(self, session_id, dest):
        session, rows, by_id = self._scope_data(session_id)
        header = ["Variant", "Work order number", "Session", "Session date and time", "Final barcode serial number", "Operator", "Attempt", "Retest", "Finished UTC",
                  "Result", "Expected firmware", "Read firmware (hex)", "Charger IDs", "Read serial", "CAN verified",
                  "CAN stopped", "Charger temperature C", "Requested A", "BMS limit V", "Min A", "Max A", "OCV V"]
        for n in (1, 2):
            header.extend(f"Point {n} {field}" for field in ("Target V", "DC V", "DC A", "DC W", "AC V", "AC A", "AC W", "Hz", "PF", "Estimated efficiency % (PF 1)"))
        header.extend(["Adapter", "Voltage trip V", "Power limit W", "Voltage tolerance V", "Current tolerance A",
                       "SOC 1 %", "SOC 2 %", "SOC echoes %", "LCD confirmed", "Pause setting s", "Pause measured s",
                       "Last charger frame s", "Timeout V", "Timeout verified", "Restart V", "Restart verified",
                       "STOP transmissions", "Final V", "Output low"])
        header.extend(["Peak A", "Peak W", "Load off", "Local control", "Reasons", "Warnings", "Attempt ID"])
        header.extend(["Unload targets A", "Verified unload A", "EIC quality notes",
                       "Point 1 analyzer PF", "Point 2 analyzer PF", "Assumed PF",
                       "Point 1 estimated input W", "Point 2 estimated input W"])
        header.extend(["Setpoint 1 A", "Setpoint 2 A", "Peak CAN V", "Peak load V"])
        header.extend(["Point 1 AC min V", "Point 1 AC max V", "Point 2 AC min V", "Point 2 AC max V"])
        extra = [("Point " + str(n) + " " + edge + " " + unit.upper(), f"{unit}{n}_{edge}")
                 for n in (1, 2) for unit in ("v", "a") for edge in ("min", "max")]
        extra.extend((label, k) for k, label, *_ in FIELDS if k in
                     ("identity_s", "soc_s", "point1_s", "point2_s", "restart_s",
                      "short_s", "recovery_s", "zero_a", "clamp_min", "clamp_max", "max_voltage", "cutoff_low", "cutoff_high"))
        header.extend(label for label, _ in extra)
        short_metrics = ("short_s", "zero_delay_s", "minimum_a", "interrupted", "reason")
        header.extend(["Short duration s", "Time to zero s", "Minimum short current A",
                       "Recovery interrupted", "Short review reason"])
        header.extend(COLUMNS)
        header.extend(["Short CAN timeout s", "Short shutdown threshold A", "Short CAN peak A"])
        header.extend(["Point 2 dip window s", "Unload dip window s", "Current reduction voltage dips"])
        header.extend(["Maximum unload step A", "Load OFF wait s", "Skipped checks", "Intermediate unload A",
                       "Work-order serial", "AKASA serial", "CAN serial comparison"])
        report = [header]
        for a in exports.latest_per_serial(rows):
            d, m, r = a["details"] or {}, a["measurements"] or {}, a["recipe"]
            can = d.get("can", {})
            own = by_id.get(a["session_id"]) or session
            row = ["BAXY/CE Gen2 4855 LCD", own.get("work_order"), own["id"], exports.session_start_text(own["created_at"]),
                   a["oem"], (a.get("operator") or own["operator"]).get("name"), a["attempt_no"], a["retest"],
                   a.get("finished_at"), a["result"], firmware_version(r.get("firmware")), firmware_hex(can.get("firmware")), can.get("ids"),
                   can.get("serial"), can.get("verified"), can.get("stopped"), can.get("temperature_c"),
                   r.get("current"), r.get("request_v"), r.get("minimum"), r.get("maximum"), m.get("ocv_v")]
            for n, suffix in enumerate(("53", "55"), 1):
                pt = m.get("v" + suffix) or {}
                dc, ac = d.get("w" + suffix), d.get("ac_w" + suffix)
                row.extend([r.get(f"cv{n}"), pt.get("v"), pt.get("a"), dc, pt.get("ac_v"), pt.get("ac_a"), ac,
                            d.get("hz" + suffix), pt.get("pf"), point_estimate(pt)[1]])
            row.extend([r.get("adapter"), r.get("trip_v"), r.get("max_w"), r.get("voltage_tolerance"),
                        r.get("current_tolerance"), r.get("soc1"), r.get("soc2"),
                        " / ".join(map(str, can.get("soc_echoes", []))), can.get("lcd_confirmed"), r.get("pause_s"),
                        can.get("pause_elapsed_s"), can.get("last_frame_s"), can.get("timeout_v"), can.get("timeout_verified"),
                        can.get("restart_v"), can.get("restart_verified"), can.get("stop_count"),
                        can.get("final_v"), can.get("output_low")])
            short = (d.get("protection") or {}).get("short") or {}
            report.append(row + [m.get("peak_a"), m.get("max_power_w"), d.get("off_verified"), d.get("local_verified"),
                                 " | ".join(a["reasons"] or []), " | ".join(a["warnings"] or []), a["id"],
                                 "" if r.get("basic_stop") else " / ".join(str(r[k]) for k in (("down1","down2","down3","down4")
                                                               if r.get("run_unload", True) else ("down4",))
                                            if k in r and r[k] < (r.get("current2") or r.get("current", 0))),
                                 " / ".join(str(x["measured"]) for x in can.get("unload", [])),
                                 " | ".join(can.get("eic_notes", [])), d.get("analyzer_pf53"), d.get("analyzer_pf55"),
                                 1.0, point_estimate(m.get("v53") or {})[0], point_estimate(m.get("v55") or {})[0],
                                 r.get("current"), r.get("current2") or r.get("current"),
                                 can.get("peak_v"), can.get("load_peak_v"),
                                 *((m.get(k) or {}).get(field) for k in ("v53", "v55")
                                   for field in ("ac_min_v", "ac_max_v"))]
                          + [r.get(k) for _, k in extra] + [short.get(k) for k in short_metrics]
                          + report_values(d.get("protection") or {})
                          + [r.get("short_can_s"), r.get("short_zero_a", r.get("zero_a")), can.get("short_can_peak_a"),
                             r.get("transition_dip_s"), r.get("unload_dip_s"),
                             " | ".join(f"{x['step']} {x['minimum_v']:.3f} V " +
                                        ("verified" if x["recovered"] else "unverified")
                                        for x in can.get("voltage_dips", [])),
                             r.get("unload_step_a"), r.get("off_wait_s"),
                             ", ".join(k for k, v in d.get("aft_steps", {}).items() if v.get("state") == "SKIPPED"),
                             " / ".join(str(x["measured"]) for x in can.get("unload_ramp", [])),
                             a.get("oem"), a.get("serial") or (a.get("oem") if r.get("scan_mode")=="shared" else ""),
                             can.get("serial_check")])
        Path(dest).write_text(exports._csv(report), encoding="utf-8", newline="")
