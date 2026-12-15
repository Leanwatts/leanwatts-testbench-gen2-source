# AKASA PDI bench checklist (supervised, owner runs it)

Before: charger and load input OFF; independent stop within reach; known-good AKASA unit.

1. Open PDI tab. **Find EIC** lists the analyzer; **Pair load** finds the Maynuo; **Check both** is read-only and leaves the load OFF.
2. Compare EIC AC volts, amps, frequency and DC volts/amps against a reference meter. **Record the PF sign and watts vs VA** (open item: one earlier run showed PF -1 and 1512 W against ~1476 VA). Efficiency stays marked unverified until this is signed off.
3. Sign in: LW employee number + password; then sign out and use Google; then unplug the network and confirm sign-in is refused with the "Ops could not be reached" message (no local login exists).
4. Work-order mode: download serials, scan an AKASA serial and its OEM serial, press Start, switch the charger on only at the prompt. Expect OCV with load OFF, 53 V, 55 V, taper, cutoff, shutdown.
5. Boundary checks if a programmable source is available: peak 24.0 A (FAIL) vs 24.1 A; cutoff 56.8 / 57.2 V inclusive.
6. Unplug the load USB mid-test: the app must stop, mark REVIEW, and show the load state as unknown (check it by hand).
7. Close the app mid-test, reopen: the attempt shows as REVIEW and nothing starts by itself.
8. Re-scan a tested serial: confirmation, RETEST attempt appended.
9. Export AKASA Excel; open in Excel; compare with the AKASA sample (columns, formulas, dispatch date).
10. Open the Ops Testing/QA PDI screen for the work order: the unit shows with the same numbers.
Capture: the session folder under `calibration_data/pdi/`, the Excel, photos of the load display at OCV and cutoff.
