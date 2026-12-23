# BAXY 16S AFT protection review

In the BAXY recipe dialog, choose **AFT protection sequence (offline)** to see the proposed order or **Review recorded protection data** to read one JSON file. The viewer does not connect to hardware, start tests, edit history, or qualify a unit for release. These controls are local development changes.

## Proposed order

1. Verify identity and low-current START, OCV, SOC echo and LCD.
2. Setpoint 1 is **53 V, 55 A** (2,915 W). Record rated output and estimated efficiency.
3. Evaluate confirmed short, shutdown and recovery from the same rated operating point. Recovery time runs from confirmed release to the first of five steady rated readings. Require an independently approved maximum duration, recovery limit and zero-current threshold.
4. Evaluate a 60 A request only against independent measured output. The output must stay ON at 53 V and limit to 55 A. An interruption fails even if 55 A subsequently returns. Require five stable readings within 53–55 A and a peak no higher than 55 A. The upper limit is distinct from the 56 A station ceiling.
5. Setpoint 2 is **57 V, 50 A** (2,850 W). Verify current reduction at 53 V before raising CV. Verify controlled unloading after point 2. A failed protection check requires safe termination, not an automatic restart.
6. Group the 60 V response and cutoff observations. They are distinct measurements. A load setpoint above available source voltage can produce zero current without shutdown. The 59 V trip stays active. A zero-current observation requires prior loaded evidence and a stopped status or independently low terminal voltage. Record last loaded voltage, load setting at zero and actual terminal voltage at zero separately. A 0.1 V step brackets the transition, it does not measure an exact threshold.
7. CAN timeout and restart require an independently verified active baseline and safe shutdown. Finish with STOP and independent output verification. Never interpret an earlier protective shutdown as a CAN timeout.

The preset in **4  Load + EIC** requires explicit selection and saving. Older saved recipes retain their original settings. The live bridge continues to limit requests to 58.4 V and 55 A. The 60 A, short-circuit and 60 V checks use offline evidence only. A batch result is incomplete when a basic pass has no evidence for the extended checks. Original basic results remain in the full export. Simulation does not create live evidence.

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
