# Supervised bench checklist: 1.1.17, Ruchira 48V 20A 1.2kW non-CAN

For the USER to run on the Windows testbench. Agents do not run this. Nothing here has been run yet.
Setup: Maynuo M8437B load (0-500 V, 0-120 A, 3700 W) over RS232; charger plugged into a wall outlet
(NO programmable AC source: AC on/off is by the plug or switch); NON-CAN unit, SB50 output to the load.
Record date, operator, charger serial, ambient temperature at the top of your evidence folder.

## 0. Before energising - confirm the ASSUMED values (stop here until done)
Open the charger specification/datasheet and tick each. If any differs, STOP and tell the engineer;
do not edit the recipe on the bench to make it pass.
- [ ] Rated output: LiFePO4, 58.4 V, 20 A, SB50 (these come from Ruchira's order lines).
- [ ] **End/cutoff current 1.0 A is an ASSUMPTION.** Spec value: ______ A
- [ ] **Max voltage 60 V is an ASSUMPTION** (must be above the charger's worst-case OCV). Spec value: ______ V
- [ ] **Max current 22 A is an ASSUMPTION** (must be above the charger's worst-case CC). Spec value: ______ A
- [ ] Load limit check: 58.4 V x 20 A = 1168 W, within 3700 W; 60 V x 22 A = 1320 W, within 3700 W.
- [ ] Load wiring polarity and cable rating for 22 A checked; load input OFF; emergency isolation within reach.

## Stop and do NOT continue if any of these happen
- Any charger output above **60 V** or above **22 A** (read on the load display, not only the app).
- The charger or load gets hot to touch, a fan fails, or you smell burning or see smoke/discolouration.
- The load shows an unexpected state (input ON when the app says OFF, current when the load is OFF,
  protection/OVP/OCP/OPP/OTP lights, reading that does not follow the app, communication drops).
- The app crashes, freezes, or reports a result you did not expect from this checklist.
- The charger output does not fall low after you unplug it, or sparks at the SB50.
Action: press the load input OFF, unplug the charger from the wall, then note what happened. Do not retry.

## 1. Update install (first copy the `calibration_data` folder as a backup)
- [ ] App closed. Run the matching update EXE (Windows may warn: not code-signed). Expect it to finish with no error.
- [ ] Open the app. Settings > About shows **1.1.17**. PASS/FAIL: ____
- [ ] Existing recipes, operators and sessions are still there (compare with the backup). PASS/FAIL: ____
Evidence: screenshot of About; the update program's final message; list of `calibration_data` before/after.

## 2. Recipe appears and is selected
- [ ] Variant Recipes lists "Ruchira 48V 20A 1.2kW non-CAN" once. Open it: values equal the spec table
  (58.4 V, 20 A, end current 1.0, max 60 V / 22 A / 1320 W). Note it is a Draft. PASS/FAIL: ____
- [ ] Close and reopen the app: still exactly one such recipe, nothing else changed. PASS/FAIL: ____
- [ ] Auto Calibration Session: the variant is selectable (shown as Draft). PASS/FAIL: ____
- [ ] Fallback: if it is missing, Variant Recipes > Import preset with
  `Ruchira-48V-20A-1200W-noncan-variant.json`, then Save variant. Record that the fallback was needed (this is a FAIL of criterion 2/6).
Evidence: screenshots; copy of `calibration_data\profiles.json` (before and after).

## 3. Dry run, load OFF, charger NOT connected
- [ ] Load Setup: select COM port, probe. Identity matches M8437B. Load input stays OFF. PASS/FAIL: ____
- [ ] Start a session with the variant; scan/enter a test serial. Note exactly what the app allows. PASS/FAIL: ____
- [ ] Expected: **Parameters + Calibration is blocked** with a Draft / incomplete-parameters message, because the
  recipe has no CAN parameters. The block message appearing = PASS. Do NOT work around it. If it starts, STOP and report.
- [ ] Test button: if it is allowed, abort before the load is ever engaged and note the step it reached.
Evidence: screenshots of messages; the session JSON in `calibration_data\sessions`.

## 4. Current calibration and 5. Voltage calibration
Expected: **not runnable** for this recipe in 1.1.17 (no CAN parameters, Draft). Record "blocked as expected"
or "unexpectedly ran" (the latter is a STOP). These two steps are not verified for a non-CAN unit and need a separate design.
If, and only if, the engineer has explicitly approved a different procedure in writing, follow that, not this page.

## 6. The three tests (Test, external restart) - only if step 3 allowed Test, and step 0 is fully ticked
Set the load off. Connect charger to the load, charger NOT plugged in. Use one charger only. Stay at the bench.
- [ ] Open-circuit voltage: when the app asks, plug the charger in. Expected: output rises to about 58.4 V
  (within +/-0.1 V) and never exceeds 60 V. PASS/FAIL: ____ measured ____ V
- [ ] Full current: load CV 49 V, charger in constant current. Expected about 20 A (within +/-0.1 A), never above 22 A,
  load power below 3700 W, no heat. PASS/FAIL: ____ measured ____ A
- [ ] End current / observed shutdown: load steps current down from 5 A; expected the charger output falls to low near the
  1.0 A cutoff (compare with the spec value from step 0). PASS/FAIL: ____ observed cutoff ____ A
- [ ] After the run the load is OFF, the app shows the unit result, and the charger is unplugged. Note whether the verdict is PASS or FAIL
  and why (the pass rule needs zero CAN frames sent; whether a non-CAN unit meets the rule is unverified, so a FAIL with a clear reason is acceptable information).
Evidence to capture: for a Test-tab run, the run folder `calibration_data\test_runs\<run_id>\` (`run.json`, `program.json`, `recipe.json`,
`can-events.jsonl`, `can-trace.csv`, `result.json`, `load-readings.csv`, `activity.json`, `summary.csv/html`, `READ-ME.txt`) and its .zip.
For a session run: `calibration_data\sessions\<id>.json`, `.csv`, `.html`, `.detail.html`, and the `<id>.evidence\<attempt_id>.json` sidecar.
Also: a phone photo of the load display at the peak reading, and a short written note of anything unusual.

## Result summary (fill in)
| Acceptance criterion (spec) | Checked in step | PASS / FAIL / NOT RUN |
|---|---|---|
| 2, 3, 5, 8 seed adds one record only; existing untouched | 1, 2 | |
| 4, 9 values equal the table | 2 | |
| 6 recipe on operator screen and Variant Recipes | 2 | |
| 10 version 1.1.17 | 1 | |
| Non-CAN end-to-end flow | 3-6 | UNVERIFIED until run |

Not covered by this checklist: persistence after AC power cycle, signed installer, any CAN charger variant, dashboard sending.
