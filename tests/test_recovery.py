"""Crash recovery, interrupts, heartbeats, and storage fault handling."""

from __future__ import annotations

import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest

from agentguard import (
    ActionInProgressError,
    ActionNotInProgressError,
    ActionPreviouslyFailedError,
    ActionState,
    ActionStateUnknownError,
    AgentGuard,
    StorageError,
)


def test_real_process_crash_leaves_in_progress_and_requires_reconciliation(
    db_path: Path, worker_script: Path, tmp_path: Path
) -> None:
    marker = tmp_path / "crash-marker.txt"

    completed = subprocess.run(
        [
            sys.executable,
            str(worker_script),
            "crash",
            str(db_path),
            "crash-key",
            "charge_card",
            str(marker),
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert completed.returncode == 7, completed.stderr
    assert len(marker.read_text(encoding="utf-8").splitlines()) == 1

    guard = AgentGuard(db_path, stale_after_seconds=0.0)
    record = guard.get("crash-key", action="charge_card")
    assert record is not None
    assert record.state is ActionState.IN_PROGRESS
    assert record.result_available is False

    # The crash happened after the provider call in a real system. AgentGuard must
    # not re-run the callback.
    with pytest.raises(ActionInProgressError):
        guard.execute_once("crash-key", "charge_card", lambda: pytest.fail("must not run"))

    stale = guard.inspect_stale()
    assert record.id in [item.id for item in stale]

    reconciled = guard.reconcile(
        record.id, state=ActionState.UNKNOWN, note="worker crashed inside the callback"
    )
    assert reconciled.state is ActionState.UNKNOWN

    with pytest.raises(ActionStateUnknownError):
        guard.execute_once("crash-key", "charge_card", lambda: pytest.fail("must not run"))

    # Still exactly one execution across the crash and every later attempt.
    assert len(marker.read_text(encoding="utf-8").splitlines()) == 1


def test_heartbeat_extends_a_long_running_claim(db_path: Path, held_claim) -> None:
    guard = AgentGuard(db_path, stale_after_seconds=0.5)

    with held_claim(guard, key="slow", action="slow_action") as claim:
        time.sleep(0.6)
        assert [item.idempotency_key for item in guard.inspect_stale()] == ["slow"]

        refreshed = guard.heartbeat("slow", action="slow_action")
        assert refreshed.is_stale is False
        assert guard.inspect_stale() == []

        claim.release()

    finished = guard.get("slow", action="slow_action")
    assert finished is not None
    assert finished.state is ActionState.SUCCEEDED


def test_heartbeat_on_finished_action_raises(guard: AgentGuard) -> None:
    guard.execute_once("k", "act", lambda: "done")
    with pytest.raises(ActionNotInProgressError):
        guard.heartbeat("k", action="act")


def test_heartbeat_missing_action_raises(guard: AgentGuard) -> None:
    from agentguard import RecordNotFoundError

    with pytest.raises(RecordNotFoundError):
        guard.heartbeat("missing", action="act")


def test_keyboard_interrupt_is_recorded_as_unknown(guard: AgentGuard) -> None:
    def callback() -> None:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        guard.execute_once("k", "act", callback)

    record = guard.get("k", action="act")
    assert record is not None
    assert record.state is ActionState.UNKNOWN
    assert record.error_type == "KeyboardInterrupt"

    with pytest.raises(ActionStateUnknownError):
        guard.execute_once("k", "act", lambda: "again")


def test_callback_exception_is_recorded_as_failed(guard: AgentGuard) -> None:
    calls: list[int] = []

    def callback() -> None:
        calls.append(1)
        raise RuntimeError("provider exploded")

    with pytest.raises(RuntimeError, match="provider exploded"):
        guard.execute_once("k", "act", callback)

    record = guard.get("k", action="act")
    assert record is not None
    assert record.state is ActionState.FAILED
    assert record.error_type == "RuntimeError"
    assert record.error_message == "provider exploded"
    assert record.completed_at is not None
    assert record.attempt == 1

    with pytest.raises(ActionPreviouslyFailedError) as info:
        guard.execute_once("k", "act", callback)
    assert "does not retry" in str(info.value)
    assert calls == [1]


def test_explicit_retry_of_failed_action(guard: AgentGuard) -> None:
    attempts: list[int] = []

    def failing() -> None:
        attempts.append(1)
        raise ValueError("first attempt fails")

    with pytest.raises(ValueError):
        guard.execute_once("k", "act", failing)

    assert guard.execute_once("k", "act", lambda: "recovered", retry_failed=True) == "recovered"
    record = guard.get("k", action="act")
    assert record is not None
    assert record.state is ActionState.SUCCEEDED
    assert record.attempt == 2
    assert record.error_type is None
    assert record.error_message is None


def test_retry_does_not_apply_to_succeeded_or_unknown(guard: AgentGuard) -> None:
    guard.execute_once("ok", "act", lambda: "value")
    assert guard.execute_once("ok", "act", lambda: "other", retry_failed=True) == "value"


def test_success_write_failure_leaves_record_in_progress(guard: AgentGuard, monkeypatch) -> None:
    calls: list[int] = []

    def broken_complete(*args: object, **kwargs: object) -> None:
        raise StorageError("disk full while recording success")

    monkeypatch.setattr(guard._storage, "complete_success", broken_complete)

    with pytest.raises(StorageError, match="disk full"):
        guard.execute_once("k", "act", lambda: calls.append(1) or "sent")

    assert calls == [1]
    record = guard.get("k", action="act")
    assert record is not None
    assert record.state is ActionState.IN_PROGRESS

    # The side effect ran once and must never be repeated while the record exists.
    monkeypatch.undo()
    with pytest.raises(ActionInProgressError):
        guard.execute_once("k", "act", lambda: calls.append(2) or "again")
    assert calls == [1]


def test_storage_failure_during_claim_does_not_execute(guard: AgentGuard, monkeypatch) -> None:
    calls: list[int] = []

    def broken_claim(**kwargs: object) -> None:
        raise StorageError("database unavailable")

    monkeypatch.setattr(guard._storage, "claim", broken_claim)

    with pytest.raises(StorageError, match="database unavailable"):
        guard.execute_once("k", "act", lambda: calls.append(1) or "x")
    assert calls == []


def test_corrupt_result_json_is_tolerated(guard: AgentGuard, db_path: Path) -> None:
    guard.execute_once("k", "act", lambda: "sent")
    record = guard.get("k", action="act")
    assert record is not None

    with closing(sqlite3.connect(db_path)) as connection:
        connection.execute(
            "UPDATE actions SET result_json = ? WHERE id = ?", ("{not valid json", record.id)
        )
        connection.commit()

    damaged = guard.get("k", action="act")
    assert damaged is not None
    assert damaged.state is ActionState.SUCCEEDED
    assert damaged.result_available is False
    assert damaged.result_error == "corrupt_result_json"

    calls: list[int] = []
    from agentguard import DuplicateActionError

    with pytest.raises(DuplicateActionError):
        guard.execute_once("k", "act", lambda: calls.append(1) or "again")
    assert calls == []


def test_failed_record_never_auto_retries_after_restart(db_path: Path) -> None:
    first = AgentGuard(db_path)
    with pytest.raises(RuntimeError):
        first.execute_once("k", "act", lambda: (_ for _ in ()).throw(RuntimeError("boom")))

    second = AgentGuard(db_path)
    with pytest.raises(ActionPreviouslyFailedError):
        second.execute_once("k", "act", lambda: "retry")
