"""Run the whole unit suite and exit with the real result.

Qt can crash the interpreter while tearing down after the last test (seen on
CI: exit code 139 on Linux although every test passed). The exit code here is
the test outcome, and the process then ends without the crashing teardown. On
Windows even that exit can report 1, so the outcome is also written to
test-result.txt (PASS or FAIL), which CI checks.
Tests use fake instruments only; no hardware, serial port or network is opened.
"""
import os
import sys
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(ROOT))

def run(pattern, result_path):
    folder = str(ROOT / "leanwatts_can" / "tests")
    suite = unittest.defaultTestLoader.discover(folder, pattern=pattern, top_level_dir=folder)
    result = unittest.TextTestRunner(verbosity=1).run(suite)
    ok = result.wasSuccessful()
    result_path.write_text("PASS\n" if ok else "FAIL\n", encoding="ascii")
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(0 if ok else 1)


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--module":
        run(sys.argv[2], Path(sys.argv[3]))
    target = ROOT / "test-result.txt"
    target.write_text("FAIL\n", encoding="ascii")
    if os.name != "nt":
        run("test_*.py", target)
    # Separate Qt lifetimes on Windows. A crash before a module's result is a failure.
    paths = sorted((ROOT / "leanwatts_can" / "tests").rglob("test_*.py"))
    if not paths or len({p.name for p in paths}) != len(paths):
        raise RuntimeError("Expected unique test module filenames")
    failed = []
    with tempfile.TemporaryDirectory() as temp:
        for path in paths:
            print("Testing", path.name, flush=True)
            marker = Path(temp) / (path.stem + ".txt")
            child = subprocess.run([sys.executable, str(Path(__file__).resolve()), "--module", path.name, str(marker)])
            if not marker.exists() or marker.read_text(encoding="ascii").strip() != "PASS":
                failed.append((path.name, child.returncode))
    if failed:
        raise SystemExit(f"Failed or interrupted modules: {failed}")
    print(f"OK: {len(paths)} modules", flush=True)
    target.write_text("PASS\n", encoding="ascii")
