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

The current bridge limits requests to 58.4 V and 55 A. Each unsupported checkpoint records BLOCKED. A basic pass with missing protection evidence yields INCOMPLETE in the AFT view and batch report. See the full CSV for basic results. Simulations cannot qualify hardware.

In 1.2.20 the commissioned BAXY 16S station (Maynuo model 140, firmware 42) automatically requests Short after point 1 passes and five fresh readings confirm rated load. The PC requests CV at the recipe deadline and on early exit. There is no additional controller requirement. An explicitly supplied external controller must still pass its own checks. The bridge demand remains unchanged and the load input must stay on throughout recovery.

**Keep the independent stop available.** A PC or serial failure can prevent CV release. The [Maynuo command table](https://combinedtestsolutions.co.uk/wp-content/uploads/MAYNUO-MN-M9812-M.pdf#page=42) lists Short 26 and CV 2. The M8437B transition under load is pending supervised verification. The station requires actual Short and CV readbacks, shutdown current and five stable rated recovery readings. Failed or unverified recovery stops the run without restarting the load.

The initial recipe allows 3 seconds for a short and 6 seconds for recovery. The provisional zero threshold is 0.05 A, regulated ceiling 58.6 V, and cutoff interval 58.3–58.6 V. These grading values cannot override the voltage, current or power trips.

## Version 1.2.25 local candidate

In Recipes → Edit recipe → 1 CAN + EIC → Serial scans, select the labels to scan and save. The default shared barcode retains the previous one-label comparison. Select Work-order + AKASA serials for two separate labels. Enter advances to the next required scan. A change in mode clears both fields.

The work-order scan is checked against the order list and range. The AKASA label must match the CAN identity. Work-order only skips the AKASA comparison and records it as skipped. CAN ID, firmware, consistent device serial, electrical limits and shutdown verification remain active. AKASA-only runs do not count against work-order positions.

Excel includes both scanned labels, the observed CAN serial and the comparison outcome. Unused positions within the selected range are blank. Saved failures are retained. An AKASA-only result has no work-order position and appears after the range.

## Version 1.2.27

For BAXY 16S, choose **Recipes → Edit recipe → Basic tests only → Save**. Review the Point 2 current and confirm the independent stop is available. Prior recipes retain their shutdown sequence until edited. Clear **Basic tests only · STOP at Point 2 without unload** in section 7 to restore the monitored ramp and choose optional checks individually.

Basic keeps identity, firmware, OCV and both operating points. At Point 2 the station repeatedly sends CAN STOP with the last current field unchanged and the CV load still connected. It requires at least four STOP transmissions and five consecutive readings of ≤ 0.10 V and < 0.05 A in magnitude within 12 seconds. It then disables the load input, checks for voltage returning and verifies final shutdown and local control. There is no unload ramp, CAN pause or restart. Failed or unverified shutdown requires investigation. Skipped tests leave AFT incomplete.

Verify STOP behavior and output transients on a supervised unit before batch use. The software checks sampled readings and cannot exclude short transients between them.

## Version 1.2.26

In **Recipes → Edit recipe → 7 Unload**, clear **Run unload checkpoint test** and save to skip the three intermediate recipe targets. **Basic tests only** now clears this switch too. Existing recipes retain their checkpoints until changed. Resetting section 7 restores them.

The station still reduces the CAN current request in bounded steps, with two regulated load measurements and fresh CAN feedback before advancing. At 50 A with a 3 A limit and a 5 A final target, this takes 15 reductions. The Excel remarks show the measured ramp duration and skipped checkpoints. A skipped test leaves AFT incomplete.

The voltage and cutoff tests still need an active baseline and a compatible driver. CAN timeout and restart require verified load OFF and an active charger before the pause. Final STOP, terminal voltage and local control checks remain mandatory. Verify voltage and current during a supervised run before batch use.

## Version 1.2.24

The voltage ramp into Point 2 uses the saved **OCV and transition tolerance** in step 2. For 53 V to 57 V with ±1 V, transient readings must stay within 52–58 V and the regulated reading must be within 56–58 V. The five fresh Point 2 measurements still use their own grading limits in step 6. Station trips and shutdown checks remain active. The AKASA transition keeps its ±0.5 V band.

## Version 1.2.23

**Reset this section** restores the selected tab only, including its optional tests. **Restore Defaults** resets all sections. Both restore factory values, so review limits and enabled tests before saving. Use the rated preset in step 4 to restore the paired 53 V / 55 A and 57 V / 50 A operating points.

In Recipes → Edit recipe, choose **Basic tests only** and Save to clear the eight optional checks without changing the operating points. Step 3 controls SOC echo and LCD, step 5 short and current limit, step 8 voltage limit and cutoff, and step 9 CAN timeout and restart. Disabling SOC also disables LCD. Disabling timeout also disables restart. Re-enable dependent checks explicitly. Existing recipes keep their selections. New switches default to enabled.

Basic checks retain station and charger identity, firmware, OCV, both operating points, controlled unloading, load OFF, CAN STOP, local control and final DC verification. A basic pass with skipped checks remains AFT INCOMPLETE. It does not qualify the skipped protections. The full CSV identifies skipped checks and the Excel summary uses the saved attempt settings.

The station inserts verified intermediate requests between unload targets. Step 7 limits each reduction to 2–4 A (default 3 A) with a separate timeout at each request. Step 9 controls open-circuit recovery after load OFF (4–15 seconds, default 8). These are maximum waits. The station proceeds when it verifies the result.

Steps 6 and 7 have independent dip windows for current reduction before Point 2 and each unload target. The initial window starts when the station requests the reduction. Each defaults to 1.5 seconds for new and saved recipes. Set 0 for immediate review or up to 2 seconds. The normal step timeout still applies.

With positive load current, a dip up to 0.5 V below the lower tolerance boundary (at most 2 V below CV) can settle. At 57 V ± 1 V the lowest reading eligible to wait is 55.5 V. Voltage must return to 56–58 V within the window. A dip resets confirmation. Two regulated in-band readings with distinct fresh CAN reports must confirm current before proceeding. Upper excursions, deeper or sustained dips, lost load control, faults and electrical trips still stop the run. Check the full CSV for the minimum and verification outcome of each settling event. Confirm behavior on a supervised unit before batch use.

## Version 1.2.22

In Recipes, open Edit recipe. Clear **Run short circuit and recovery** in step 5 and save to continue from Point 1 without a Short command. Step 5 also controls current limiting. Step 8 controls voltage limiting and voltage cutoff. All four tests start enabled for older recipes and after Restore Defaults. The rated preset preserves your choices.

An intentionally omitted test shows SKIPPED. A test that lacks the required equipment shows BLOCKED. Either leaves AFT INCOMPLETE if the basic checks pass. A failed active test still stops the sequence. Equipment checks, electrical trips, controlled unloading and final shutdown verification remain mandatory.

## Version 1.2.21

In recipe step 5, set the CAN message timeout for Short and recovery (1.5–5 s, default 5 s) and the short shutdown threshold (0.01–1.00 A, default 0.05 A). Older recipes inherit their saved shutdown threshold. Step 8 controls voltage cutoff separately. Identification, baseline, other operating points and the deliberate CAN pause keep their previous timing.

Only during the commanded short, charger CAN current is recorded as a peak for diagnosis. The CAN current trip resumes at release or the scheduled deadline, whichever comes first. The independent Maynuo current trip, CAN fault bits, voltage and power trips remain active. A reported STOP or a lost input still interrupts the test. Keep the independent stop available.

The direct Maynuo timer reserves the longest measured baseline read plus 50 ms for release. A slow link can still interrupt a test. A delayed or missing CV readback cannot establish a pass. Verify under supervision. The AFT batch export now saves an Excel workbook with one latest attempt per serial. The full CSV and backups remain available.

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
