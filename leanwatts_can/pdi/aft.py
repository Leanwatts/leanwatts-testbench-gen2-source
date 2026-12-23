"""Per-attempt AFT results. Station observations and imported captures are kept separate."""
from .cycle import CycleAbort
from .protection import Limits, short_recovery, current_limit, voltage_limit, cutoff, _checked
from .summary import paired_estimate, point_estimate

PROTECTIONS = ("short", "clamp", "voltage", "cutoff")
BLOCKED = {"short": "Timed short unavailable", "clamp": "Bridge limit 55 A",
           "voltage": "Bridge limit 58.4 V", "cutoff": "60 V request unavailable"}


def plan(r):
    downs = " → ".join(f"{x:g}" for x in (r.down1, r.down2, r.down3, r.down4) if x < r.second_current)
    return [
        ("can", "CAN start & identity", "3 IDs + barcode"),
        ("fw", "Firmware", "6.6" if r.firmware == 66 else f"0x{r.firmware:02X}"),
        ("ocv", "Open circuit", f"{r.request_v:g} ± {r.voltage_tolerance:g} V"),
        ("soc", "SOC echo", f"{r.soc1}% → {r.soc2}%"),
        ("point1", "Operating point 1", f"{r.cv1:g} V, {r.current:g} A"),
        ("short", "Short & recovery", f"≤ {r.short_s:g} s / ≤ {r.recovery_s:g} s"),
        ("clamp", "Current limit", "60 A → 55 A, ON"),
        ("point2", "Operating point 2", f"{r.cv2:g} V, {r.second_current:g} A"),
        ("unload", "Unload", downs + " A" if downs else "No reduction"),
        ("voltage", "Voltage limit", f"60 V → OFF, ≤ {r.max_voltage:g} V"),
        ("cutoff", "Voltage cutoff", f"{r.cutoff_low:g}–{r.cutoff_high:g} V"),
        ("off", "Load OFF", "Input OFF"),
        ("timeout", "CAN timeout", f"{r.pause_s:g} s pause"),
        ("restart", "CAN restart", f"{r.request_v:g} V, ≤ 5 A"),
        ("stop", "Final STOP", "≤ 0.10 V × 5"),
        ("local", "Maynuo control", "Local"),
        ("lcd", "LCD confirmation", f"{r.soc1}% → {r.soc2}%"),
    ]


def point_result(r, number, samples):
    vl, vh, al, ah = r.bounds(number)
    v = sum(q["v"] for q in samples) / len(samples)
    a = sum(q["i"] for q in samples) / len(samples)
    ok = len(samples) == 5 and vl <= round(v, 9) <= vh and al <= round(a, 9) <= ah
    eff = point_estimate(paired_estimate(samples))[1]
    text = f"{v:.3f} V / {a:.3f} A"
    if eff is not None:
        text += f" / {eff:.2f}%"
    return "PASS" if ok else "FAIL", text


def protection_step(cycle, key):
    """Run only with an interlocked station driver. Never accept an imported capture as a live result."""
    r = cycle.r
    evidence = cycle.out.station.setdefault("protection", {})
    driver = getattr(cycle.load, "aft_driver", None)
    blocked = BLOCKED[key]
    if (r.cv1, r.current, r.cv2, r.second_current, r.request_v) != (53, 55, 57, 50, 58.4):
        blocked = "Requires rated preset"
    elif r.max_voltage >= r.trip_v or r.cutoff_high >= r.trip_v:
        blocked = "Check voltage limits"
    elif key == "short" and driver is not None and getattr(driver, "independent_release", False) is not True:
        blocked = "Independent release unavailable"
    elif driver is not None and driver.ready(key, r) is True:
        blocked = ""
    if blocked:
        evidence[key] = {"status": "BLOCKED", "reason": blocked}
        cycle.aft(key, "BLOCKED", blocked)
        return

    limits = Limits.from_recipe(r)
    cycle.guard()
    cycle.aft(key, "RUNNING", "Collecting readings")
    evidence[key] = {"status": "REVIEW"}
    rows = []
    try:
        # The controller owns stimulus, independent release, and return to the original operating state.
        # All samples must be fresh instrument readbacks from this active step.
        with driver.phase(key, r, cycle.stop) as phase:
            for sample in phase:
                cycle.guard()
                _checked([*rows[-1:], sample])
                if sample.v >= r.trip_v or sample.a > r.maximum or sample.v * sample.a > r.max_w:
                    raise CycleAbort("Station trip during " + key)
                if sample.short_active and key != "short":
                    raise CycleAbort("Unexpected short readback")
                if len(rows) >= 4096:
                    raise CycleAbort("Observation limit reached")
                rows.append(sample)
                cycle.aft(key, "RUNNING", f"{sample.v:.3f} V / {sample.a:.3f} A")
        if phase.restored is not True:
            raise CycleAbort(f"{key}: station recovery unverified")
        cycle.guard()
        evaluate = {"short": short_recovery, "clamp": current_limit, "voltage": voltage_limit, "cutoff": cutoff}[key]
        result = evaluate(rows, limits, require_shutdown=True) if key == "voltage" else evaluate(rows, limits)
    except Exception as exc:
        evidence[key]["reason"] = str(exc)
        cycle.aft(key, "REVIEW", str(exc))
        raise CycleAbort(f"{key}: {exc}") from exc
    finally:
        evidence[key]["samples"] = [vars(s) for s in rows]
    evidence[key].update(result)
    field, unit = {"short": ("recovery_s", "s"), "clamp": ("limit_a", "A"),
                   "voltage": ("peak_v", "V"), "cutoff": ("cutoff_v", "V")}[key]
    value = result.get(field)
    label = f"{value:.3f} {unit}" if value is not None else result.get("reason", "Unverified")
    if key == "short" and value is not None:
        label = f"{result['short_s']:.2f} s / {value:.2f} s"
    state = result["status"]
    if key == "voltage" and state == "PASS":
        label += " peak / OFF"
    cycle.aft(key, state, label)
    if state != "PASS":
        raise CycleAbort(f"{key} protection {state}: {label}")
