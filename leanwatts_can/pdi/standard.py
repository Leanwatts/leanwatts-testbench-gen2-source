"""Standard non-CAN ATF. Each named profile has a separate recipe, store and reports."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, asdict
from pathlib import Path

from .. import maynuo
from . import exports
from .cycle import PdiCycle
from .load import MaynuoPdiLoad, LoadError
from .recipe import FIELDS as BASE_FIELDS, Recipe
from .service import PdiService

RUCHIRA = "Ruchira 60-20"
BENCH_W = 1475  # Retain the non-CAN bench power protection, independent of nameplate power.
FIELDS = (
    ("nominal", "Nominal battery voltage (V)", 60, 45, 72, 1),
    ("rated", "Rated output (A)", 20, 1, 21, 0.1),
    *BASE_FIELDS[:9],
    ("peak_min", "Peak current above (A)", 19, 1, 21, 0.1),
    ("low", "Cutoff minimum (V)", 71.3, 50, 72, 0.01),
    ("high", "Cutoff maximum (V)", 71.8, 50, 72, 0.01),
    BASE_FIELDS[-1],
    ("ocv_min", "OCV minimum (V)", 71.3, 50, 72, 0.01),
    ("ocv_max", "OCV maximum (V)", 71.8, 50, 72, 0.01),
    ("cv1", "Point 1 voltage (V)", 63, 50, 72, 0.1),
    ("cv2", "Point 2 voltage (V)", 66, 50, 72, 0.1),
    ("tolerance", "Point tolerance (± V)", 0.5, 0.01, 0.5, 0.01),
    ("max_a", "Maximum CV current (A)", 21, 1, 21, 0.1),
    ("ceiling", "DC voltage ceiling (V)", 72, 50, 72, 0.1),
    ("point_s", "Timeout per point (s)", 120, 10, 240, 1),
    ("point_count", "Stable readings per point", 5, 5, 10, 1),
    ("span", "Minimum stable span (s)", 4, 4, 9, 1),
    ("spread", "Maximum current spread (A)", 0.1, 0.01, 0.1, 0.01),
    ("slope", "Maximum slope (A/s)", 0.01, 0.001, 0.01, 0.001),
    ("decrement", "Taper decrement (A)", 0.1, 0.1, 0.5, 0.1),
    ("max_taper", "Maximum taper current (A)", 1.8, 0.5, 1.8, 0.1),
)
GROUPS = (
    ("Model & limits", ("nominal", "rated", "ceiling", "max_a", "peak_min", "warning")),
    ("Open circuit", ("ocv_min", "ocv_max", "count", "band", "timeout")),
    ("Operating points", ("cv1", "cv2", "tolerance", "point_s", "point_count", "span", "spread", "slope")),
    ("Cutoff", ("low", "high", "start", "decrement", "max_taper", "hold", "limit", "vband", "iband", "zero")),
)


@dataclass(frozen=True)
class StandardRecipe(Recipe):
    model: str = RUCHIRA
    nominal: float = 60
    rated: float = 20
    peak_min: float = 19
    low: float = 71.3
    high: float = 71.8
    ocv_min: float = 71.3
    ocv_max: float = 71.8
    cv1: float = 63
    cv2: float = 66
    tolerance: float = 0.5
    max_a: float = 21
    ceiling: float = 72
    point_s: int = 120
    point_count: int = 5
    span: float = 4
    spread: float = 0.1
    slope: float = 0.01
    decrement: float = 0.1
    max_taper: float = 1.8

    @property
    def point1_s(self):
        return self.point_s

    @property
    def point2_s(self):
        return self.point_s

    def to_dict(self):
        return dict(asdict(self), recipe="Standard ATF 1", scan_mode="work_order")

    def taper_steps(self):
        return [i / 10 for i in range(round(self.start * 10), -1, -round(self.decrement * 10))]

    @classmethod
    def from_dict(cls, data):
        if not isinstance(data, dict) or data.get("recipe") != "Standard ATF 1":
            raise ValueError("Invalid Standard ATF recipe.")
        name = data.get("model")
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 _-]{0,39}", name) or name != name.strip():
            raise ValueError("Enter a model name using letters, digits, spaces, hyphens or underscores.")
        vals = {}
        for key, label, _, lo, hi, step in FIELDS:
            v = data.get(key)
            if (type(v) not in (int, float) or not lo <= v <= hi
                    or abs(v / step - round(v / step)) > 1e-6):
                raise ValueError(f"Check {label} ({lo:g} to {hi:g}).")
            vals[key] = int(v) if step >= 1 else float(v)
        r = cls(model=name, **vals)
        if not (r.cv1 + r.tolerance < r.cv2 - r.tolerance and
                r.cv2 + r.tolerance < min(r.low, r.ocv_min)):
            raise ValueError("Separate the two CV windows and keep both below cutoff and OCV.")
        if not (r.low < r.high <= r.ceiling and r.ocv_min < r.ocv_max <= r.ceiling and r.nominal <= r.ceiling):
            raise ValueError("Check the OCV and cutoff windows against the DC ceiling.")
        if not r.peak_min < r.rated <= r.max_a or (r.cv2 + r.tolerance) * r.max_a > BENCH_W:
            raise ValueError("Check peak < rated ≤ maximum current and the 1475 W bench limit.")
        if r.limit < r.hold + 3 or r.span > r.point_count - 1 or r.point_s <= r.point_count:
            raise ValueError("Check step timeout, stable span and point timeout.")
        if r.start > min(r.max_taper, r.max_a) or r.taper_steps()[-1] != 0 or len(r.taper_steps()) < 3:
            raise ValueError("Taper must start within limits and reach zero in at least two equal steps.")
        if name.casefold() == RUCHIRA.casefold() and (r.nominal, r.rated) != (60, 20):
            raise ValueError("Ruchira 60-20 is rated 60 V / 20 A. Add a new model for another rating.")
        return r


class Profile:
    fields = FIELDS
    groups = GROUPS
    description = "Non-CAN · Maynuo + EIC. Changes apply to future tests only."

    def __init__(self, root, model):
        self.root = Path(root)
        self.model = model
        self.path = self.root / ("model-" + model) / "recipe.json"

    @staticmethod
    def models(root):
        return [RUCHIRA] + sorted(p.parent.name[6:] for p in Path(root).glob("model-*/recipe.json")
                                  if p.parent.name[6:].casefold() != RUCHIRA.casefold())

    def recipe(self):
        if not self.path.exists() and self.model == RUCHIRA:
            return StandardRecipe()
        r = StandardRecipe.from_dict(json.loads(self.path.read_text(encoding="utf-8")))
        if r.model != self.model:
            raise ValueError("Standard ATF model mismatch.")
        return r

    def save_recipe(self, values):
        data = self.recipe().to_dict()
        data.update(values)
        if data.get("model") != self.model:
            raise ValueError("Select a different model on Home.")
        r = StandardRecipe.from_dict(data)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(r.to_dict(), indent=2), encoding="utf-8")
        tmp.replace(self.path)
        return r

    def create(self, name, values):
        data = dict(self.recipe().to_dict(), **values)
        data["model"] = name.strip()
        r = StandardRecipe.from_dict(data)
        if r.model.casefold() in {m.casefold() for m in self.models(self.root)}:
            raise ValueError("Model already exists. Select it on Home.")
        path = Profile(self.root, r.model).path
        path.parent.mkdir(parents=True, exist_ok=False)
        path.write_text(json.dumps(r.to_dict(), indent=2), encoding="utf-8")
        return r


class StandardLoad(MaynuoPdiLoad):
    def __init__(self, port, recipe):
        super().__init__(maynuo.MaynuoLoad(maynuo.SerialSettings(port=port), recipe.ceiling,
                                           recipe.max_a, BENCH_W))
        self.required = (recipe.max_a, recipe.ceiling, BENCH_W)

    def identify(self):
        label = super().identify()
        if not self.limits_ok():
            a, v, w = self.required
            raise LoadError(f"Configured Maynuo limits insufficient for {v:g} V, {a:g} A, {w:g} W.")
        return label


class StandardCycle(PdiCycle):
    def __init__(self, load, eic, recipe, **kwargs):
        super().__init__(load, eic, recipe, **kwargs)
        self.first_v, self.second_v, self.max_a = recipe.cv1, recipe.cv2, recipe.max_a
        self.ceiling, self.max_taper = recipe.ceiling, recipe.max_taper
        self.endpoint_min = recipe.cv2
        self.cc_floor = max(50, recipe.cv1 - 3)
        self.ocv_floor = recipe.ocv_min
        self.cv_floor = max(45, recipe.cv1 - 8)

    def measure(self, step, emit=True):
        row = super().measure(step, emit)
        self.check(0 <= row["v"] <= self.ceiling and -0.05 <= row["i"] <= self.max_a
                   and row["power"] is not None and row["power"] <= BENCH_W,
                   f"{step} outside Standard ATF limits: {row['v']:.3f} V / {row['i']:.3f} A")
        if row["on"] and row["mode"] == "CC":
            self.check(row["i"] <= self.max_taper, "Maximum taper current exceeded")
        if step == "Before ON" and row["mode"] == "CV":
            self.check(self.r.ocv_min <= row["v"] <= self.r.ocv_max, "OCV outside range before input ON")
        return row

    def _ocv_sample(self, w, t):
        mean = super()._ocv_sample(w, t)
        if mean is not None:
            self.check(all(self.r.ocv_min <= q["v"] <= self.r.ocv_max for q in w),
                       f"OCV outside {self.r.ocv_min:g}–{self.r.ocv_max:g} V")
        return mean

    def _transition55(self):
        super()._transition55(voltage_band=self.r.tolerance)

    def cv_window(self, samples, t, v, maximum):
        r = self.r
        return super().cv_window(samples, t, v, maximum, r.tolerance, count=r.point_count,
                                 span_min=r.span, spread_max=r.spread, slope_max=r.slope)


class StandardInspection(PdiService):
    variant = "standard"
    fields, groups, description = FIELDS, GROUPS, Profile.description

    def __init__(self, root, *, model=RUCHIRA, reports_dir=None, load_factory=None, **kwargs):
        self.profile = Profile(root, model)
        self.recipe()  # Fail closed if a saved recipe is damaged or belongs to another model.
        self.backup_variant = "standard:" + model
        super().__init__(self.profile.path.parent, reports_dir=Path(reports_dir) / model if reports_dir else None,
                         load_factory=load_factory or (lambda port: StandardLoad(port, self.recipe())), **kwargs)

    def recipe(self):
        return self.profile.recipe()

    def save_recipe(self, values):
        if self._busy.locked():
            raise ValueError("Wait for the running test to finish.")
        return self.profile.save_recipe(values)

    def make_cycle(self, oem, load, eic, recipe, **kwargs):
        if isinstance(load, StandardLoad) and load.required != (recipe.max_a, recipe.ceiling, BENCH_W):
            raise ValueError("Recipe changed. Check the load again.")
        return StandardCycle(load, eic, recipe, **kwargs)

    def export_summary(self, session_id, dest):
        from .standard_report import workbook
        session, rows, by_id = self._scope_data(session_id)
        Path(dest).write_bytes(workbook(session, rows, by_id, self.profile.model))

    def export_full_csv(self, session_id, dest):
        from .standard_report import records
        session, rows, by_id = self._scope_data(session_id)
        Path(dest).write_text(exports._csv(records(session, rows, by_id, history=True)), encoding="utf-8", newline="")
