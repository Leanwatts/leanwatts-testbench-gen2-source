"""BAXY end-current test. Only a collapse under positive demand can qualify."""
from time import monotonic

from .cycle import CycleAbort


def _cc_sample(cycle, amps):
    w = cycle.worker
    m = cycle.measure(f"CC {amps:.1f} A", emit=False)
    cycle.check(m["on"] and m["remote"] and m["mode"] == "CC" and abs(m["cc"] - amps) < .005,
                "Taper input, mode or demand changed")
    cycle.check(m["flags"] in (0, 32) and -.03 <= m["i"] <= amps + .15, "Taper fault or excess current")
    low = m["v"] < 1 and abs(m["i"]) <= cycle.r.zero
    if m["v"] < 50 or m["i"] <= cycle.r.zero:
        cycle.check(0 < amps < 1 and cycle.out.last_stable_a is not None, "Premature output loss")
        # Latch before waiting on the analyzer. A prior silence or timeout is not a cutoff.
        with w.tx_lock:
            if not w.cutoff_hold.is_set():
                cycle.check(monotonic() - w.last_tx <= .6 and w.rx.was_running, "Missing START at cutoff")
                w.cutoff_hold.set()
    cycle.pair_eic(m)
    cycle.guard()
    return m, low


def _step(cycle, amps):
    w, o, r = cycle.worker, cycle.out, cycle.r
    start = cycle.clock()
    window = []
    low_count = 0
    loss_at = None
    while True:
        cycle.guard()
        m, low = _cc_sample(cycle, amps)
        elapsed = m["t"] - start
        cycle.check(0 <= elapsed <= r.hold + 4, "Taper measurement timeout")
        if low or w.cutoff_hold.is_set():
            if loss_at is None:
                loss_at = elapsed
            cycle.check(elapsed - loss_at <= 3, "Automatic cutoff did not settle")
            cycle.check(low or not low_count, "Voltage returned during automatic cutoff")
            low_count += int(low)
            if low_count >= 3:
                o.cutoff_set_a, o.zero_v = amps, m["v"]
                w.rx.info["cutoff_delay_s"] = round(loss_at, 3)
                return True
        else:
            if m["flags"] == 0 and abs(m["i"] - amps) <= .05 and m["eff"] is not None:
                window.append(m)
                window = window[-4:]
            else:
                window.clear()
            if elapsed >= r.hold:
                cycle.check(len(window) == 4 and all(0 < b["t"] - a["t"] <= 2.5
                            for a, b in zip(window, window[1:])), "Taper readings or EIC data unstable")
                for key, band in (("i", r.iband), ("v", r.vband)):
                    values = [q[key] for q in window]
                    cycle.check(max(values) - min(values) <= band + 1e-9, "Taper did not stabilize")
                cycle._stable_point(window, amps)
                cycle.check(abs(o.last_v - r.request_v) <= r.voltage_tolerance,
                            "Final loaded voltage outside tolerance")
                o.peak_v = max(o.peak_v or 0, o.last_v)
                return False
        cycle.sleep(.2 if w.cutoff_hold.is_set() else min(.4, max(.05, r.hold - elapsed)))


def run_cutoff(cycle):
    w, o, r = cycle.worker, cycle.out, cycle.r
    info = w.rx.info
    cycle.until = cycle.clock() + 10
    cycle.load.set_input(False)
    while abs(cycle._idle_sample("Before taper", r.cv2) - r.request_v) > r.voltage_tolerance:
        cycle.sleep(.2)
    cycle.guard()
    cycle.load.configure("CC", r.start)
    cycle.guard()
    cycle._enable(False)
    cycle.until = cycle.clock() + len(cycle.taper) * (r.hold + 5)
    for amps in cycle.taper:
        cycle.guard()
        cycle.log(f"Taper CC {amps:.1f} A for {r.hold:g} s")
        if amps != r.start:
            cycle.load.live_cc(amps)
        if amps < 1:
            w.cutoff_armed.set()
        if _step(cycle, amps):
            break
    else:
        raise CycleAbort("No automatic cutoff observed through 0.1 A. Restart inhibited")

    cycle.guard()
    cycle.load.set_input(False)
    cycle.guard()
    cycle.load.configure("CV", r.cv2)
    cycle.until = cycle.clock() + 12
    count = 0
    while count < 5:
        v = cycle._idle_sample("Verify cutoff OFF", r.cv2)
        cycle.check(v < 1, "Output returned after removing load. Restart inhibited")
        count = count + 1 if v <= .1 else 0
        cycle.sleep(.2)
    # Do not restart against a contradictory active status or a conflicting controller.
    while monotonic() - w.last_rx < 1.5 and not w.rx.idle:
        cycle.check(cycle._idle_sample("Cutoff interlock", r.cv2) <= .1, "Cutoff voltage returned")
        cycle.stop.wait(.15)
    cycle.guard()
    info["auto_cutoff"] = True
    o.event = f"Automatic cutoff at {o.cutoff_set_a:.1f} A demand"
    cycle._announce("cutoff", round(o.last_v, 3))
    cycle.log(f"{o.event}. Verify low-current recovery before the CAN timeout check.")
    cycle.until = cycle.clock() + 15
    w.recover.set()
    count = 0
    while count < 5:
        v = cycle._idle_sample("Restart after cutoff", r.cv2)
        count = count + 1 if w.recovered.is_set() and abs(v - r.request_v) <= r.voltage_tolerance else 0
        cycle.stop.wait(.2)
    cycle.guard()
    info["cutoff_restart_verified"] = True
