"""Build a small Gen2 update (BASE -> the version in leanwatts_can/version.py) from a verified full package.

The immutable base full archive (any earlier Gen2 win64 ZIP) is the base. Changes cover the x86 CAN bridge, application files under leanwatts_can/
(no tests, no station data), VERSION.json and the install note change; the 1.1.11 launcher EXE
and the bundled runtime are reused byte for byte. The delta installer is then built by the
repository's own tools/build_gen2_delta.py (verified reconstruction of the complete target).

  python tools/build_gen2_update.py --base dist/Leanwatts-Testbench-Gen2-1.1.11-win64.zip \
      --output-dir build/gen2-update [--compiler PATH]

--compiler defaults to Windows' csc.exe (as for earlier releases). On macOS/Linux pass a wrapper
around Mono's `mcs` compiled against .NET Framework 4.5 reference assemblies: tools/mcs-csc-shim-net45.sh.
Nothing is published, installed or executed by this tool; existing outputs are never overwritten.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import zipfile
import tempfile

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
from build_gen2_delta import CSC, build as build_delta, digest, read_release, render_installer, safe_name, version_parts  # noqa: E402

PREFIX = "CAN-Calibration/"
APPLICATION = "leanwatts-testbench-gen2"

def notes(base, version):
    note = f"""Leanwatts Testbench Gen2 {version}

INSTALL OR UPDATE
Close Testbench and leave it closed during installation. For an exact installed
{base} release, run Leanwatts-Testbench-Gen2-Update-{base}-to-{version}.exe.
The EXE works by itself. Other versions, portable copies or modified installs
require the full Setup. Station accounts, settings, recipes, edited test programs
and reports are preserved. The small update replaces changed application files in
place and keeps a recovery backup.

WHAT IS NEW IN 1.2.28
- Home > SKD/ SF chargers PDI > Standard ATF > Ruchira 60-20.
  Test recipe edits the non-CAN settings. Use Add model on Home for another
  customer. Each profile keeps separate recipes, history and Excel reports.
  The AKASA and BAXY/CE choices keep their existing settings and sequences.

WHAT IS NEW IN 1.2.27
- Select Basic tests only and Save for CAN STOP under load at Point 2.
  The station verifies output decay before load OFF, then checks final
  shutdown and local control. No unload ramp, timeout test or restart.
  Older recipes keep their existing shutdown sequence until edited.

WHAT IS NEW IN 1.2.26
- BAXY recipe step 7 can skip unload checkpoints. Basic tests only clears
  that switch too. Existing recipes keep their checkpoints until edited.
  The controlled ramp, load OFF and verified STOP remain mandatory.
  Excel remarks record the ramp duration and any skipped unload test.

WHAT IS NEW IN 1.2.25
- BAXY recipe step 1 selects work-order, AKASA, both, or the existing
  shared barcode. Only the work-order serial is checked against Ops.
  AKASA is compared with CAN. Work-order only skips that comparison.
  Both labels appear in Excel. Unused order positions remain blank.

WHAT IS NEW IN 1.2.24
- BAXY now uses the saved OCV and transition tolerance (step 2) when raising
  voltage to Point 2. The five-reading grade and station trips still apply.

WHAT IS NEW IN 1.2.23
- Reset this section restores only the current tab, including test switches.
  Review limits and enabled tests before saving.
- BAXY Recipes > Edit recipe > Basic tests only > Save disables the eight
  optional checks in steps 3, 5, 8 and 9. AFT remains incomplete when skipped.
  Both operating points and verified shutdown remain mandatory.
- Unload uses verified intermediate steps (default maximum reduction 3 A).
  Step 9 includes the recovery timeout after load OFF.
- BAXY recipes have separate voltage dip windows for reducing current before
  Point 2 (step 6) and at each unload step (step 7). Default 1.5 s, range
  0 to 2 s. Zero restores immediate review. A dip cannot count as a pass.
  The existing electrical trips, step timeouts and shutdown checks stay active.

WHAT IS NEW IN 1.2.22
- BAXY recipe step 5 can skip Short and recovery or current limiting. Step 8
  can skip voltage limiting or cutoff. Clear the relevant checkbox and save.
  All default to enabled. Skipped tests leave AFT incomplete. Electrical trips,
  controlled unloading and verified shutdown remain mandatory.
- PDI report archive support queues supported files for Ops, including existing
  reports. Local copies remain on the station. Check archive status in Test reports.

WHAT IS NEW IN 1.2.21
- BAXY short and recovery CAN timeout is editable from 1.5 to 5 s (default 5 s).
  Short shutdown threshold is separately adjustable up to 1.00 A. Check recipe
  step 5. Existing shutdown settings carry forward. Voltage cutoff is unchanged.
- During intentional Short only, record CAN current peaks for diagnosis. The
  Maynuo current trip and CAN voltage, power and fault checks stay active.
  CV release starts early to allow for measured communication time. Keep the
  independent stop available. Supervised hardware validation is pending.
- Automatic and manual AFT batch reports use Excel (.xlsx).

WHAT IS NEW IN 1.2.20
- BAXY shows live DC before analyzer logging, step results and local completion times.
- Recipe steps follow the test sequence. Each operating point has its own voltage
  and current ranges. Existing recipes inherit their previous grading limits.
- A temporary Maynuo UNREG indication during reduction resets confirmation.
  Fresh CAN and two regulated readings are required before the deadline.
- Rated BAXY 16S runs automatically request Maynuo Short after point 1 and
  command CV after the configured interval (default 3 seconds). PC and serial
  communication are required for release. Keep the independent stop available.
  Supervised validation is pending. The 60 A and 60 V requests remain blocked.

WHAT IS NEW IN 1.2.19
- BAXY 16S: select and save 53 V, 55 A and 57 V, 50 A in Load + EIC.
  Existing recipes remain unchanged. Check bench ratings and supervise validation.
- AFT batch report with work order, final barcode, saved tolerances, and separate
  efficiency estimates from paired AC samples at assumed PF 1.00.
- Protection capture review is offline only. No live short or 60 A / 60 V commands.
  The private station profile, driver, EIC, and electrical trips remain required.

WHAT IS NEW IN 1.2.18
- BAXY 16S verifies each current reduction before removing the load. Review the
  recipe before use. Maximum command 55 A, measured ceiling up to 56 A, trip 59 V.
- EIC measurement quality is logged separately. Keep EIC connected. Export a
  printable inspection summary alongside Full CSV. Validate under supervision.

WHAT IS NEW IN 1.2.17
- Select BAXY/CE 16S on Home. Review the numbered recipe steps and save the limits.
  Connect Maynuo, EIC and CAN before starting. The station requires the private
  16S profile and approved local driver, both supplied separately.
- Initial settings are 10 A at 52 V and 54 V. Watch the SOC display and keep
  the independent stop available through the timeout, restart and final STOP.
  Supervised validation of the integrated EIC and charger sequence is pending.
  Taper and automatic low-current cutoff testing remain disabled.

WHAT IS NEW IN 1.2.16
- New Test reports tab: pick a work order to see every serial's result, open one serial's report, and download the work order or serial report as PDF or CSV. It reads from Ops, so it needs the Dashboard connection.
- Serial windows have their own Stop button while a test is running.
- If Ops is busy, a result now stays in the queue and is sent again instead of being marked rejected.

WHAT IS NEW IN 1.2.15
- PDI screen: the open-circuit voltage card now shows the accepted value as soon as that test passes and keeps it while the later tests run. It used to show a different, live value until the whole run finished.
- PDI screen: the stage cards and reading tiles are the same size, and error messages are larger, bold and boxed instead of fine print.
- Serial details: double-click a serial in the Tested list (or select it and press "Details of selected serial") to see its result, attempts, readings, graph, log and suggested next steps in one window. The suggestions are automatic hints, not a diagnosis.
- Debug reports: "Report a problem" on the PDI screen and "Send debug report" in Settings > Dashboard send a note, the app log and the open serial's readings to Ops, or save them as a zip file. API keys and passwords are removed first. The app now keeps a rolling log file in its data folder.

WHAT IS NEW IN 1.2.14
- Sign-in: pressing Enter after typing the employee number and password now signs in. It used to close the window.
- PDI reports: one folder per work order, Reports/<work order>/, with one copy each of the Full, Range and AKASA files covering every session, and a new "Session date and time" column. Rolling backups are kept in the _backup folder. Individual tests go to Reports/Individual/<date>/. Folders made by earlier versions are left as they are.
- Work order recipes from Ops (off by default): Settings > Dashboard > "Use the recipe Ops assigns to the work order". When on, a work order run uses the recipe an admin assigned in Ops and cannot start without one. Leave it off until Ops has the feature.

WHAT IS NEW IN 1.2.13
- Software updates now look for releases under the Leanwatts organisation. Nothing else changed from 1.2.12.

WHAT IS NEW IN 1.2.12
- Select a charger on Home. Each variant has independent recipes, work orders, resume and reports.
- Install the approved local station profile once per Windows account under Recipes > Edit recipe > CAN.
- Set the approved limits before testing. Serial checks are read-only.

WHAT IS NEW IN 1.2.11
- Gen-1 PDI shift handover: when the next shift's operator resumes a session started by someone else, the bench now asks "Take it over as <you>?" instead of refusing. On yes, the handover is written into the session history with both names and the time. Tests already run stay under the operator who ran them; new ones are recorded under the new operator.
- The full CSV export now names the operator who ran each test, not just the session's current operator.

WHAT IS NEW IN 1.2.10
- Gen-1 PDI: the Pre-potting / Post-potting choice is gone. A work order has one PDI session, and results go to Ops as a single "PDI" stage. Sessions saved by an earlier version still open, resume and export.
- Gen-1 PDI: a charger added on Ops after a session started (for example the replacement for a written-off unit, WO-S00471-1-301) is no longer refused as "not a unit of the work order". The bench asks Ops for the latest serial list, takes the new unit in and widens the range to include it, then carries on with the test.

WHAT IS NEW IN 1.2.9
- Gen-1 PDI: a charger that is still ramping its current up at the 53 V or 55 V step no longer stops the test with "UNREG not cleared". The test now waits for regulation for up to 100 seconds, never counts UNREG readings as stable, and still stops at once on a protection fault. If UNREG never clears it ends as REVIEW and says how long it waited.

WHAT IS NEW IN 1.2.8
- Gen-1 PDI test screen: the trace charts are removed; only the live readings and the pass/fail result remain, with larger numbers.
- The tested-serials list is wider (60/40 split) and shows both the AKASA and OEM serial numbers.
- Exported report files now start with the work order number (or Individual) and the session date.

WHAT IS NEW IN 1.2.7
- Gen-1 PDI test screen redesigned so the live readings are the spotlight: a stage rail (OCV, 53 V CV, 55 V CV,
  cutoff) with each stage's state and result, very large load voltage and load current, bigger AC voltage,
  AC current, power factor and input power, and a live voltage/current trace underneath with the recipe's
  limits. At the end a PASS/FAIL banner and the reasons sit directly under the numbers. The tested-serials list
  is a narrow column. No change to how the instruments are driven or graded.

WHAT IS NEW IN 1.2.6
- PDI Instruments: one "Check connection" button replaces Find EIC, Pair load and Check both. It finds the
  analyzer and the Maynuo load, fills both port lists, and runs the read-only check. If it finds several
  candidates it asks you to pick one instead of guessing. The load input stays OFF.
- Gen-1 PDI (pull request 16): inspections keyed by OEM serial, operator view split, session reports archived,
  power factor calculated from the analyzer's measured watts and RMS readings, VA/|W| shown as a diagnostic
  when the analyzer's power is inconsistent, OEM-only history export.

WHAT IS NEW IN 1.2.5
- Updates, GitHub sign-in and the Ops connection now also trust four bundled public root certificates
  (USERTrust ECC/RSA, ISRG X1/X2) in addition to the Windows certificate store. This fixes "HTTPS
  verification failed" on a PC whose Windows store lacks GitHub's root. Certificate and host-name
  verification stay on.

WHAT IS NEW IN 1.2.4
- Update check: when GitHub's API cannot be reached, the app now tries the direct github.com download
  and shows the real reason (DNS, timeout, certificate/clock, proxy) instead of a generic network message.
- Home screen: after sign-in choose Gen-1 PDI or Gen-2 EoL Calibration; each shows only its own tabs.
  A Stop button in the header appears during any run, and Settings is locked while a run is active.
- Maynuo setup for PDI is checked more strictly (idle current, faults, limits) and a mismatch now reports
  the expected and observed mode codes, setpoint, remote and input state. No ON command is sent after a mismatch.
- Start-up lock errors name the busy station and offer Retry; the PDI database is closed cleanly on exit.

WHAT IS NEW IN 1.2.3
- PDI: fixes "Load mode/setpoint/input state readback did not match". The PDI tab commissioned the
  Maynuo load with the wrong mode codes (1/2); it now uses the codes the load reports
  (0x3B01 CC / 0x3B02 CV), the same as Load Setup. Not yet confirmed on the real load.

WHAT IS NEW IN 1.2.2
- The app asks you to sign in when it opens, with your Ops dashboard login: LW employee number and
  password, or Google in the browser. There is no local username or password. If Ops cannot be
  reached, nobody can sign in. The signed-in person is recorded on sessions, reports, firmware and
  PDI results, and a Sign out button in the header returns to the sign-in (not while a run or
  session is active).
- PDI tab: the Work order field is now a dropdown of the Ops work orders. Picking one downloads its
  serials from Ops automatically; the first/last range is taken from the Ops list and the Leanwatts
  serial must be one of its serials. A sync line shows whether results were sent to Ops, with Retry.

WHAT IS NEW IN 1.2.1
- Software updates now check the Leanwatts source repository's releases, so later versions can be
  found with Check for updates. Install 1.2.1 from the local update file once; after that, updates
  are offered in the app. Nothing else changed from 1.2.0.

WHAT IS NEW IN 1.2.0 (AKASA PDI)
- New PDI tab: the AKASA 57 V / 25 A pre-dispatch inspection (no CAN). Pair the Maynuo load and
  the EIC analyzer on the tab, scan the AKASA serial (and the Leanwatts serial in work-order mode),
  press Start, switch the charger on only when asked. The test runs OCV, 53 V, 55 V, taper and
  cutoff and grades PASS, FAIL or REVIEW with the reasons. Results are kept on this PC and can be
  exported as the AKASA Excel report, CSV or a JSON backup. Efficiency is shown as unverified
  until the analyzer's power-factor sign is checked on the bench.
- Work-order PDI results are sent to the Ops dashboard (Testing/QA) when it is configured;
  without a network they wait and are sent later.
- Operator sign-in for PDI is Ops only: LW employee number and password, or Google in the
  browser, exactly as on the Ops dashboard. There is no local username or password; if Ops
  cannot be reached nobody can sign in to PDI.

ALSO NEW (from 1.1.17, first released here)
- Bundled recipe "Ruchira 48V 20A 1.2kW non-CAN" is added to Variant Recipes at start-up if no
  variant with that name exists (saved as a DRAFT; its limits are partly assumed and must be
  confirmed against the charger specification before use).
- No operator login on the calibration station: the station identity is recorded instead, and
  anyone at the station may approve firmware programming. Finished PASS/FAIL units are queued
  for the dashboard automatically.
- Nothing from 1.1.16 or 1.1.17 has had a supervised bench run yet.

ALSO NEW (since 1.1.11)
- Per-serial EoL report: press Generate report for a charger in History & Reports.
  One report per work-order serial; nothing is produced or sent automatically.
  Reports are queued locally and sent to the ops dashboard when it is configured
  (Settings > Dashboard: URL, API key, station name). With no network they wait
  and are sent later.
- Work-order serial list: enter a work order, press Download serials, then scan a
  serial barcode. Unknown, other-work-order, rejected, replaced or already-tested
  serials show a warning; nothing is blocked.
- "Other number" stays selected for the same serial after Parameters + Calibration,
  so Test can be started on the same charger without re-entering it.
- End-current cutoff test: each CC step-down is now applied to the running load
  (the load's CC command is re-sent after the new current), and a failure message
  shows the last demand and the measured current.
- Much faster with large sessions (100+ chargers).
- Operator and station are recorded when a charger starts.
- Settings > Dashboard: saving, testing or removing the API key no longer asks for an
  administrator password (the key is issued by an administrator every 90 days).
- Work order dropdown (Auto Calibration Session): pick a work order from the dashboard list
  (open ones first, then signed-off ones for 14 days, then Past work orders) or still type
  one. The list refreshes when the tab opens, when you press Download serials and from the
  Refresh button; offline it shows the last list marked as old.
- Sign off: closes a work order on the dashboard after an operator login and a confirmation
  that shows the untested count, with an optional note. It needs the network; nothing is
  queued offline. Signing off the same work order twice shows the first sign-off.
- Fixed: Download serials always said "Dashboard not configured" even with the dashboard set up.
- Variant Recipes > Import preset: fill a new variant from a preset file (JSON, or a
  two-column CSV of field,value). The values are only a draft until you press Save variant.

NEW PC (full Setup)
Run Leanwatts-Testbench-Gen2-Setup-{version}.exe. Copy the old PC's
CAN-Calibration\\calibration_data folder to a USB stick first and choose it in Setup under
"Existing calibration_data folder"; recipes, operator accounts, settings and reports carry over.
The dashboard API key is stored per Windows account and must be entered again on the new PC.
{"- This build replaces the first 1.1.12 package, which did not include the Other number and cutoff step-down fixes." + chr(10) if base == "1.1.12" else ""}
NOT YET VERIFIED ON THE BENCH
The cutoff step-down fix, the Generate report and dashboard sending, and warn-only
handling of rejected/replaced serials need a supervised bench run before production
use. Calibration PASS still means the save request was accepted; persistence after an
AC power cycle is not verified.
"""
    local = f"""Leanwatts Testbench Gen2 - local update {base} to {version}

1. Copy this ZIP to the production laptop and extract it.
2. Close Leanwatts Testbench Gen2 and leave it closed during the update.
3. Run Leanwatts-Testbench-Gen2-Update-{base}-to-{version}.exe.
4. Reopen the desktop shortcut and confirm About shows {version}.

The EXE works by itself. Its matching .update.json is only needed when using
Settings > Software updates > Install local test update. Other versions or
modified installations require the full Setup {version} EXE.
The small update replaces changed application files in place and retains a
recovery backup. Station accounts, recipes, programs, settings and reports are preserved.
The EXE is not code-signed; Windows may show a SmartScreen prompt.
"""
    return note, local


def assert_no_station_or_vendor(files):
    forbidden_names = {"gdlink_cli.exe", "gdlink.dll", "gddap.dll", "gd_mcu_dll.dll", "firmware_profiles.json",
                       "controlcan.dll"}
    for name in files:
        lowered = name.replace("\\", "/").lower()
        parts = lowered.split("/")
        if (lowered.startswith(("research/", "calibration_data/", "outbox/", "worklists/"))
                or any(part in {"gdutility-official", "gd-linkutilityprogrammer", "firmware_images", "waveshare"} for part in parts)
                or lowered.endswith(".lwp") or parts[-1] in forbidden_names):
            raise ValueError("Station or vendor content is excluded: " + name)


def application_files(source_root):
    """Application files under leanwatts_can/ (never tests or caches), keyed by package-relative name."""
    base = Path(source_root) / "leanwatts_can"
    found = {}
    for path in sorted(base.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(Path(source_root)).as_posix()
        parts = relative.split("/")
        if "tests" in parts or "__pycache__" in parts or path.suffix in (".pyc", ".pyo"):
            continue
        found[relative] = path.read_bytes()
    return found


def artifact(path):
    with path.open("rb") as stream:
        checksum = hashlib.file_digest(stream, "sha256").hexdigest()
    path.with_suffix(path.suffix + ".sha256").write_text(checksum + "  " + path.name + "\n", encoding="ascii")
    return {"artifact": str(path), "bytes": path.stat().st_size, "sha256": checksum}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base", type=Path, required=True, help="Exact complete 1.1.11 win64 ZIP")
    parser.add_argument("--output-dir", type=Path, required=True, help="New (empty or absent) output directory")
    parser.add_argument("--source-root", type=Path, default=ROOT, help="Source tree holding leanwatts_can (default: this repo)")
    parser.add_argument("--setup", action="store_true", help="Also build the full Setup EXE for a fresh PC")
    parser.add_argument("--compiler", type=Path, default=CSC, help="csc.exe, or a csc-compatible wrapper")
    args = parser.parse_args(argv)

    root = args.source_root.resolve()
    match = re.search(r'^VERSION = "([^"]+)"', (root / "leanwatts_can/version.py").read_text(encoding="utf-8"), re.M)
    if not match:
        raise SystemExit("leanwatts_can/version.py has no VERSION.")
    version = match.group(1)
    out = args.output_dir.resolve()
    if out.exists() and any(out.iterdir()):
        raise SystemExit("The output directory is not empty; published outputs are never overwritten.")
    out.mkdir(parents=True, exist_ok=True)
    icon = root / "leanwatts_can/assets/leanwatts.ico"
    logo = root / "leanwatts_can/assets/leanwatts-logo-light.png"
    if not icon.is_file() or not logo.is_file():
        raise SystemExit("Approved Leanwatts icon/logo assets are missing.")

    files, baseline, _, base_version = read_release(args.base)
    if version_parts(version) <= version_parts(base_version):
        raise SystemExit(f"The update ({version}) must be newer than its base ({base_version}).")
    note, local_note = notes(base_version, version)
    exe_name = f"Leanwatts-Testbench-Gen2-Update-{base_version}-to-{version}.exe"
    bridge = "vendor_can/CanReceiveBridge.exe"
    if bridge not in files:
        raise SystemExit("Full base package lacks the station CAN bridge")
    with tempfile.TemporaryDirectory() as work:
        binary = Path(work) / "CanReceiveBridge.exe"
        subprocess.run([str(args.compiler), "/nologo", "/target:exe", "/platform:x86", "/optimize+",
                        "/reference:System.Web.Extensions.dll", "/out:" + str(binary),
                        str(root / "tools" / "CanReceiveBridge.cs")], check=True)
        files[bridge] = binary.read_bytes()
    overlay = application_files(root)
    for name, data in overlay.items():
        files[name] = data
    # Files that were application files in the base but no longer exist in the source tree are removed.
    for name in [n for n in files if n.startswith("leanwatts_can/") and "/tests/" not in n and n not in overlay]:
        files.pop(name)
    for name in [n for n in files if re.fullmatch(r"INSTALL-AND-UPDATE-GEN2-[0-9.]+\.txt", n)]:
        files.pop(name)
    files[f"INSTALL-AND-UPDATE-GEN2-{version}.txt"] = note.encode("utf-8")
    files["VERSION.json"] = (json.dumps({"application": APPLICATION, "version": version}, indent=2) + "\n").encode()
    assert_no_station_or_vendor(files)
    for name in files:
        safe_name(name)
    manifest = {name: digest(data) for name, data in sorted(files.items())}
    changed = {name for name in set(baseline) | set(manifest) if baseline.get(name) != manifest.get(name)}
    allowed = ({bridge, "VERSION.json", f"INSTALL-AND-UPDATE-GEN2-{base_version}.txt", f"INSTALL-AND-UPDATE-GEN2-{version}.txt"}
               | {n for n in changed if n.startswith("leanwatts_can/") and "/tests/" not in n})
    if not changed <= allowed:
        raise SystemExit("Unexpected release changes: " + repr(sorted(changed - allowed)))

    full = out / f"Leanwatts-Testbench-Gen2-{version}-win64.zip"
    with zipfile.ZipFile(full, "x", zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        for name, data in sorted(files.items()):
            archive.writestr(PREFIX + name, data)
        archive.writestr(PREFIX + "MANIFEST.json", json.dumps(manifest, indent=2) + "\n")
    verified, _, _, built_version = read_release(full)
    if built_version != version or verified != files:
        raise SystemExit("The target package differs from its approved sources.")

    delta = out / exe_name
    report = build_delta(args.base, full, version, delta, compiler=args.compiler, icon=icon, logo=logo)
    if args.setup:
        setup = out / f"Leanwatts-Testbench-Gen2-Setup-{version}.exe"
        work = out / "setup.build"
        work.mkdir()
        generated = work / "CanCalibrationSetup.cs"
        generated.write_text(render_installer((root / "tools/CanCalibrationSetup.cs").read_text(encoding="utf-8"), version,
                             artifact(full)["sha256"], incremental=False), encoding="utf-8")
        subprocess.run([str(args.compiler), "/nologo", "/target:winexe", "/platform:anycpu", "/optimize+",
            "/r:System.Windows.Forms.dll", "/r:System.Drawing.dll", "/r:System.IO.Compression.dll",
            "/r:System.IO.Compression.FileSystem.dll", "/r:System.Web.Extensions.dll", "/out:" + str(setup),
            "/win32icon:" + str(icon), "/resource:" + str(full) + ",payload.zip",
            "/resource:" + str(logo) + ",branding.png", str(generated)], cwd=root, check=True)
        info = artifact(setup)
        setup.with_suffix(".update.json").write_text(json.dumps(dict(schema=1, application=APPLICATION, version=version,
            package_type="full", installer=dict(filename=setup.name, asset_name=setup.name, sha256=info["sha256"], size=info["bytes"])),
            indent=2) + "\n", encoding="utf-8")
        print(json.dumps({"setup": info}, indent=2), flush=True)
    update_json = delta.with_suffix(".update.json")
    exe_info = artifact(delta)
    local = out / f"Leanwatts-Testbench-Gen2-Update-{base_version}-to-{version}-local.zip"
    with zipfile.ZipFile(local, "x", zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        archive.write(delta, delta.name)
        archive.write(update_json, update_json.name)
        archive.writestr("READ-ME.txt", local_note)
    local_info = artifact(local)
    summary = dict(exe=exe_info, local_zip=local_info, changed_files=report["changed_files"], removed_files=report["removed_files"],
                   full_target_file_count=report["full_target_file_count"], installer_executed=False, code_signed=False)
    (out / "build-summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"exe": exe_info, "local_zip": local_info, "changed": len(report["changed_files"]),
                      "removed": report["removed_files"]}, indent=2))


if __name__ == "__main__":
    main()
