# BAXY 16S supervised station check

Select **BAXY/CE 16S** on Home and open PDI. Use **Recipes > Edit recipe** to review and save the numbered steps. Each attempt stores its own settings. Previously saved recipes may use higher currents. Check every limit before approving the run.

The application update excludes the private 16S profile and station driver. The station requires both, including when using an alternative adapter. Keep them local. The recipe editor accepts a pinned profile under the first tab. The approved x86 ControlCAN.dll belongs under %LOCALAPPDATA%/Leanwatts/ControlCAN. Installation and recipe selection do not start a test.

## Acceptance checklist

1. Confirm wiring, polarity, insulation, cooling, instrument ratings and an independent stop. Start with the charger and load input OFF. Check connection with the selected CAN adapter, Maynuo and EIC. Confirm a missing device prevents testing.
2. Scan the exact OEM serial and review the current and trip limits. Follow the charger power prompt. Confirm low-current identification, all three charger message groups, firmware 66 and serial agreement before loading.
3. Capture five stable OCV readings at a 58.4 V target. Check the LCD for 25% followed by 75% and verify both echoes.
4. For the initial 10 A recipe, capture five stable samples at 52 V then 54 V. Check EIC AC values, power factor and efficiency against the instruments. The initial grading tolerances are 1 V and 2 A in either direction. The separate limits are 59 V, 12 A and 710 W. The full-current taper and automatic low-current cutoff are outside this test.
5. Verify load OFF. Monitor the 15 s pause with no START or SOC traffic. Verify the charger goes silent and falls below 1 V by the deadline. Allow up to five more seconds to confirm five readings at or below 0.1 V. Failure must inhibit restart.
6. Observe one restart at up to 5 A with input OFF. Confirm identity and output voltage again. Check repeated STOP, five final readings at or below 0.1 V, input OFF and local control. Confirm the LCD values only if observed.
7. Keep the local LW PDI CSV and session record. Verify the saved points, shutdown evidence and serial. Record cancellation and fault outcomes separately. Resolve every unverified shutdown independently before another test.

The integrated cycle with physical EIC, charger and load still needs supervised verification. Offline tests use synthetic data.
