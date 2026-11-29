"""UNKNOWN state, stale claims, and explicit reconciliation."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from agentguard import (
    ActionInProgressError,
    ActionPreviouslyFailedError,
    ActionState,
    ActionStateUnknownError,
    AgentGuard,
    AgentGuardValidationError,
    ReconciliationError,
    RecordNotFoundError,
)


def test_stale_in_progress_record_is_reported(guard: AgentGuard, simulate_crash) -> None:
    record = simulate_crash(guard, key="crashed", action="charge_card")

    stale = guard.inspect_stale()
    assert [item.id for item in stale] == [record.id]
    assert stale[0].state is ActionState.IN_PROGRESS
    assert stale[0].is_stale is True
    assert stale[0].lease_expires_at is not None


def test_stale_record_still_blocks_and_explains(guard: AgentGuard, simulate_crash) -> None:
    simulate_crash(guard, key="crashed", action="charge_card")
    calls: list[int] = []

    with pytest.raises(ActionInProgressError) as info:
        guard.execute_once("crashed", "charge_card", lambda: calls.append(1))

    assert calls == []
    message = str(info.value)
    assert "lease has expired" in message
    assert "reconcile" in message
    assert "will NOT be retried automatically" in message


def test_reconcile_stale_to_unknown_never_retries(guard: AgentGuard, simulate_crash) -> None:
    record = simulate_crash(guard, key="crashed", action="charge_card")
    calls: list[int] = []

    updated = guard.reconcile(record.id, state=ActionState.UNKNOWN, note="worker crashed")

    assert updated.state is ActionState.UNKNOWN
    assert updated.completed_at is None
    assert guard.inspect_stale() == []

    with pytest.raises(ActionStateUnknownError) as info:
        guard.execute_once("crashed", "charge_card", lambda: calls.append(1))
    assert "may have accepted" in str(info.value)

    # Even the explicit retry switch only applies to FAILED records.
    with pytest.raises(ActionStateUnknownError):
        guard.execute_once("crashed", "charge_card", lambda: calls.append(1), retry_failed=True)
    assert calls == []


def test_reconcile_unknown_to_succeeded_backfills_result(guard: AgentGuard, simulate_crash) -> None:
    record = simulate_crash(guard, key="crashed", action="charge_card")
    guard.reconcile(record.id, state=ActionState.UNKNOWN)

    calls: list[int] = []
    updated = guard.reconcile(
        record.id,
        state=ActionState.SUCCEEDED,
        result={"provider_id": "ch_123"},
        note="provider confirms the charge",
    )

    assert updated.state is ActionState.SUCCEEDED
    assert updated.result == {"provider_id": "ch_123"}
    assert guard.execute_once("crashed", "charge_card", lambda: calls.append(1)) == {
        "provider_id": "ch_123"
    }
    assert calls == []


def test_reconcile_unknown_to_failed_allows_explicit_retry(
    guard: AgentGuard, simulate_crash
) -> None:
    record = simulate_crash(guard, key="crashed", action="charge_card")
    guard.reconcile(record.id, state=ActionState.UNKNOWN)
    guard.reconcile(
        record.id,
        state=ActionState.FAILED,
        error_message="provider rejected the request before accepting it",
    )

    calls: list[int] = []
    with pytest.raises(ActionPreviouslyFailedError):
        guard.execute_once("crashed", "charge_card", lambda: calls.append(1))
    assert calls == []

    assert (
        guard.execute_once(
            "crashed", "charge_card", lambda: calls.append(2) or "ok", retry_failed=True
        )
        == "ok"
    )
    assert calls == [2]
    retried = guard.get("crashed", action="charge_card")
    assert retried is not None
    assert retried.attempt == 2


def test_cannot_reconcile_to_in_progress(guard: AgentGuard, simulate_crash) -> None:
    record = simulate_crash(guard)
    with pytest.raises(ReconciliationError):
        guard.reconcile(record.id, state=ActionState.IN_PROGRESS)


def test_succeeded_is_terminal_except_for_result_backfill(guard: AgentGuard) -> None:
    guard.execute_once("k", "act", lambda: "first")
    record = guard.get("k", action="act")
    assert record is not None

    with pytest.raises(ReconciliationError):
        guard.reconcile(record.id, state=ActionState.UNKNOWN)
    with pytest.raises(ReconciliationError):
        guard.reconcile(record.id, state=ActionState.FAILED)

    backfilled = guard.reconcile(record.id, state=ActionState.SUCCEEDED, result="verified")
    assert backfilled.result == "verified"
    assert guard.execute_once("k", "act", lambda: "nope") == "verified"


def test_unknown_cannot_be_reconciled_to_unknown(guard: AgentGuard, simulate_crash) -> None:
    record = simulate_crash(guard)
    guard.reconcile(record.id, state=ActionState.UNKNOWN)
    with pytest.raises(ReconciliationError):
        guard.reconcile(record.id, state=ActionState.UNKNOWN)


def test_reconcile_by_key_and_action(guard: AgentGuard, simulate_crash) -> None:
    simulate_crash(guard, key="crashed", action="charge_card")
    updated = guard.reconcile(key="crashed", action="charge_card", state=ActionState.UNKNOWN)
    assert updated.idempotency_key == "crashed"
    assert updated.state is ActionState.UNKNOWN


def test_reconcile_requires_an_identifier(guard: AgentGuard) -> None:
    with pytest.raises(AgentGuardValidationError):
        guard.reconcile(state=ActionState.UNKNOWN)
    with pytest.raises(AgentGuardValidationError):
        guard.reconcile(key="k", state=ActionState.UNKNOWN)
    with pytest.raises(AgentGuardValidationError):
        guard.reconcile("record-id", key="k", action="act", state=ActionState.UNKNOWN)


def test_reconcile_missing_record_raises(guard: AgentGuard) -> None:
    with pytest.raises(RecordNotFoundError):
        guard.reconcile("does-not-exist", state=ActionState.UNKNOWN)
    with pytest.raises(RecordNotFoundError):
        guard.reconcile(key="nope", action="act", state=ActionState.UNKNOWN)


def test_reconcile_rejects_result_for_non_success(guard: AgentGuard, simulate_crash) -> None:
    record = simulate_crash(guard)
    with pytest.raises(AgentGuardValidationError):
        guard.reconcile(record.id, state=ActionState.UNKNOWN, result="nope")


def test_reconciliation_history_is_recorded(guard: AgentGuard, simulate_crash) -> None:
    record = simulate_crash(guard)
    guard.reconcile(record.id, state=ActionState.UNKNOWN, note="first look")
    updated = guard.reconcile(record.id, state=ActionState.FAILED, note="provider says no")

    history = updated.metadata.get("reconciliations")
    assert isinstance(history, list)
    assert len(history) == 2
    assert history[0]["from"] == "IN_PROGRESS"
    assert history[0]["to"] == "UNKNOWN"
    assert history[0]["note"] == "first look"
    assert history[1]["from"] == "UNKNOWN"
    assert history[1]["to"] == "FAILED"


def test_inspect_stale_is_namespace_scoped(db_path: Path, simulate_crash) -> None:
    default_guard = AgentGuard(db_path)
    other_guard = AgentGuard(db_path, namespace="other")
    simulate_crash(default_guard, key="a", action="act")
    simulate_crash(other_guard, key="b", action="act")

    assert len(default_guard.inspect_stale()) == 1
    assert len(other_guard.inspect_stale()) == 1
    assert default_guard.inspect_stale(namespace="other")[0].namespace == "other"


def test_stale_inspection_does_not_change_state(guard: AgentGuard, simulate_crash) -> None:
    record = simulate_crash(guard)
    guard.inspect_stale()
    time.sleep(0.01)
    unchanged = guard.get_by_id(record.id)
    assert unchanged is not None
    assert unchanged.state is ActionState.IN_PROGRESS
    assert unchanged.updated_at == record.updated_at
