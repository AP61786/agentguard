"""Duplicate blocking: the central guarantee of the library."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from agentguard import (
    ActionInProgressError,
    ActionState,
    AgentGuard,
    DuplicateActionError,
    DuplicatePolicy,
)


def test_duplicate_call_does_not_execute(guard: AgentGuard) -> None:
    calls: list[int] = []

    def callback() -> str:
        calls.append(1)
        return "sent"

    assert guard.execute_once("k", "send", callback) == "sent"
    assert guard.execute_once("k", "send", callback) == "sent"
    assert guard.execute_once("k", "send", callback) == "sent"
    assert calls == [1]


def test_duplicate_returns_stored_result(guard: AgentGuard) -> None:
    guard.execute_once("k", "send", lambda: {"id": 7, "status": "ok"})
    assert guard.execute_once("k", "send", lambda: {"id": 999}) == {"id": 7, "status": "ok"}


def test_duplicate_after_restart(db_path: Path) -> None:
    calls: list[int] = []
    first = AgentGuard(db_path)
    assert first.execute_once("k", "send", lambda: calls.append(1) or "sent") == "sent"

    second = AgentGuard(db_path)
    assert second.execute_once("k", "send", lambda: calls.append(2) or "again") == "sent"
    assert calls == [1]


def test_on_duplicate_raise_policy(db_path: Path) -> None:
    guard = AgentGuard(db_path, on_duplicate=DuplicatePolicy.RAISE)
    guard.execute_once("k", "send", lambda: "sent")
    with pytest.raises(DuplicateActionError) as info:
        guard.execute_once("k", "send", lambda: "again")
    assert info.value.record is not None
    assert info.value.record.state is ActionState.SUCCEEDED
    assert "already SUCCEEDED" in str(info.value)


def test_duplicate_error_carries_record_and_identity(db_path: Path) -> None:
    guard = AgentGuard(db_path, on_duplicate="raise")
    guard.execute_once("my-key", "my-action", lambda: "sent")
    with pytest.raises(DuplicateActionError) as info:
        guard.execute_once("my-key", "my-action", lambda: "again")
    record = info.value.record
    assert record is not None
    assert record.idempotency_key == "my-key"
    assert record.action == "my-action"
    assert record.namespace == "default"


def test_unserializable_result_still_blocks_and_explains(guard: AgentGuard) -> None:
    calls: list[int] = []

    class Opaque:
        pass

    def callback() -> Opaque:
        calls.append(1)
        return Opaque()

    first = guard.execute_once("k", "act", callback)
    assert isinstance(first, Opaque)
    assert calls == [1]

    with pytest.raises(DuplicateActionError) as info:
        guard.execute_once("k", "act", callback)
    assert calls == [1]
    assert info.value.record is not None
    assert info.value.record.state is ActionState.SUCCEEDED
    assert info.value.record.result_available is False
    assert info.value.record.result_error == "result_not_serializable"


def test_cached_result_is_json_normalized(guard: AgentGuard) -> None:
    moment = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    guard.execute_once("k", "act", lambda: {"when": moment})
    cached = guard.execute_once("k", "act", lambda: {})
    assert cached == {"when": "2026-01-02T03:04:05+00:00"}


def test_oversized_result_is_not_stored(db_path: Path) -> None:
    guard = AgentGuard(db_path, max_result_bytes=64)
    guard.execute_once("k", "act", lambda: "x" * 1000)
    record = guard.get("k", action="act")
    assert record is not None
    assert record.state is ActionState.SUCCEEDED
    assert record.result_available is False
    assert record.result_error == "result_too_large"
    with pytest.raises(DuplicateActionError):
        guard.execute_once("k", "act", lambda: "again")


def test_reentrant_call_inside_callback_is_blocked(guard: AgentGuard) -> None:
    inner_calls: list[int] = []

    def callback() -> str:
        with pytest.raises(ActionInProgressError):
            guard.execute_once("k", "act", lambda: inner_calls.append(1))
        return "outer"

    assert guard.execute_once("k", "act", callback) == "outer"
    assert inner_calls == []


def test_in_progress_blocks_another_caller(guard: AgentGuard, held_claim) -> None:
    with held_claim(guard, key="held-key", action="held-action") as claim:
        calls: list[int] = []
        with pytest.raises(ActionInProgressError) as info:
            guard.execute_once("held-key", "held-action", lambda: calls.append(1))
        assert calls == []
        assert info.value.record is not None
        assert info.value.record.state is ActionState.IN_PROGRESS
        claim.release()

    record = guard.get("held-key", action="held-action")
    assert record is not None
    assert record.state is ActionState.SUCCEEDED
