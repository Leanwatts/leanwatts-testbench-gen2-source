"""PDI verdicts (handover section 3). Pure functions, no I/O."""
from __future__ import annotations

import math
from dataclasses import dataclass, field

PASS, FAIL, REVIEW, SIMULATION = "PASS", "FAIL", "REVIEW", "SIMULATION"


@dataclass
class Verdict:
    result: str
    reasons: list = field(default_factory=list)
    warnings: list = field(default_factory=list)


def _finite(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def grade(*, recipe, completed: bool, shutdown_verified: bool, local_verified: bool = True,
          ocv_v=None, cutoff_v=None, peak_a=None, last_stable_a=None, endpoint_confirmed: bool = False,
          simulation: bool = False, efficiency_pct=None, pf=None, ac_consistent: bool = True,
          extra_reasons=()) -> Verdict:
    """Return the verdict.

    PASS needs a completed cycle, valid OCV, confirmed endpoint, verified shutdown (and local control),
    peak current strictly above recipe.peak_min and cutoff within [low, high] inclusive (3 decimals).
    Incomplete evidence or unverified shutdown is REVIEW. A simulated run is never PASS.
    Efficiency / PF / AC inconsistency only add warnings.
    """
    reasons = list(extra_reasons)
    warnings = []
    from .recipe import DEFAULTS
    if (recipe.peak_min, recipe.low, recipe.high) != (DEFAULTS.peak_min, DEFAULTS.low, DEFAULTS.high):
        warnings.append(f"Recipe pass limits differ from the AKASA spec (peak above {recipe.peak_min:g} A, "
                        f"cutoff {recipe.low:g} to {recipe.high:g} V)")
    if _finite(efficiency_pct) and efficiency_pct < recipe.warning:
        warnings.append(f"Efficiency {efficiency_pct:.1f}% is below the {recipe.warning:g}% warning level")
    if _finite(pf) and pf < 0:
        warnings.append("Negative power factor (analyzer sign convention unverified)")
    if not ac_consistent:
        warnings.append("AC readings inconsistent; efficiency not validated")
    missing = []
    if not completed:
        missing.append("Cycle did not complete")
    if not _finite(ocv_v):
        missing.append("No valid open-circuit voltage")
    if not (_finite(last_stable_a) and last_stable_a > 0):
        missing.append("No stable loaded taper step")
    if not endpoint_confirmed:
        missing.append("Zero current endpoint not confirmed")
    if not _finite(cutoff_v):
        missing.append("No cutoff voltage")
    if not _finite(peak_a):
        missing.append("No peak current")
    if not shutdown_verified:
        missing.append("Load OFF not verified; check the station")
    if not local_verified:
        missing.append("Local control not verified")
    if missing:
        result = REVIEW
        reasons += missing
    else:
        low_ok = round(cutoff_v, 3) >= round(recipe.low, 3)
        high_ok = round(cutoff_v, 3) <= round(recipe.high, 3)
        peak_ok = round(peak_a, 3) > round(recipe.peak_min, 3)
        if peak_ok and low_ok and high_ok:
            result = PASS
        else:
            result = FAIL
            if not peak_ok:
                reasons.append(f"Peak current {peak_a:.3f} A is not above {recipe.peak_min:g} A")
            if not (low_ok and high_ok):
                reasons.append(f"Cutoff {cutoff_v:.3f} V is outside {recipe.low:g} to {recipe.high:g} V")
    if simulation:
        reasons.append("Simulation run with fake instruments; not a result")
        result = SIMULATION
    return Verdict(result, reasons, warnings)
