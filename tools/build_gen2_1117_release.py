"""Build the frozen 1.1.16 -> 1.1.17 release; never install or access hardware.

WINDOWS BUILD MACHINE ONLY (needs csc.exe). Not to be run by agents. Release artifacts of
earlier versions are immutable inputs; existing outputs are never overwritten.

Naming: tools/build_gen2_117_release.py is the historical 1.1.7 builder, so this one is
build_gen2_1117_release.py (same scheme as 1110/1111/1112).

Changed files are DERIVED, not hand-listed: every file under leanwatts_can/ in this source tree is
compared byte-for-byte with the verified 1.1.16 full release and the differences overlay it. That
covers *.py and the new data folder leanwatts_can/bundled_recipes/*.json. The build refuses if no
bundled recipe JSON exists, if a new file lies outside the allowed folders, or if anything other
than the overlay, the launcher, VERSION.json and the install note differs from 1.1.16.

Outputs (in dist/, naming as the 1.1.16 release):
  Leanwatts-Testbench-Gen2-1.1.17-win64.zip (+ .sha256)
  Leanwatts-Testbench-Gen2-Setup-1.1.17.exe (+ .sha256, .update.json)
  Leanwatts-Testbench-Gen2-Update-1.1.16-to-1.1.17.exe / -local.zip   (dist/from-1.1.16/)
  Leanwatts-Testbench-Gen2-Update-1.1.11-to-1.1.17.exe / -local.zip   (dist/)
  build-summary.json
Inputs required in dist/: the 1.1.16 and 1.1.11 full win64 ZIPs.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import sys
import zipfile

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))
from build_gen2_delta import build as build_delta, digest, read_release, render_installer, safe_name, version_parts
from build_gen2_release import artifact, compile_cs
from leanwatts_can.version import VERSION as APPLICATION_VERSION

VERSION = "1.1.17"
BASE_VERSION = "1.1.16"          # overlay base and first update-from baseline
OLD_DELTA_BASE_VERSION = "1.1.11"  # second update-from baseline, as the 1.1.16 release shipped
PREFIX = "CAN-Calibration/"
DIST = ROOT / "dist"
BASE = DIST / f"Leanwatts-Testbench-Gen2-{BASE_VERSION}-win64.zip"
OLD_BASE = DIST / f"Leanwatts-Testbench-Gen2-{OLD_DELTA_BASE_VERSION}-win64.zip"
FULL = DIST / f"Leanwatts-Testbench-Gen2-{VERSION}-win64.zip"
SETUP = DIST / f"Leanwatts-Testbench-Gen2-Setup-{VERSION}.exe"
DELTA = DIST / "from-1.1.16" / f"Leanwatts-Testbench-Gen2-Update-{BASE_VERSION}-to-{VERSION}.exe"
DELTA_OLD = DIST / f"Leanwatts-Testbench-Gen2-Update-{OLD_DELTA_BASE_VERSION}-to-{VERSION}.exe"
LOCAL = DELTA.with_name(DELTA.stem + "-local.zip")
LOCAL_OLD = DELTA_OLD.with_name(DELTA_OLD.stem + "-local.zip")
SUMMARY = DIST / "build-summary.json"
REPORT = ROOT / f"artifacts/gen2-{VERSION}-packaging.json"
WORK = ROOT / f"artifacts/installer-gen2-{VERSION}-build"
ICON = ROOT / "leanwatts_can/assets/leanwatts.ico"
LOGO = ROOT / "leanwatts_can/assets/leanwatts-logo-light.png"
NOTE_FILE = ROOT / f"tools/INSTALL-AND-UPDATE-GEN2-{VERSION}.txt"

# New (not in 1.1.16) files may only appear here. Changed existing files may be anywhere in leanwatts_can/.
NEW_FILE_PREFIXES = ("leanwatts_can/bundled_recipes/", "leanwatts_can/tests/")
DATA_FOLDER = "leanwatts_can/bundled_recipes/"
FIXED_CHANGES = {"Leanwatts-Testbench-Gen2.exe", "VERSION.json",
                 f"INSTALL-AND-UPDATE-GEN2-{BASE_VERSION}.txt", f"INSTALL-AND-UPDATE-GEN2-{VERSION}.txt"}
NOTES = ("Adds the bundled recipe 'Ruchira 48V 20A 1.2kW non-CAN': it is added to Variant Recipes "
         "if missing and shown on the operator screen; existing recipes are never changed. "
         "Not yet run on the bench. Station data is preserved.")
LOCAL_NOTE = """Leanwatts Testbench Gen2 - local update {base} to {version}

1. Copy this ZIP to the production laptop and extract it.
2. Close Leanwatts Testbench Gen2 and leave it closed during the update.
3. Run Leanwatts-Testbench-Gen2-Update-{base}-to-{version}.exe.
4. Reopen the desktop shortcut and confirm About shows {version}.

The EXE works by itself. Its matching .update.json is only needed when using
Settings > Software updates > Install local test update. Other versions or
modified installations require the full Setup {version} EXE.
The small update replaces changed application files in place and retains a
recovery backup. It does not rename the installed application folder.
Station accounts, recipes, programs, settings and reports are preserved.
Not code-signed; not yet run on a real station or the bench. Read
INSTALL-AND-UPDATE-GEN2-{version}.txt (inside the application folder) first.
"""


def assert_no_station_or_vendor_package(files):
    forbidden_names = {"gdlink_cli.exe", "gdlink.dll", "gddap.dll", "gd_mcu_dll.dll",
                       "firmware_profiles.json", "controlcan.dll"}
    for name in files:
        lowered = name.replace("\\", "/").lower()
        parts = lowered.split("/")
        if (lowered.startswith(("research/", "calibration_data/"))
                or any(part in {"gdutility-official", "gd-linkutilityprogrammer", "firmware_images", "waveshare"} for part in parts)
                or parts[-1] in forbidden_names):
            raise ValueError("Station or newly downloaded vendor content is excluded: " + name)


def render_launcher(source):
    numeric = ".".join(str(part) for part in version_parts(VERSION))
    for field in ("AssemblyVersion", "AssemblyFileVersion"):
        source, count = re.subn(rf'{field}\("[^\"]+"\)', f'{field}("{numeric}")', source)
        if count != 1:
            raise ValueError("Launcher version marker is missing: " + field)
    return source


def derive_overlay(base_files):
    """Return {name: bytes} for every leanwatts_can/ file that is new or differs from the base."""
    overlay = {}
    package = ROOT / "leanwatts_can"
    for path in sorted(package.rglob("*")):
        if not path.is_file():
            continue
        name = path.relative_to(ROOT).as_posix()
        if "__pycache__" in path.parts or path.suffix in (".pyc", ".pyo"):
            continue
        data = path.read_bytes()
        if name in base_files:
            if base_files[name] != data:
                overlay[name] = data
        elif name.startswith(NEW_FILE_PREFIXES):
            overlay[name] = data
        else:
            raise ValueError("New file outside the allowed folders (not in 1.1.16): " + name)
    recipes = [n for n in overlay if n.startswith(DATA_FOLDER) and n.endswith(".json")]
    if not recipes:
        raise ValueError("No leanwatts_can/bundled_recipes/*.json found: the feature data would not ship.")
    return overlay


def write_sha(path):
    info = artifact(path)
    Path(str(path) + ".sha256").write_text(info["sha256"] + "  " + path.name + "\n", encoding="ascii")
    return info


def local_zip(delta, local, base_version):
    with zipfile.ZipFile(local, "x", zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        archive.write(delta, delta.name)
        archive.write(delta.with_suffix(".update.json"), delta.with_suffix(".update.json").name)
        archive.writestr("READ-ME.txt", LOCAL_NOTE.format(base=base_version, version=VERSION))
    return write_sha(local)


def main():
    if APPLICATION_VERSION != VERSION:
        raise SystemExit("Application version does not match the release builder.")
    if not NOTE_FILE.is_file():
        raise SystemExit("Install note is missing: " + str(NOTE_FILE))
    note = NOTE_FILE.read_text(encoding="utf-8")
    if "TODO" in note + NOTES:
        raise SystemExit("Finalize release notes before building.")
    outputs = [FULL, SETUP, DELTA, DELTA_OLD, LOCAL, LOCAL_OLD, REPORT, SUMMARY]
    if any(path.exists() for path in outputs):
        raise SystemExit("1.1.17 artifacts already exist; preserving them.")
    if not ICON.is_file() or not LOGO.is_file():
        raise SystemExit("Approved Leanwatts icons are missing.")
    files, baseline, _, base_version = read_release(BASE)
    if base_version != BASE_VERSION:
        raise ValueError("The overlay base must be the frozen 1.1.16 release.")
    if read_release(OLD_BASE)[3] != OLD_DELTA_BASE_VERSION:
        raise ValueError("The second update baseline must be the frozen 1.1.11 release.")
    WORK.mkdir(parents=True, exist_ok=True)
    launcher_source = WORK / "CanCalibrationLauncher.cs"
    launcher_source.write_text(render_launcher((ROOT / "tools/CanCalibrationLauncher.cs").read_text(encoding="utf-8")), encoding="utf-8")
    launcher = WORK / "Leanwatts-Testbench-Gen2.exe"
    compile_cs(launcher_source, launcher, "/win32icon:" + str(ICON))
    overlay = derive_overlay(files)
    files.update(overlay)
    files["Leanwatts-Testbench-Gen2.exe"] = launcher.read_bytes()
    files.pop(f"INSTALL-AND-UPDATE-GEN2-{BASE_VERSION}.txt", None)
    files[f"INSTALL-AND-UPDATE-GEN2-{VERSION}.txt"] = note.encode("utf-8")
    files["VERSION.json"] = (json.dumps({"application": "leanwatts-testbench-gen2", "version": VERSION}, indent=2) + "\n").encode()
    assert_no_station_or_vendor_package(files)
    for name in files:
        safe_name(name)
    manifest = {name: digest(data) for name, data in sorted(files.items())}
    changed_paths = {name for name in set(baseline) | set(manifest) if baseline.get(name) != manifest.get(name)}
    allowed = set(overlay) | FIXED_CHANGES
    if not changed_paths <= allowed:
        raise ValueError("Unexpected release changes: " + repr(sorted(changed_paths - allowed)))
    print("Files changed against 1.1.16 (review before trusting the build):")
    for name in sorted(changed_paths):
        print("  " + name, flush=True)
    DIST.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(FULL, "x", zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        for name, data in sorted(files.items()):
            archive.writestr(PREFIX + name, data)
        archive.writestr(PREFIX + "MANIFEST.json", json.dumps(manifest, indent=2) + "\n")
    verified, _, _, version = read_release(FULL)
    if version != VERSION or verified != files:
        raise ValueError("The full package differs from its approved sources.")
    full_info = write_sha(FULL)
    delta_info = build_delta(BASE, FULL, VERSION, DELTA, icon=ICON, logo=LOGO)
    delta_old_info = build_delta(OLD_BASE, FULL, VERSION, DELTA_OLD, icon=ICON, logo=LOGO)
    del verified, files
    generated = WORK / "CanCalibrationSetup.cs"
    generated.write_text(render_installer((ROOT / "tools/CanCalibrationSetup.cs").read_text(encoding="utf-8"),
        VERSION, full_info["sha256"], incremental=False), encoding="utf-8")
    compile_cs(generated, SETUP, "/win32icon:" + str(ICON), "/r:System.IO.Compression.dll",
               "/r:System.IO.Compression.FileSystem.dll", "/r:System.Web.Extensions.dll",
               "/resource:" + str(FULL) + ",payload.zip", "/resource:" + str(LOGO) + ",branding.png")
    setup_info = write_sha(SETUP)
    full_manifest = {"schema": 1, "application": "leanwatts-testbench-gen2", "version": VERSION,
        "package_type": "full", "notes": NOTES,
        "installer": {"filename": SETUP.name, "asset_name": SETUP.name,
                      "sha256": setup_info["sha256"], "size": setup_info["bytes"]}}
    SETUP.with_suffix(".update.json").write_text(json.dumps(full_manifest, indent=2) + "\n", encoding="utf-8")
    local_info = local_zip(DELTA, LOCAL, BASE_VERSION)
    local_old_info = local_zip(DELTA_OLD, LOCAL_OLD, OLD_DELTA_BASE_VERSION)
    summary = {"exe": {k: delta_old_info[k] for k in ("artifact", "bytes", "sha256")},
        "local_zip": {"artifact": str(LOCAL_OLD), "bytes": local_old_info["bytes"], "sha256": local_old_info["sha256"]},
        "changed_files": delta_old_info["changed_files"], "removed_files": delta_old_info["removed_files"],
        "from_1_1_16": {"exe": {k: delta_info[k] for k in ("artifact", "bytes", "sha256")},
            "local_zip": {"artifact": str(LOCAL), "bytes": local_info["bytes"], "sha256": local_info["sha256"]},
            "changed_files": delta_info["changed_files"], "removed_files": delta_info["removed_files"]},
        "setup": {k: setup_info[k] for k in ("artifact", "bytes", "sha256")},
        "full_target_file_count": len(manifest), "installer_executed": False, "code_signed": False}
    SUMMARY.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    report = {"version": VERSION, "base_versions": [BASE_VERSION, OLD_DELTA_BASE_VERSION],
        "artifacts": [setup_info, full_info, delta_info, delta_old_info, local_info, local_old_info],
        "manifest_files": len(manifest), "approved_changed_paths": sorted(changed_paths),
        "windows_icons_embedded": True, "station_data_included": False,
        "archive_integrity_verified": True, "installer_compiled": True,
        "installer_executed": False, "code_signed": False, "online_feed_published": False,
        "hardware_access": False, "previous_release_artifacts_preserved": True,
        "gdlink_vendor_package_included": False, "waveshare_sdk_included": False,
        "firmware_images_or_station_profiles_included": False,
        "installer_source_sha256": digest((ROOT / "tools/CanCalibrationSetup.cs").read_bytes())["sha256"]}
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
