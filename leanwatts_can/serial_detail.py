"""Everything the per-serial detail window shows, as plain data (no Qt, no I/O, no instruments).

`build_serial_detail` turns one session row plus its stored attempts into a dict: header, attempts,
readings (with stage boundaries), key measurements, log events and suggestions for ONE serial.

Suggestions are deterministic and rule based: a table keyed on the reason texts that `pdi/grading.py`,
`pdi/cycle.py`, `pdi/station.py` and `pdi/variant.py` really produce, plus a few data-driven hints. They are
worded as hints ("check", "likely"), never as a diagnosis. No AI, no network.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass

from .pdi import serials as sr

FOOTER = "Suggestions are automatic hints, not a diagnosis."
RESULT_WORDS = {"PASS": "PASSED", "FAIL": "FAILED", "REVIEW": "NEEDS REVIEW", "SIMULATION": "SIMULATION ONLY"}
RESULT_PLAIN = {
    "PASS": "This charger passed the test.",
    "FAIL": "The test ran to the end, but a measured value was outside the limit.",
    "REVIEW": "The test could not prove the result. The charger is neither passed nor failed. Fix the cause and test it again.",
    "SIMULATION": "This run used fake instruments. It is not a result.",
}
FLAG_TEXT = {0: "", 1: "FAULT", 32: "UNREG"}
NO_ATTEMPTS = "No test has been recorded for this serial yet."


# ------------------------------------------------------------------ rule table
@dataclass(frozen=True)
class Rule:
    key: str
    pattern: str
    title: str
    meaning: str
    causes: tuple
    steps: tuple

    def matches(self, text) -> bool:
        return re.search(self.pattern, str(text), re.IGNORECASE) is not None


def _r(key, pattern, title, meaning, causes, steps):
    return Rule(key, pattern, title, meaning, tuple(causes), tuple(steps))


RULES = (
    _r("ocv_none", r"No valid open-circuit voltage",
       "No open-circuit voltage was measured",
       "The test never got a steady no-load voltage from the charger, so it could not continue.",
       ["Charger was not switched on, or switched on late", "Charger output cable or load clamps loose", "Charger not reaching its normal output voltage"],
       ["Check the charger is switched on when asked", "Check the output cable and clamps", "Test again; if it repeats, ask a supervisor"]),
    _r("ocv_unstable", r"OCV did not stabilize",
       "Open-circuit voltage kept moving",
       "The charger voltage with no load did not settle within the startup time.",
       ["Charger output still rising or hunting", "Loose output connection", "Charger input supply unstable"],
       ["Check the output wiring and the mains supply", "Wait a moment and test again", "If it repeats, set the charger aside and ask a supervisor"]),
    _r("ocv_window", r"OCV outside test window|OCV changed before input ON",
       "Open-circuit voltage outside the expected range",
       "The no-load voltage was outside what the test allows, or moved before the load was switched on.",
       ["Charger output voltage wrong or drifting", "Wrong charger model or recipe", "Loose wiring"],
       ["Check the charger model matches the recipe", "Check the wiring", "Test again; ask a supervisor if it repeats"]),
    _r("ocv_setup", r"OCV requires input OFF|OCV mode or setpoint changed",
       "Load was not in the expected state during the open-circuit check",
       "The electronic load was on or changed its settings while the no-load voltage was being measured.",
       ["Load input left on from an earlier test", "Something else changed the load settings"],
       ["Check the load input is off", "Check nobody is using the load front panel", "Test again"]),
    _r("charger_present", r"Charger voltage present before prompt|Keep the charger OFF until the voltage falls",
       "Charger voltage was already present before the test asked for it",
       "The charger (or something on the load) still had voltage before it was time to switch on.",
       ["Charger left switched on from the last test", "Charge left in the output (wait for it to fall)", "Wrong charger connected"],
       ["Switch the charger off and wait until the voltage falls", "Test again"]),
    _r("no_stable_current", r"No stable current at",
       "Current did not settle at the voltage step",
       "At the 53 V or 55 V step the charger current never became steady within the time allowed (the message shows the peak seen).",
       ["Charger not delivering its rated current", "Charger limiting or hunting", "Output cable or clamp resistance", "AC input supply sagging", "Recipe current limits too tight"],
       ["Check the charger AC input and the output cable", "Check the load clamps are tight", "Test again; if the same step fails again ask a supervisor"]),
    _r("cc_window", r"CC outside regulation window|CC mode, input or target changed|CC: protection fault",
       "Load current was outside its regulation window during the final taper",
       "During the constant-current steps at the end of the test the readings left the allowed window.",
       ["Charger output dropping or collapsing early", "Load not holding the set current", "Loose output connection"],
       ["Check the output wiring and the load display", "Test again", "If it repeats, ask a supervisor"]),
    _r("cc_unreg", r"persistent UNREG|UNREG not cleared",
       "The load stayed out of regulation",
       "The load could not hold its set point, so the end of charge could not be confirmed.",
       ["Charger not able to supply the demanded current or voltage", "Wiring resistance", "Load limit reached"],
       ["Check the wiring and the charger output", "Test again; ask a supervisor if it repeats"]),
    _r("protection", r"protection fault|protection or regulation fault",
       "The load reported a protection fault",
       "The electronic load raised a protection flag, so the test was stopped for safety.",
       ["Over-voltage, over-current or over-temperature on the load", "Reversed or shorted connection", "Charger output outside the load limits"],
       ["Check the load display for the fault", "Check the polarity and wiring", "Clear the fault, then test again"]),
    _r("setup_changed", r"setup changed|Setup mismatch|Mode or target changed|Mode, input or setting changed|Check voltage, mode and remote state",
       "The load settings changed during the test",
       "The load's mode, set value or input state did not match what the test sent.",
       ["Someone pressed a button on the load", "Load lost remote control", "Communication glitch with the load"],
       ["Leave the load front panel alone during a test", "Check the load cable", "Test again"]),
    _r("not_on", r"Load did not turn ON|Input ON:",
       "The load did not switch on as commanded",
       "After the test asked the load to switch on, it did not (or reported a fault).",
       ["Load not in remote mode", "Load cable or settings problem", "Charger output not present"],
       ["Check the load is in remote mode and connected", "Test again"]),
    _r("start_window", r"Startup outside test window|Reading outside test window|Low voltage during CV|Transition outside range",
       "A reading went outside the allowed window",
       "The voltage or current left the range the test allows while the load was on.",
       ["Charger output sagging or collapsing", "High resistance in the output cable or clamps", "Wrong charger or recipe"],
       ["Check the output cable and clamps", "Check the AC input supply", "Test again"]),
    _r("transition", r"transition timed out|did not settle",
       "The step change took too long to settle",
       "The charger or load did not settle on the new voltage or current step in time.",
       ["Charger slow to respond or limiting", "Output wiring problem", "Recipe step timeout too short"],
       ["Test again", "If the same step is slow every time, ask a supervisor to look at the recipe and the charger"]),
    _r("taper_invalid", r"Invalid loaded taper window|Missing taper voltage|Transition OFF unverified",
       "The final taper steps could not be read cleanly",
       "The readings needed to confirm the end-of-charge behaviour were missing or unsteady.",
       ["Charger output unsteady near the end of charge", "Loose connection", "Slow or missing instrument readings"],
       ["Check the connections", "Test again"]),
    _r("output_lost", r"Output lost",
       "The charger output dropped away before a steady baseline",
       "The charger output fell to about zero before the test had a valid loaded reading to compare against.",
       ["Charger shut down or tripped", "Output connection came loose", "AC supply interrupted"],
       ["Check the charger is still on and the AC supply is steady", "Check the output connection", "Test again"]),
    _r("zero_endpoint", r"Zero unconfirmed|No independent cutoff observed|Zero current endpoint not confirmed|No cutoff voltage",
       "The end of charge (cutoff) was not confirmed",
       "The test did not see the charger finish charging in a way it can trust, so the cutoff voltage is not proven.",
       ["Charger stops differently from the recipe expects", "Load commanded zero before the charger cut off", "Instrument reading problem"],
       ["Test again", "If it repeats, ask a supervisor to review the recipe and the charger"]),
    _r("no_peak", r"No peak current",
       "No peak current was recorded",
       "No clean loaded reading was found, so the peak current is unknown.",
       ["The charger never delivered current", "Readings were flagged as faults"],
       ["Check the charger and wiring", "Test again"]),
    _r("no_taper", r"No stable loaded taper step",
       "No steady loaded step was found",
       "The test never got a steady reading with the load on during the taper.",
       ["Charger output unsteady", "Load or wiring problem"],
       ["Check the wiring and the charger", "Test again"]),
    _r("shutdown", r"Load OFF not verified|check the station|Check charger stop, load OFF|off_unverified",
       "The load could not be confirmed switched off",
       "After the test the load did not confirm it was off. The unit is held for review as a safety measure.",
       ["Communication lost with the load at the end", "Load stuck on or in a fault"],
       ["Check the load is physically off before touching the charger", "Check the load cable", "Test again once the load is confirmed off"]),
    _r("local", r"Local control not verified",
       "Load control was not handed back",
       "The load did not confirm it returned to local (front panel) control after the test.",
       ["Communication lost at the end of the test", "Load stuck in remote mode"],
       ["Check the load display and cable", "Switch the load off and on if needed, then test again"]),
    _r("load_start", r"Load identity not confirmed|Start with load input OFF|Remote control already active|Insufficient configured load limits|Status: protection fault",
       "The load was not ready at the start",
       "Before starting, the load was not on its expected idle state or did not identify itself correctly.",
       ["Wrong COM port selected", "Load still in remote mode or on", "Load limits set too low"],
       ["Use Check connection on the start screen", "Check the load is off and in local mode", "Check the load limits"]),
    _r("comm_load", r"Load communication",
       "Communication with the load failed",
       "The computer lost contact with the electronic load.",
       ["Loose or wrong USB / serial cable", "Wrong COM port", "Load switched off"],
       ["Check the load cable and COM port", "Use Check connection on the start screen", "Test again"]),
    _r("comm_eic", r"Analyzer communication|AC voltage, frequency or sample timing",
       "The AC analyzer (EIC) gave no usable reading",
       "The AC power analyzer did not respond, or its AC voltage, frequency or timing was outside what the test accepts.",
       ["Analyzer cable or COM port", "Analyzer not measuring the charger's AC input", "Mains supply outside range"],
       ["Check the analyzer cable and COM port", "Check the analyzer is wired to the charger's AC input", "Test again"]),
    _r("comm_generic", r"Instrument communication|Instrument error",
       "An instrument did not respond",
       "The computer could not talk to the load or the AC analyzer.",
       ["Loose cable or wrong COM port", "Instrument switched off", "Another program using the port"],
       ["Check both instrument cables and ports", "Use Check connection on the start screen", "Test again"]),
    _r("stopped", r"Stopped by the operator|Time limit reached|Cancelled",
       "The test was stopped before it finished",
       "The test was stopped by a person, or ran out of time. No verdict can be given from a stopped test.",
       ["Stop pressed", "Charger or load too slow to finish within the time limit"],
       ["Test again from the start", "If it ran out of time more than once, ask a supervisor"]),
    _r("did_not_complete", r"Cycle did not complete",
       "The test cycle did not complete",
       "The test ended early; the reason is listed with it.",
       ["See the other reasons listed for this attempt"],
       ["Read the other reasons, fix them, then test again"]),
    _r("no_commands", r"No load commands were sent",
       "The test stopped before the load was used",
       "A check before the test failed, so the load was never switched on.",
       ["See the other reasons listed for this attempt"],
       ["Read the other reasons, fix them, then test again"]),
    _r("interrupted", r"Interrupted: the application closed",
       "The application closed during this test",
       "The program closed (or the PC restarted) while the test was running. The load was not confirmed off afterwards.",
       ["Power cut or PC restart", "Program closed by accident"],
       ["Check the load is off and the charger is off", "Test again"]),
    _r("peak_low", r"Peak current .* is not above",
       "Peak current was not high enough",
       "The highest steady current the charger delivered was at or below the minimum in the recipe.",
       ["Charger not delivering rated current", "AC input supply low", "High resistance in the output cable or clamps", "Recipe minimum set too high"],
       ["Check the charger AC input and the output cable and clamps", "Test again", "If it repeats, ask a supervisor to check the charger"]),
    _r("cutoff_out", r"Cutoff .* is outside",
       "Cutoff voltage was outside the allowed range",
       "The voltage at which the charger finished charging was above or below the recipe window.",
       ["Charger's final voltage needs adjustment", "Recipe window not right for this charger", "Measurement affected by wiring resistance"],
       ["Test again once", "If it repeats, set the charger aside and ask a supervisor (charger tuning or recipe window)"]),
    _r("point_current", r"Point \d outside current limits",
       "Current at a test point was outside the limits",
       "The charger current at one of the two points was outside the recipe's minimum and maximum.",
       ["Charger not delivering the requested current", "BMS or CAN limit setting"],
       ["Check the charger settings", "Test again; ask a supervisor if it repeats"]),
    _r("can", r"CAN |Firmware mismatch|OEM serial mismatch|Serial blank or invalid|Incomplete serial sequence|Conflicting controller|Station watchdog|Waiting for IDs|Charger did not acknowledge|No active charger status|Load outside station limits|charger outside approved limits",
       "The CAN check of the charger failed",
       "The charger's CAN messages, firmware or serial did not match what was expected.",
       ["CAN cable or adapter problem", "Wrong firmware or serial programmed", "Charger not powered or not responding"],
       ["Check the CAN cable and adapter", "Check the charger serial and firmware", "Test again; ask a supervisor if it repeats"]),
    _r("unexpected", r"Unexpected error",
       "An unexpected program error occurred",
       "The program hit a problem it did not expect. The load was switched off.",
       ["Software problem", "Instrument returned an unusual reply"],
       ["Test again", "If it repeats, use Report a problem so the details reach the software team"]),
)

# Warnings (they never change the verdict)
WARNING_RULES = (
    _r("eff_low", r"Efficiency .* is below",
       "Efficiency is below the warning level",
       "The charger efficiency was lower than the warning level. The result is not changed by this.",
       ["Charger efficiency genuinely low", "AC analyzer reading off", "AC supply quality"],
       ["Check the analyzer wiring", "Compare with another unit"]),
    _r("ac_inconsistent", r"AC readings inconsistent",
       "AC readings looked inconsistent",
       "The AC volts, amps and watts did not agree with each other, so efficiency is not checked.",
       ["Analyzer clamp or voltage leads loose", "Analyzer sampling at a different moment", "Analyzer range"],
       ["Check the analyzer clamp and leads", "Test again"]),
    _r("recipe_differs", r"Recipe pass limits differ",
       "The recipe is not the standard AKASA recipe",
       "The pass limits in the recipe are different from the standard AKASA limits.",
       ["A work-order or station recipe change"],
       ["Check this is the recipe you meant to use"]),
)

# Messages that only describe how the cycle ended; they are not problems.
INFO_PATTERN = re.compile(r"^(Zero with positive demand at|Output collapse confirmed at|Commanded zero)", re.IGNORECASE)
SIMULATION_RULE = _r("simulation", r"Simulation run",
                     "Fake instruments were used",
                     "The run used simulated instruments. It is never a real pass or fail.",
                     ["The station is in simulation or test mode"],
                     ["Run the real test with the real instruments connected"])

GENERIC = {
    "FAIL": _r("generic_fail", "", "Not in the hint list",
               "The test ran to the end and a measured value was outside the limit.",
               ["Charger, wiring, load or the recipe window"],
               ["Read the reason text above", "Test again once; if it repeats, ask a supervisor"]),
    "REVIEW": _r("generic_review", "", "Not in the hint list",
                 "The test could not prove the result, so it is neither a pass nor a fail.",
                 ["Charger, wiring, load, analyzer or settings"],
                 ["Read the reason text above", "Check the connections and test again; ask a supervisor if it repeats"]),
}


def rule_for(text, warning=False):
    """The first rule whose pattern matches this reason (or warning) text, or None."""
    for rule in (WARNING_RULES if warning else RULES):
        if rule.matches(text):
            return rule
    return None


def is_info_reason(text) -> bool:
    return bool(INFO_PATTERN.match(str(text).strip()))


def _norm_reason(text) -> str:
    return re.sub(r"[-+]?\d+(\.\d+)?", "#", str(text)).strip().lower()


def _num(x):
    return float(x) if isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) else None


def _hint(title, meaning, causes, steps, source="data"):
    return {"title": title, "meaning": meaning, "causes": list(causes), "steps": list(steps), "source": source}


def _from_rule(rule, matched, source):
    return {"title": rule.title, "meaning": rule.meaning, "causes": list(rule.causes), "steps": list(rule.steps),
            "source": source, "matched": matched, "rule": rule.key}


def suggestions_for(attempt, previous=()) -> list:
    """Hints for one attempt. `previous` are this serial's earlier attempts (oldest first). A PASS gets none."""
    result = str(attempt.get("result") or "").upper()
    if result == "PASS" or not result:
        return []
    out, used = [], set()
    reasons = [str(r) for r in (attempt.get("reasons") or [])]
    if result == "SIMULATION":
        return [_from_rule(SIMULATION_RULE, "Simulation run", "reason")]
    unknown = []
    for text in reasons:
        if is_info_reason(text):
            continue
        rule = rule_for(text)
        if rule is None:
            unknown.append(text)
        elif rule.key not in used:
            used.add(rule.key)
            out.append(_from_rule(rule, text, "reason"))
    for text in unknown:
        hit = _from_rule(GENERIC.get(result, GENERIC["REVIEW"]), text, "reason")
        out.append(hit)
        break  # one generic entry is enough; the full reason text is shown above
    if not reasons or not [r for r in reasons if not is_info_reason(r)]:
        out.append(_from_rule(GENERIC.get(result, GENERIC["REVIEW"]), "", "reason"))
    for text in attempt.get("warnings") or []:
        rule = rule_for(text, warning=True)
        if rule is not None and rule.key not in used:
            used.add(rule.key)
            out.append(_from_rule(rule, str(text), "warning"))
    out.extend(_data_hints(attempt, list(previous), result))
    return out


def _data_hints(attempt, previous, result):
    hints = []
    m = attempt.get("measurements") or {}
    recipe = attempt.get("recipe") or {}
    low, high, peak_min = _num(recipe.get("low")), _num(recipe.get("high")), _num(recipe.get("peak_min"))
    cutoff, peak = _num(m.get("cutoff_v")), _num(m.get("peak_a"))
    if cutoff is not None and low is not None and high is not None and not (low <= cutoff <= high):
        gap = (low - cutoff) if cutoff < low else (cutoff - high)
        if gap <= 0.1:
            hints.append(_hint("Cutoff is only just outside the window",
                               f"Cutoff {cutoff:.3f} V is {gap:.3f} V outside {low:g} to {high:g} V, a small miss.",
                               ["Normal spread between tests", "Charger final voltage near the edge of its tolerance"],
                               ["Test it once more; a second miss in the same direction points at the charger setting"]))
    if peak is not None and peak_min is not None and peak <= peak_min:
        if peak < 0.5 * peak_min:
            hints.append(_hint("Peak current is very low",
                               f"Peak current {peak:.2f} A is under half of the {peak_min:g} A minimum.",
                               ["Charger barely delivering current", "Output wiring open or very high resistance", "AC input missing or low"],
                               ["Check the charger AC input and the output cable first", "Do not keep retesting without a change"]))
        elif peak_min - peak <= 0.5:
            hints.append(_hint("Peak current is just under the minimum",
                               f"Peak current {peak:.2f} A is close to the {peak_min:g} A minimum.",
                               ["Cable or clamp resistance", "AC input slightly low", "Charger at the low end of tolerance"],
                               ["Check clamps and cable, then test once more"]))
    own = [_norm_reason(r) for r in (attempt.get("reasons") or []) if not is_info_reason(r)]
    streak = 1
    for earlier in reversed(previous):
        if str(earlier.get("result") or "").upper() == "PASS":
            break
        theirs = {_norm_reason(r) for r in (earlier.get("reasons") or []) if not is_info_reason(r)}
        if own and theirs and set(own) & theirs:
            streak += 1
        else:
            break
    if streak >= 2:
        hints.append(_hint(f"The same problem happened {streak} attempts in a row",
                           "Repeating the same reason usually means something fixed (charger, cable, load or settings), not a one-off.",
                           ["The charger itself", "A loose or worn cable or clamp", "Load or analyzer setup", "The recipe window"],
                           ["Change something before the next test: check the wiring, or swap the cable", "Ask a supervisor before retesting again"]))
    elif len(previous) + 1 >= 3 and result != "PASS":
        hints.append(_hint(f"{len(previous) + 1} attempts without a pass",
                           "Several tests of this serial have not passed.",
                           ["The charger itself", "A repeated setup problem"],
                           ["Ask a supervisor whether to set this charger aside"]))
    return hints


# ------------------------------------------------------------------ readings
def stage_of(step):
    """Stage title for a reading's step name; None means "same stage as the row before" (setup checks)."""
    low = str(step or "").lower().strip()
    if low.startswith("ocv"):
        return "Open-circuit voltage"
    if low == "initial":
        return "Setup"
    if low.startswith("transition off") or low.startswith("cc") or low.endswith(" a start"):
        return "Cutoff (current taper)"
    if "transition" in low:
        return "55 V point"
    if "53" in low and "cc" not in low:
        return "53 V point"
    if "55" in low:
        return "55 V point"
    if low in ("before on",) or low.endswith("setup"):
        return None
    return "Other"


def _fnum(value, places):
    v = _num(value)
    return "" if v is None else f"{v:.{places}f}"


def _clock(stamp) -> str:
    text = str(stamp or "")
    m = re.search(r"T(\d\d:\d\d:\d\d)", text)
    return m.group(1) if m else text


def reading_table(readings) -> list:
    """Display items in order: {"kind": "stage", "title"} separators and {"kind": "row", "cells": [...]}."""
    items, current = [], None
    for index, r in enumerate(readings or []):
        stage = r.get("atf_stage") or stage_of(r.get("step")) or current or "Setup"
        if stage != current:
            current = stage
            items.append({"kind": "stage", "title": stage})
        flags = r.get("flags")
        flag = FLAG_TEXT.get(flags, f"flag {flags}") if flags is not None else ""
        marks = []
        if r.get("ocv_accepted"):
            marks.append("accepted OCV")
        if r.get("stable"):
            marks.append("stable")
        if r.get("taper_accepted"):
            marks.append("taper ok")
        if r.get("note"):
            marks.append(str(r["note"]))
        cells = [_clock(r.get("at")), str(r.get("step") or ""), _fnum(r.get("v"), 3), _fnum(r.get("i"), 3),
                 str(r.get("mode") or ""), flag, _fnum(r.get("ac"), 1), _fnum(r.get("amps"), 2),
                 _fnum(r.get("input"), 1), _fnum(r.get("pf"), 3), ", ".join(marks)]
        items.append({"kind": "row", "index": index, "cells": cells, "flag": flag})
    return items


READING_HEADERS = ("Time", "Step", "Volts", "Amps", "Mode", "Flags", "AC V", "AC A", "AC W", "PF", "Notes")


def key_values(attempt) -> list:
    """(label, text) for the main measurements of one attempt."""
    m = attempt.get("measurements") or {}
    d = attempt.get("details") or {}
    out = []

    def add(label, value, places=3, unit=""):
        v = _num(value)
        out.append((label, "not measured" if v is None else f"{v:.{places}f}{(' ' + unit) if unit else ''}"))

    add("Open-circuit voltage", m.get("ocv_v"), 3, "V")
    for name, key in (("53 V point", "v53"), ("55 V point", "v55")):
        recipe = attempt.get("recipe") or {}
        if recipe.get("recipe") == "Standard ATF 1":
            name = str(recipe.get("cv1" if key == "v53" else "cv2", "")) + " V point"
        p = m.get(key) or {}
        if _num(p.get("v")) is None:
            out.append((name, "not measured"))
        else:
            text = f"{p['v']:.2f} V"
            if _num(p.get("a")) is not None:
                text += f" · {p['a']:.2f} A"
            if _num(p.get("pf")) is not None:
                text += f" · PF {p['pf']:.3f}"
            out.append((name, text))
    add("Cutoff voltage", m.get("cutoff_v"), 3, "V")
    add("Peak current", m.get("peak_a"), 3, "A")
    add("Efficiency", m.get("efficiency_pct"), 1, "%")
    if d.get("event"):
        out.append(("Endpoint", str(d["event"])))
    return out


def log_events(attempt) -> list:
    """What the store has for the attempt (the live on-screen log lines are not stored per attempt)."""
    d = attempt.get("details") or {}
    lines = []
    when = attempt.get("started_at")
    if when:
        lines.append(f"{_clock(when)}  Test started (attempt {attempt.get('attempt_no') or attempt.get('no')})"
                     + (" · retest" if attempt.get("retest") else ""))
    if attempt.get("previous_result"):
        lines.append(f"Earlier result for this unit: {attempt['previous_result']}")
    if attempt.get("status") and attempt.get("status") != "done":
        lines.append(f"Status: {attempt['status']}")
    for r in attempt.get("reasons") or []:
        lines.append(("Info: " if is_info_reason(r) else "Reason: ") + str(r))
    for w in attempt.get("warnings") or []:
        lines.append(f"Warning: {w}")
    if d.get("event") and d["event"] not in (attempt.get("reasons") or []):
        lines.append(f"Endpoint: {d['event']}")
    if d.get("endpoint"):
        lines.append(f"Endpoint check: {d['endpoint']}")
    if "off_verified" in d:
        lines.append("Load switched off: " + ("confirmed" if d["off_verified"] else "NOT confirmed"))
    if "local_verified" in d:
        lines.append("Local control: " + ("confirmed" if d["local_verified"] else "NOT confirmed"))
    if attempt.get("interrupted"):
        lines.append("The application closed during this attempt.")
    if attempt.get("simulation"):
        lines.append("Simulation: fake instruments were used.")
    if attempt.get("finished_at"):
        lines.append(f"{_clock(attempt['finished_at'])}  Test finished: {attempt.get('result') or 'no result'}")
    return lines


# ------------------------------------------------------------------ builders
def operator_label(op) -> str:
    if isinstance(op, dict):
        name = op.get("name") or ""
        emp = op.get("employee_id")
        return f"{name} ({emp})" if name and emp else name or (emp or "")
    return str(op or "")


def matches_serial(attempt, serial) -> bool:
    key = sr.normalise(serial)
    return bool(key) and key in (sr.normalise(attempt.get("oem")), sr.normalise(attempt.get("serial")))


def build_attempt(attempt, previous, readings) -> dict:
    details = attempt.get("details") or {}
    recipe = attempt.get("recipe") or {}
    result = str(attempt.get("result") or "").upper() or ("OPEN" if attempt.get("status") == "open" else "REVIEW")
    item = {
        "id": attempt.get("id"), "no": attempt.get("attempt_no"), "seq": attempt.get("seq"),
        "started_at": attempt.get("started_at"), "finished_at": attempt.get("finished_at"),
        "status": attempt.get("status"), "result": result, "retest": bool(attempt.get("retest")),
        "previous_result": attempt.get("previous_result"), "reasons": [str(r) for r in attempt.get("reasons") or []],
        "warnings": [str(w) for w in attempt.get("warnings") or []], "measurements": attempt.get("measurements") or {},
        "details": details, "recipe": recipe, "operator": operator_label(attempt.get("operator")),
        "simulation": bool(attempt.get("simulation")), "interrupted": bool(attempt.get("interrupted")),
        "recipe_source": details.get("recipe_source") or recipe.get("recipe_source"),
        "recipe_version": details.get("recipe_version") or recipe.get("recipe_version"),
        "limits": {k: recipe.get(k) for k in ("peak_min", "low", "high") if recipe.get(k) is not None},
        "readings": list(readings or []),
    }
    if recipe.get("recipe") == "Standard ATF 1":
        item["readings"] = [dict(row) for row in item["readings"]]
        for row in item["readings"]:
            if row.get("mode") == "CV" and row.get("on"):
                row_stage = "Point 1" if row.get("cv") == recipe.get("cv1") else "Point 2"
                row["atf_stage"] = row_stage
    item["reading_items"] = reading_table(item["readings"])
    item["key_values"] = key_values(item)
    item["events"] = log_events(item)
    item["suggestions"] = suggestions_for(item, previous)
    return item


def build_serial_detail(session, attempts, readings_for, serial) -> dict:
    """The whole window's data. `session` is the stored session row (or None), `attempts` its attempts in order,
    `readings_for(attempt_id)` returns the stored readings of an attempt, `serial` an AKASA or OEM serial."""
    mine = [a for a in (attempts or []) if matches_serial(a, serial)]
    built, earlier = [], []
    for a in mine:
        built.append(build_attempt(a, list(earlier), readings_for(a["id"]) if readings_for and a.get("id") else []))
        earlier.append(built[-1])
    session = session or {}
    first = mine[-1] if mine else {}
    latest = built[-1] if built else None
    return {
        "atf_model": (first.get("recipe") or {}).get("model"),
        "serial": (first.get("serial") or serial or ""), "oem": first.get("oem") or "",
        "work_order": session.get("work_order") or "", "mode": session.get("mode") or "",
        "session_id": session.get("id") or "", "session_created": session.get("created_at") or "",
        "operator": operator_label(session.get("operator")) or (latest or {}).get("operator", ""),
        "attempt_count": len(built), "attempts": built,
        "result": latest["result"] if latest else "",
        "banner": banner_text(latest["result"]) if latest else "NO TEST YET",
        "plain": RESULT_PLAIN.get(latest["result"], "") if latest else NO_ATTEMPTS,
        "empty_note": NO_ATTEMPTS, "footer": FOOTER,
    }


def banner_text(result) -> str:
    return RESULT_WORDS.get(str(result).upper(), str(result or "").upper())


def report_context(detail, attempt=None) -> dict:
    """What the Report a problem button carries."""
    return {"work_order": detail.get("work_order", ""), "serial": detail.get("oem") or detail.get("serial", ""),
            "session_id": detail.get("session_id", ""), "attempt_id": (attempt or {}).get("id", "")}


def copy_text(detail, attempt=None) -> str:
    """Plain text summary for pasting into a message."""
    lines = [f"Serial {detail['oem'] or detail['serial']}"
             + (f" (AKASA {detail['serial']})" if detail["oem"] and detail["serial"] and detail["serial"] != detail["oem"] else ""),
             f"Work order: {detail['work_order'] or 'individual test'}",
             f"Session: {detail['session_id']}   Operator: {detail['operator'] or '-'}",
             f"Latest result: {detail['banner']}   Attempts: {detail['attempt_count']}"]
    if not detail["attempts"]:
        lines.append(detail["empty_note"])
        return "\n".join(lines)
    lines.append("")
    lines.append("Attempts:")
    for a in detail["attempts"]:
        lines.append(f"  #{a['no']} {a['started_at'] or ''} {a['result']}"
                     + (f" · recipe {a['recipe_source']} v{a['recipe_version']}" if a.get("recipe_version") else ""))
        for r in a["reasons"]:
            lines.append(f"      - {r}")
    a = attempt or detail["attempts"][-1]
    lines += ["", f"Selected attempt #{a['no']} ({a['result']})", "Measurements:"]
    lines += [f"  {k}: {v}" for k, v in a["key_values"]]
    if a["limits"]:
        lines.append("  Recipe limits: " + ", ".join(f"{k} {v:g}" for k, v in a["limits"].items() if _num(v) is not None))
    lines += ["", "Log:"] + [f"  {e}" for e in a["events"]]
    lines += ["", f"Readings stored: {len(a['readings'])}", "", "Suggestions:"]
    if a["suggestions"]:
        for s in a["suggestions"]:
            lines.append(f"  * {s['title']}: {s['meaning']}")
            lines += [f"      check: {c}" for c in s["causes"]]
            lines += [f"      next: {n}" for n in s["steps"]]
    else:
        lines.append("  none")
    lines += ["", FOOTER]
    return "\n".join(lines)


def detail_from_rows(session, rows, serial) -> dict:
    """Fallback when the service cannot list attempts: the latest attempt as `Session.rows()` shows it."""
    attempts = []
    for row in rows or []:
        if matches_serial(row, serial):
            attempts.append({"id": row.get("id"), "seq": row.get("number"), "serial": row.get("serial"), "oem": row.get("oem"),
                             "attempt_no": row.get("attempt_no") or row.get("attempts") or 1, "result": row.get("result"),
                             "reasons": row.get("reasons") or [], "warnings": row.get("warnings") or [],
                             "measurements": {k: row.get(k) for k in ("ocv_v", "v53", "v55", "cutoff_v", "peak_a", "efficiency_pct")},
                             "details": row.get("details") or {}, "recipe": {}, "status": "done", "retest": row.get("retest"),
                             "previous_result": row.get("previous_result"), "finished_at": row.get("finished_at"),
                             "interrupted": row.get("interrupted"), "simulation": row.get("simulation")})
    row = {"id": getattr(session, "id", ""), "work_order": getattr(session, "work_order", ""), "mode": getattr(session, "mode", ""),
           "operator": getattr(getattr(session, "operator", None), "to_dict", lambda: None)()}
    return build_serial_detail(row, attempts, None, serial)
