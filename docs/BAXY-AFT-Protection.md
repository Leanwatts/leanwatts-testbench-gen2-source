# BAXY 16S AFT protection review

Use **AFT test sequence** in the BAXY recipe to see the order. **Review recorded protection data** evaluates a file separately. Imported observations never satisfy live checks.

## Run order

1. Verify identity and low-current START, OCV, SOC echo and LCD.
2. Setpoint 1 is **53 V, 55 A** (2,915 W). Record rated output and estimated efficiency.
3. Evaluate confirmed short, shutdown and recovery from the same rated operating point. Recovery time runs from confirmed release to the first of five steady rated readings. Require an independently approved maximum duration, recovery limit and zero-current threshold.
4. Evaluate a 60 A request only against independent measured output. The output must stay ON at 53 V and limit to 55 A. An interruption fails even if 55 A subsequently returns. Require five stable readings within 53–55 A and a peak no higher than 55 A. The upper limit is distinct from the 56 A station ceiling.
5. Setpoint 2 is **57 V, 50 A** (2,850 W). Verify current reduction at 53 V before raising CV. Verify controlled unloading after point 2. A failed protection check requires safe termination, not an automatic restart.
6. Group the 60 V response and cutoff observations. They are distinct measurements. A load setpoint above available source voltage can produce zero current without shutdown. The 59 V trip stays active. A zero-current observation requires prior loaded evidence and a stopped status or independently low terminal voltage. Record last loaded voltage, load setting at zero and actual terminal voltage at zero separately. A 0.1 V step brackets the transition, it does not measure an exact threshold.
7. CAN timeout and restart require an independently verified active baseline and safe shutdown. Finish with STOP and independent output verification. Never interpret an earlier protective shutdown as a CAN timeout.

Select the rated preset in **4  Point 1** and save it. Both points have independent minimum and maximum voltage and current settings. Existing recipes inherit their former tolerances bounded by the station limits. Live readings appear after Maynuo validation. Estimates wait for paired EIC data. The five-sample grading window and the electrical limits remain mandatory.

The current bridge limits requests to 58.4 V and 55 A. The standard Maynuo driver has no verified timed short release. Each unsupported checkpoint records BLOCKED. A basic pass with missing protection evidence yields INCOMPLETE in the AFT view and batch report. See the full CSV for basic results. Simulations cannot qualify hardware.

A station driver must establish readiness for each phase, coordinate exclusive stimulus control with the station, provide fresh readbacks, enforce automatic short release independently of the PC, and verify restoration on exit. Unconfirmed restoration or a protection failure stops the run. The [M97 manual](https://www.maynuo.eu/_downloads/b01cd9e5617fbb5e4b7f04e7c2cb6d03#page=43) and [M98 manual](https://www.scribd.com/document/551243143/M9812-Maynuo-Electronic-Load-2012050437183497) document command 26. Neither establishes timed release for the M8437B.

For short testing the PC arms a release timer before the start request and requests release on every exit path. The driver must confirm a separate armed release deadline first. It must accept an idempotent, thread-safe release request even while a read is pending. The [Maynuo M97 communication protocol](https://www.dc-electronic-load.com/maynuo-m97-programmable-electronic-load-communication-protocol/) identifies Short mode as 26 and Input OFF as 43. It does not document a separate Short OFF command or confirm that toggling 26 returns this instrument to loaded CV. The GUI needs readback of the transition and five stable readings under load to verify recovery.

The initial recipe allows 3 seconds for a short and 6 seconds for recovery. The provisional zero threshold is 0.05 A, regulated ceiling 58.6 V, and cutoff interval 58.3–58.6 V. These grading values cannot override the voltage, current or power trips.

## Recorded file format

JSON, UTF-8, maximum 2 MB, one serial. The example below defines the structure only. All fields in an observation are required. Use actual readbacks, SI units and increasing timestamps in seconds. Missing phases remain untested.

```json
{
  "serial": "EXAMPLE",
  "limits": {},
  "short": [],
  "clamp": [
    {"t": 0, "v": 53.0, "a": 54.8, "request_v": 58.4, "request_a": 60, "cv": 53, "short_active": false, "stopped": false, "input_on": true, "valid": true}
  ],
  "voltage": [],
  "sweep": []
}
```

The four phases are ordered records of short and recovery, current limiting, voltage limiting, and the 58.3 V to 60 V CV sweep. Use separate captures for separate units. Each sweep step needs five stable readings spanning at least four seconds. The proposed stability bands are 0.05 V and 0.10 A. An unverified stop, skipped step, stale reading, dropped input or exceeded trip cannot establish cutoff.

Optional limits are zero_a, short_s, recovery_s, max_voltage, and cutoff_band (two numbers in volts). Missing limits leave the affected result ungraded. These values are for offline analysis only. They do not change the recipe or station protections.
