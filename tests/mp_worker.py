"""Subprocess worker for multi-process concurrency and crash tests.

This is a script, not a test module. It is invoked with ``sys.executable`` so the
tests exercise real OS processes, real SQLite locks, and a real abrupt exit.

Modes
-----
``claim``  Wait on a barrier file, then race other workers to claim one identity.
``crash``  Claim an identity, write a marker, and die with ``os._exit(7)`` inside
           the callback, simulating a hard crash after the claim.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from agentguard import (  # noqa: E402
    ActionInProgressError,
    AgentGuard,
    DuplicateActionError,
)

RESULT_PREFIX = "AGENTGUARD_RESULT:"


def _emit(payload: dict[str, object]) -> None:
    print(RESULT_PREFIX + json.dumps(payload), flush=True)


def _wait_for(path: Path, timeout: float = 60.0) -> None:
    deadline = time.monotonic() + timeout
    while not path.exists():
        if time.monotonic() > deadline:
            raise SystemExit(f"timed out waiting for {path}")
        time.sleep(0.005)


def _append_marker(marker: Path) -> None:
    with marker.open("a", encoding="utf-8") as handle:
        handle.write(f"{os.getpid()}\n")
        handle.flush()
        os.fsync(handle.fileno())


def claim_worker(argv: list[str]) -> None:
    db, key, action, ready_file, go_file, marker, sleep_seconds = argv
    guard = AgentGuard(db, busy_timeout_ms=30_000)
    Path(ready_file).write_text(str(os.getpid()), encoding="utf-8")
    _wait_for(Path(go_file))

    def callback() -> dict[str, object]:
        _append_marker(Path(marker))
        time.sleep(float(sleep_seconds))
        return {"pid": os.getpid()}

    try:
        value = guard.execute_once(key, action, callback)
    except ActionInProgressError:
        _emit({"status": "in_progress"})
    except DuplicateActionError:
        _emit({"status": "duplicate"})
    else:
        _emit({"status": "executed", "value": value})


def crash_worker(argv: list[str]) -> None:
    db, key, action, marker = argv
    guard = AgentGuard(db, stale_after_seconds=0.0, busy_timeout_ms=30_000)

    def callback() -> None:
        _append_marker(Path(marker))
        os._exit(7)

    guard.execute_once(key, action, callback)
    _emit({"status": "unexpected-return"})


def main(argv: list[str]) -> None:
    if len(argv) < 2:
        raise SystemExit("usage: mp_worker.py <claim|crash> ...")
    mode = argv[1]
    if mode == "claim":
        claim_worker(argv[2:])
    elif mode == "crash":
        crash_worker(argv[2:])
    else:
        raise SystemExit(f"unknown mode: {mode}")


if __name__ == "__main__":
    main(sys.argv)
