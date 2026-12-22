"""Reconstruct the base package from the pinned published 1.2.15 installer without executing it."""
import hashlib
import json
from pathlib import Path
import struct
import subprocess
import sys
import tempfile

from build_gen2_delta import read_release

BASE_HASH = "ab4d60accc711c091699ba8aadc01cd33feb51c794b0a002a6fa88ebcc831430"


def recover(setup, archive):
    data = setup.read_bytes()
    if hashlib.sha256(data).hexdigest() != BASE_HASH:
        raise ValueError("Unexpected base installer hash")
    # The embedded ZIP ends with its own EOCD, followed by other PE resources.
    pos = data.rfind(b"PK\x05\x06")
    while pos >= 0:
        if pos + 22 <= len(data):
            size, offset, comment = struct.unpack_from("<IIH", data, pos + 12)
            start = pos - size - offset
            if start >= 0 and data.startswith(b"PK\x03\x04", start):
                archive.write_bytes(data[start:pos+22+comment])
                if read_release(archive)[3] != "1.2.15":
                    raise ValueError("Wrong release identity")
                return
        pos = data.rfind(b"PK\x05\x06", 0, pos)
    raise ValueError("No complete package in pinned Setup")


def main():
    setup, dest = map(Path, sys.argv[1:])
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp) / "base.zip"
        recover(setup, base)
        subprocess.run([sys.executable, str(Path(__file__).with_name("build_gen2_update.py")),
                        "--setup", "--base", str(base), "--output-dir", str(dest)], check=True)
    packages = []
    for path in sorted(dest.glob("*.update.json")):
        package = json.loads(path.read_text(encoding="utf-8"))
        info = package["installer"]
        binary = dest / info["filename"]
        if hashlib.sha256(binary.read_bytes()).hexdigest() != info["sha256"] or binary.stat().st_size != info["size"]:
            raise ValueError("Installer verification failed")
        packages.append(package)
    if len(packages) != 2 or {p["package_type"] for p in packages} != {"delta", "full"}:
        raise ValueError("Expected full and delta packages")
    manifest = {k: packages[0][k] for k in ("application", "version", "schema")}
    if any(p["version"] != manifest["version"] for p in packages):
        raise ValueError("Installer version mismatch")
    manifest.update(packages=packages, notes=(
        "BAXY 16S PDI with CAN, Maynuo and EIC. A private station profile and approved driver are required. "
        "Supervised integrated bench validation pending. Includes the Test reports tab and serial window Stop button."))
    (dest / "update-manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
