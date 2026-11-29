"""First execution, the decorator, the direct API, and basic inspection."""

from __future__ import annotations

from pathlib import Path

import pytest

from agentguard import (
    ActionState,
    AgentGuard,
    AsyncNotSupportedError,
    DuplicateActionError,
    InvalidKeyError,
)


def test_first_call_executes_and_records_success(guard: AgentGuard) -> None:
    calls: list[str] = []

    def callback() -> dict[str, str]:
        calls.append("called")
        return {"message_id": "m-1"}

    result = guard.execute_once("welcome:1", "send_welcome_email", callback)

    assert result == {"message_id": "m-1"}
    assert calls == ["called"]
    record = guard.get("welcome:1", action="send_welcome_email")
    assert record is not None
    assert record.state is ActionState.SUCCEEDED
    assert record.result == {"message_id": "m-1"}
    assert record.result_available is True
    assert record.attempt == 1
    assert record.error_type is None
    assert record.created_at.tzinfo is not None
    assert record.completed_at is not None
    assert record.lease_expires_at is None
    assert record.is_stale is False


def test_decorator_quick_start(guard: AgentGuard) -> None:
    calls: list[int] = []

    @guard.once(key="customer_123_welcome_email", action="send_welcome_email")
    def send_welcome_email() -> dict[str, bool]:
        calls.append(1)
        return {"ok": True}

    assert send_welcome_email() == {"ok": True}
    assert send_welcome_email() == {"ok": True}
    assert calls == [1]


def test_decorator_preserves_function_metadata(guard: AgentGuard) -> None:
    @guard.once(key="k", action="documented")
    def documented(value: int) -> int:
        """Docstring survives."""
        return value

    assert documented.__name__ == "documented"
    assert documented.__doc__ == "Docstring survives."
    assert documented(1) == 1


def test_decorator_with_callable_key(guard: AgentGuard) -> None:
    calls: list[int] = []

    @guard.once(key=lambda customer_id: f"welcome:{customer_id}", action="welcome")
    def send(customer_id: int) -> int:
        calls.append(customer_id)
        return customer_id

    assert send(1) == 1
    assert send(2) == 2
    assert send(1) == 1  # duplicate, not executed
    assert calls == [1, 2]
    assert guard.get("welcome:2", action="welcome") is not None


def test_callable_key_receives_all_arguments(guard: AgentGuard) -> None:
    calls: list[tuple[int, str]] = []

    @guard.once(
        key=lambda customer_id, email: f"welcome:{customer_id}",
        action="welcome",
    )
    def send(customer_id: int, email: str) -> str:
        calls.append((customer_id, email))
        return email

    assert send(1, "a@example.com") == "a@example.com"
    assert send(1, "a@example.com") == "a@example.com"
    assert calls == [(1, "a@example.com")]


def test_decorator_normalizes_positional_and_keyword_calls(guard: AgentGuard) -> None:
    calls: list[str] = []

    @guard.once(key="normalized", action="send")
    def send(to: str, subject: str = "Welcome") -> str:
        calls.append(to)
        return f"{to}:{subject}"

    assert send("a@example.com") == "a@example.com:Welcome"
    # Same logical input, different call style: must be treated as a duplicate.
    assert send(to="a@example.com") == "a@example.com:Welcome"
    assert send("a@example.com", subject="Welcome") == "a@example.com:Welcome"
    assert calls == ["a@example.com"]


def test_decorator_works_on_methods(guard: AgentGuard) -> None:
    class Notifier:
        def __init__(self) -> None:
            self.calls: list[str] = []

        @guard.once(key="notify:1", action="notify")
        def notify(self, message: str = "hi") -> str:
            self.calls.append(message)
            return "sent"

    notifier = Notifier()
    assert notifier.notify() == "sent"
    assert notifier.notify(message="hi") == "sent"
    assert notifier.calls == ["hi"]


def test_decorator_with_explicit_fingerprint(guard: AgentGuard) -> None:
    calls: list[int] = []

    @guard.once(key="fp", action="fingerprinted", fingerprint="logical-input-v1")
    def work(ignored: object) -> int:
        calls.append(1)
        return len(calls)

    assert work(object()) == 1
    assert work(object()) == 1  # same fingerprint despite different objects
    assert calls == [1]


def test_direct_api_with_payload(guard: AgentGuard) -> None:
    result = guard.execute_once(
        "invoice_123",
        "create_invoice",
        lambda: {"id": "inv_123"},
        payload={"customer_id": 123, "amount_cents": 4200},
    )
    assert result == {"id": "inv_123"}
    record = guard.get("invoice_123", action="create_invoice")
    assert record is not None
    assert record.state is ActionState.SUCCEEDED


def test_namespaces_are_isolated(guard: AgentGuard) -> None:
    calls: list[str] = []

    def callback(label: str):
        def inner() -> str:
            calls.append(label)
            return label

        return inner

    assert guard.execute_once("shared-key", "charge", callback("default")) == "default"
    assert (
        guard.execute_once("shared-key", "charge", callback("other"), namespace="other") == "other"
    )
    assert calls == ["default", "other"]


def test_same_key_different_actions_are_independent(guard: AgentGuard) -> None:
    calls: list[str] = []

    guard.execute_once("k", "send_email", lambda: calls.append("email") or "email")
    guard.execute_once("k", "create_ticket", lambda: calls.append("ticket") or "ticket")

    assert calls == ["email", "ticket"]


def test_independent_keys_execute_independently(guard: AgentGuard) -> None:
    calls: list[str] = []

    for index in range(5):
        guard.execute_once(f"key-{index}", "work", lambda i=index: calls.append(f"k{i}") or i)

    assert calls == ["k0", "k1", "k2", "k3", "k4"]
    assert len(guard.list_actions(limit=100)) == 5


def test_none_result_is_cached_and_returned(guard: AgentGuard) -> None:
    calls: list[int] = []

    def callback() -> None:
        calls.append(1)

    assert guard.execute_once("none", "noop", callback) is None
    assert guard.execute_once("none", "noop", callback) is None
    assert calls == [1]
    record = guard.get("none", action="noop")
    assert record is not None
    assert record.result_available is True
    assert record.result is None


def test_capture_results_disabled(db_path: Path) -> None:
    guard = AgentGuard(db_path, capture_results=False)
    calls: list[int] = []

    assert guard.execute_once("k", "act", lambda: calls.append(1) or "value") == "value"
    with pytest.raises(DuplicateActionError) as info:
        guard.execute_once("k", "act", lambda: calls.append(2) or "other")
    assert calls == [1]
    assert info.value.record is not None
    assert info.value.record.result_error == "result_capture_disabled"


def test_get_returns_none_for_unclaimed_identity(guard: AgentGuard) -> None:
    assert guard.get("never-used", action="nothing") is None
    assert guard.get_by_id("does-not-exist") is None


def test_get_by_id(guard: AgentGuard) -> None:
    guard.execute_once("k", "act", lambda: "value")
    record = guard.get("k", action="act")
    assert record is not None
    assert guard.get_by_id(record.id) == record


def test_list_actions_filters(guard: AgentGuard) -> None:
    guard.execute_once("a1", "alpha", lambda: 1)
    guard.execute_once("a2", "alpha", lambda: 2)
    guard.execute_once("b1", "beta", lambda: 3)
    guard.execute_once("n1", "alpha", lambda: 4, namespace="other")

    assert len(guard.list_actions(action="alpha")) == 2
    assert len(guard.list_actions(action="beta")) == 1
    assert len(guard.list_actions(namespace="other")) == 1
    assert len(guard.list_actions(state=ActionState.SUCCEEDED)) == 3
    assert guard.list_actions(state=ActionState.UNKNOWN) == []


def test_list_actions_pagination(guard: AgentGuard) -> None:
    for index in range(5):
        guard.execute_once(f"k{index}", "act", lambda i=index: i)

    first_page = guard.list_actions(limit=2, offset=0)
    second_page = guard.list_actions(limit=2, offset=2)
    third_page = guard.list_actions(limit=2, offset=4)

    assert len(first_page) == 2
    assert len(second_page) == 2
    assert len(third_page) == 1
    keys = {record.idempotency_key for record in first_page + second_page + third_page}
    assert keys == {f"k{index}" for index in range(5)}


def test_invalid_key_rejected_before_any_record(guard: AgentGuard) -> None:
    with pytest.raises(InvalidKeyError):
        guard.execute_once("", "act", lambda: 1)
    with pytest.raises(InvalidKeyError):
        guard.execute_once(" padded ", "act", lambda: 1)
    assert guard.list_actions(limit=10) == []


def test_async_function_is_rejected_at_decoration_time(guard: AgentGuard) -> None:
    async def work() -> int:
        return 1

    with pytest.raises(AsyncNotSupportedError):
        guard.once(key="async", action="async_action")(work)
    assert guard.get("async", action="async_action") is None


def test_awaitable_return_value_is_rejected_and_not_recorded_as_success(
    guard: AgentGuard,
) -> None:
    async def work() -> int:
        return 1

    def callback():
        return work()

    with pytest.raises(AsyncNotSupportedError):
        guard.execute_once("awaitable", "async_action", callback)

    record = guard.get("awaitable", action="async_action")
    assert record is not None
    assert record.state is ActionState.FAILED
    assert record.error_type == "AsyncNotSupportedError"


def test_callback_receives_no_arguments_through_direct_api(guard: AgentGuard) -> None:
    calls: list[int] = []

    def callback() -> int:
        calls.append(1)
        return 7

    assert guard.execute_once("k", "act", callback) == 7
    assert calls == [1]
