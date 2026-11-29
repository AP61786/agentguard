"""Input validation: malformed arguments must fail before any database work."""

from __future__ import annotations

from pathlib import Path

import pytest

from agentguard import (
    ActionState,
    AgentGuard,
    AgentGuardValidationError,
    InvalidActionError,
    InvalidConfigError,
    InvalidKeyError,
    InvalidNamespaceError,
)


@pytest.mark.parametrize(
    "key",
    [
        "",
        " ",
        " leading",
        "trailing ",
        "line\nbreak",
        "null\x00byte",
        "tab\tcharacter",
        "x" * 513,
        123,
        None,
        b"bytes",
    ],
)
def test_invalid_keys_are_rejected(guard: AgentGuard, key: object) -> None:
    with pytest.raises(InvalidKeyError):
        guard.execute_once(key, "act", lambda: 1)  # type: ignore[arg-type]
    assert guard.list_actions(limit=10) == []


@pytest.mark.parametrize(
    "key",
    [
        "customer_123_welcome_email",
        "user:42/charge",
        "invoice.2026-01-01",
        "key with internal spaces",
        "üñïçødé-ключ-🔑",
        "a" * 512,
    ],
)
def test_valid_keys_are_accepted(guard: AgentGuard, key: str) -> None:
    assert guard.execute_once(key, "act", lambda: "ok") == "ok"
    assert guard.get(key, action="act") is not None


@pytest.mark.parametrize("action", ["", "has space", "-leading", "a" * 201, "bad/slash", 123, None])
def test_invalid_actions_are_rejected(guard: AgentGuard, action: object) -> None:
    with pytest.raises(InvalidActionError):
        guard.execute_once("k", action, lambda: 1)  # type: ignore[arg-type]


@pytest.mark.parametrize("namespace", ["", "has space", ".leading", "a" * 201, 123, None])
def test_invalid_namespaces_are_rejected(namespace: object, db_path: Path) -> None:
    with pytest.raises((InvalidNamespaceError, InvalidConfigError)):
        AgentGuard(db_path, namespace=namespace)  # type: ignore[arg-type]


def test_valid_action_and_namespace_identifiers(guard: AgentGuard) -> None:
    guard.execute_once("k", "com.example.send_email-v1:primary", lambda: 1, namespace="app_1")
    record = guard.get("k", action="com.example.send_email-v1:primary", namespace="app_1")
    assert record is not None


def test_invalid_namespace_on_execute_once(guard: AgentGuard) -> None:
    with pytest.raises(InvalidNamespaceError):
        guard.execute_once("k", "act", lambda: 1, namespace="bad namespace")


def test_non_callable_callback_is_rejected(guard: AgentGuard) -> None:
    with pytest.raises(AgentGuardValidationError):
        guard.execute_once("k", "act", "not callable")  # type: ignore[arg-type]
    assert guard.get("k", action="act") is None


@pytest.mark.parametrize(
    "kwargs",
    [
        {"stale_after_seconds": -1},
        {"stale_after_seconds": float("nan")},
        {"stale_after_seconds": "5"},
        {"stale_after_seconds": True},
        {"busy_timeout_ms": -1},
        {"busy_timeout_ms": 1.5},
        {"busy_timeout_ms": True},
        {"busy_timeout_ms": 600_001},
        {"on_duplicate": "nope"},
        {"on_duplicate": 3},
        {"max_result_bytes": 0},
        {"max_result_bytes": "big"},
        {"capture_results": 1},
        {"create_parent_dirs": "yes"},
    ],
)
def test_invalid_configuration_is_rejected(db_path: Path, kwargs: dict[str, object]) -> None:
    with pytest.raises(InvalidConfigError):
        AgentGuard(db_path, **kwargs)  # type: ignore[arg-type]


def test_config_accepts_string_duplicate_policy(db_path: Path) -> None:
    guard = AgentGuard(db_path, on_duplicate="raise")
    assert guard.config.on_duplicate.value == "raise"


@pytest.mark.parametrize("limit", [0, -1, 1001, "10", True])
def test_invalid_list_limit_is_rejected(guard: AgentGuard, limit: object) -> None:
    with pytest.raises(AgentGuardValidationError):
        guard.list_actions(limit=limit)  # type: ignore[arg-type]
    with pytest.raises(AgentGuardValidationError):
        guard.inspect_stale(limit=limit)  # type: ignore[arg-type]


@pytest.mark.parametrize("offset", [-1, 1.5, "0", True])
def test_invalid_list_offset_is_rejected(guard: AgentGuard, offset: object) -> None:
    with pytest.raises(AgentGuardValidationError):
        guard.list_actions(limit=10, offset=offset)  # type: ignore[arg-type]


def test_invalid_state_value_is_rejected(guard: AgentGuard) -> None:
    with pytest.raises(InvalidConfigError):
        guard.list_actions(state="NOT_A_STATE")  # type: ignore[arg-type]


def test_state_strings_are_accepted(guard: AgentGuard) -> None:
    guard.execute_once("k", "act", lambda: 1)
    assert len(guard.list_actions(state="SUCCEEDED")) == 1
    assert len(guard.list_actions(state=ActionState.SUCCEEDED)) == 1


def test_record_id_validation(guard: AgentGuard) -> None:
    with pytest.raises(AgentGuardValidationError):
        guard.get_by_id("")
    with pytest.raises(AgentGuardValidationError):
        guard.get_by_id(123)  # type: ignore[arg-type]


def test_invalid_input_never_creates_the_database(tmp_path: Path) -> None:
    path = tmp_path / "never.db"
    guard = AgentGuard(path)  # database is created eagerly
    with pytest.raises(InvalidKeyError):
        guard.execute_once("", "act", lambda: 1)
    with pytest.raises(InvalidActionError):
        guard.execute_once("k", "", lambda: 1)
    assert guard.list_actions(limit=10) == []
