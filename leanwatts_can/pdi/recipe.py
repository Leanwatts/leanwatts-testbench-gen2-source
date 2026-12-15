"""PDI test recipe: defaults, editable ranges and validation (handover section 3)."""
from __future__ import annotations

import math
from dataclasses import dataclass, asdict, fields

RECIPE_VERSION = "1.2.8"

# key, label, default, low, high, step
FIELDS = (
    ("count", "Stable readings", 5, 3, 10, 1),
    ("band", "Maximum spread (V)", 0.05, 0.01, 0.20, 0.01),
    ("timeout", "Startup timeout (s)", 120, 30, 240, 5),
    ("start", "Starting current (A)", 1.5, 0.5, 1.5, 0.1),
    ("hold", "Minimum hold (s)", 5, 4, 15, 1),
    ("limit", "Step timeout (s)", 20, 10, 45, 1),
    ("vband", "Voltage spread (V)", 0.15, 0.02, 0.20, 0.01),
    ("iband", "Current spread (A)", 0.04, 0.01, 0.05, 0.01),
    ("zero", "Zero threshold (A)", 0.03, 0.01, 0.04, 0.005),
    ("peak_min", "Peak current above (A)", 24.0, 1, 25.4, 0.1),
    ("low", "Cutoff minimum (V)", 56.8, 55, 59, 0.01),
    ("high", "Cutoff maximum (V)", 57.2, 55, 59, 0.01),
    ("warning", "Efficiency warning below (%)", 90, 1, 100, 1),
)
_BY_KEY = {f[0]: f for f in FIELDS}
_INT_KEYS = ("count",)


@dataclass(frozen=True)
class Recipe:
    count: int = 5
    band: float = 0.05
    timeout: float = 120
    start: float = 1.5
    hold: float = 5
    limit: float = 20
    vband: float = 0.15
    iband: float = 0.04
    zero: float = 0.03
    peak_min: float = 24.0
    low: float = 56.8
    high: float = 57.2
    warning: float = 90

    def to_dict(self) -> dict:
        d = asdict(self)
        d["recipe"] = RECIPE_VERSION
        return d

    @classmethod
    def from_dict(cls, data: dict) -> "Recipe":
        """Validate and build; unknown keys are ignored, missing keys take defaults."""
        values = {}
        for key, *_ in FIELDS:
            if key in data:
                values[key] = data[key]
        return validate(values)

    def snapshot(self) -> dict:
        """Per-attempt snapshot (a plain dict copy; later recipe edits never change it)."""
        return dict(self.to_dict())

    def taper_steps(self) -> list:
        n = int(round(self.start * 10))
        return [round((n - j) / 10, 1) for j in range(n + 1)]


DEFAULTS = Recipe()


def validate(values: dict) -> Recipe:
    merged = {key: default for key, _l, default, *_ in FIELDS}
    merged.update(values)
    out = {}
    for key, label, _d, lo, hi, step in FIELDS:
        v = merged[key]
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
            raise ValueError(f"Check {label} ({lo} to {hi})")
        if v < lo - 1e-9 or v > hi + 1e-9 or abs(v / step - round(v / step)) > 1e-6:
            raise ValueError(f"Check {label} ({lo} to {hi})")
        out[key] = int(round(v)) if key in _INT_KEYS else float(v)
    if not out["low"] < out["high"]:
        raise ValueError("Minimum cutoff must be below maximum cutoff.")
    if out["limit"] < out["hold"] + 3 - 1e-9:
        raise ValueError("Step timeout must exceed hold by at least 3 s.")
    return Recipe(**out)
