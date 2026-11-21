"""Leak guard: the probe runs in a clean subprocess, so its checks are strict."""

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_traffic_leaves_no_connections_sessions_tasks_or_memory_growth() -> None:
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-W", "error", str(ROOT / "tests" / "leak_probe.py")],
        cwd=ROOT,
        env={**os.environ, "PYTHONPATH": str(ROOT)},
        capture_output=True,
        text=True,
        timeout=300,  # the probe drives every module's read endpoints
        check=False,
    )
    assert result.returncode == 0, f"{result.stderr}\n{result.stdout}"
