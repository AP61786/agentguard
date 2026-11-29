"""Concurrency: threads and real OS processes racing for one identity.

These tests use real SQLite files, real ``BEGIN IMMEDIATE`` contention, and real
subprocesses. Nothing is mocked.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from agentguard import ActionInProgressError, ActionState, AgentGuard

RESULT_PREFIX = "AGENTGUARD_RESULT:"


def _parse_worker_output(stdout: str) -> list[dict[str, Any]]:
    results = []
    for line in stdout.splitlines():
        if line.startswith(RESULT_PREFIX):
            results.append(json.loads(line[len(RESULT_PREFIX) :]))
    return results


def _run_claim_workers(
    worker_script: Path,
    db_path: Path,
    *,
    count: int,
    key: str,
    action: str,
    sleep_seconds: float = 1.5,
) -> tuple[list[dict[str, Any]], Path]:
    workdir = db_path.parent
    ready_dir = workdir / "ready"
    ready_dir.mkdir()
    go_file = workdir / "go"
    marker = workdir / "executed.txt"

    processes: list[subprocess.Popen[str]] = []
    for index in range(count):
        ready_file = ready_dir / f"{index}.ready"
        processes.append(
            subprocess.Popen(
                [
                    sys.executable,
                    str(worker_script),
                    "claim",
                    str(db_path),
                    key,
                    action,
                    str(ready_file),
                    str(go_file),
                    str(marker),
                    str(sleep_seconds),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
        )

    deadline = time.monotonic() + 90
    while len(list(ready_dir.glob("*.ready"))) < count:
        if time.monotonic() > deadline:
            for process in processes:
                process.kill()
            raise AssertionError("workers did not become ready in time")
        time.sleep(0.01)

    go_file.write_text("go", encoding="utf-8")

    results: list[dict[str, Any]] = []
    for process in processes:
        stdout, stderr = process.communicate(timeout=120)
        assert process.returncode == 0, f"worker failed:\nstdout={stdout}\nstderr={stderr}"
        results.extend(_parse_worker_output(stdout))

    return results, marker


def test_threads_with_separate_guards_cannot_both_execute(db_path: Path) -> None:
    thread_count = 8
    executed: list[str] = []
    lock = threading.Lock()
    barrier = threading.Barrier(thread_count)
    results: list[str] = []
    in_progress: list[ActionInProgressError] = []
    unexpected: list[BaseException] = []

    def callback() -> str:
        with lock:
            executed.append("run")
        time.sleep(0.05)
        return "done"

    def work() -> None:
        try:
            barrier.wait(timeout=30)
            local_guard = AgentGuard(db_path, busy_timeout_ms=30_000)
            results.append(local_guard.execute_once("race", "race_action", callback))
        except ActionInProgressError as exc:
            in_progress.append(exc)
        except BaseException as exc:
            unexpected.append(exc)

    threads = [threading.Thread(target=work) for _ in range(thread_count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)

    assert unexpected == []
    assert executed == ["run"]
    assert len(results) + len(in_progress) == thread_count
    assert all(value == "done" for value in results)

    record = AgentGuard(db_path).get("race", action="race_action")
    assert record is not None
    assert record.state is ActionState.SUCCEEDED
    assert record.attempt == 1


def test_threads_with_a_shared_guard(db_path: Path) -> None:
    guard = AgentGuard(db_path, busy_timeout_ms=30_000)
    executed: list[int] = []
    lock = threading.Lock()
    barrier = threading.Barrier(6)
    errors: list[BaseException] = []

    def callback() -> int:
        with lock:
            executed.append(1)
        time.sleep(0.05)
        return 42

    def work() -> None:
        try:
            barrier.wait(timeout=30)
            assert guard.execute_once("shared", "act", callback) == 42
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=work) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)

    assert executed == [1]
    assert all(isinstance(error, ActionInProgressError) for error in errors)


def test_processes_cannot_both_execute(db_path: Path, worker_script: Path) -> None:
    results, marker = _run_claim_workers(
        worker_script, db_path, count=6, key="mp-race", action="mp_race_action"
    )

    executed = [result for result in results if result["status"] == "executed"]
    blocked = [result for result in results if result["status"] in {"in_progress", "duplicate"}]

    assert len(results) == 6
    assert len(executed) == 1, results
    assert len(blocked) == 5, results
    marker_lines = marker.read_text(encoding="utf-8").splitlines()
    assert len(marker_lines) == 1

    record = AgentGuard(db_path).get("mp-race", action="mp_race_action")
    assert record is not None
    assert record.state is ActionState.SUCCEEDED
    assert record.result_available is True
    assert record.result["pid"] == executed[0]["value"]["pid"]


def test_duplicate_after_processes_finish(db_path: Path, worker_script: Path) -> None:
    _run_claim_workers(
        worker_script,
        db_path,
        count=2,
        key="mp-dup",
        action="mp_dup_action",
        sleep_seconds=0.1,
    )
    calls: list[int] = []
    assert (
        AgentGuard(db_path).execute_once("mp-dup", "mp_dup_action", lambda: calls.append(1))
        is not None
    )
    assert calls == []
