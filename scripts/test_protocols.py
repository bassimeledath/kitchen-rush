"""Run every test with its intended source version, including the frozen v2 replay tests."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# These modules reconstruct requests and verify the exact v2 package membership and hashes.
REPLAY = (
    "tests/test_funding_recovery.py",
    "tests/test_phonellm_cpu_transport_check.py",
    "tests/test_phonellm_durable_recovery.py",
)
ARCHIVE_SHA256 = "c0c1b2ce82c783d7e0d3c553fc9897d3738d38d3e83a948a292ce4f1e8026392"


def run_tests(root, args):
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", *args],
        cwd=root,
        env={**os.environ, "PYTHONPATH": str(root / "src")},
    ).returncode


def replay_tests():
    # Use the current tests, orchestration and evidence. Only the simulator comes from
    # the archived package. Never replace files in the working checkout.
    campaign = json.loads((ROOT / "data/v2/release-r2/campaign.json").read_text())
    archive = ROOT / campaign["orchestration"]["archive"]
    if hashlib.sha256(archive.read_bytes()).hexdigest() != ARCHIVE_SHA256:
        raise ValueError("Unexpected source archive for v2 replay tests")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with zipfile.ZipFile(archive) as z:
            for name in z.namelist():
                if name.startswith("src/kitchenrush/") and name.endswith(".py"):
                    z.extract(name, root)
        for name in ("scripts", "tests"):
            shutil.copytree(ROOT / name, root / name, ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(ROOT / "data/v2", root / "data/v2")
        return run_tests(root, REPLAY)


if __name__ == "__main__":
    print("Replaying archived v2 evidence", flush=True)
    archived = replay_tests()
    print("Testing the current checkout", flush=True)
    current = run_tests(ROOT, [f"--ignore={path}" for path in REPLAY])
    sys.exit(archived or current)
