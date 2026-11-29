"""The guided demo is executable documentation and must keep working."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

DEMO = Path(__file__).resolve().parents[1] / "examples" / "demo.py"


def test_demo_example_runs_end_to_end() -> None:
    completed = subprocess.run(
        [sys.executable, str(DEMO)],
        capture_output=True,
        text=True,
        timeout=180,
        cwd=DEMO.parents[1],
    )
    assert completed.returncode == 0, completed.stderr
    assert "[FAIL]" not in completed.stdout
    assert "the first call executed the callback" in completed.stdout
    assert "still exactly one provider call" in completed.stdout
    assert "an explicit retry is allowed and succeeds" in completed.stdout
