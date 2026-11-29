"""Payload fingerprint protection: a key may not silently change meaning."""

from __future__ import annotations

import pytest

from agentguard import (
    ActionState,
    AgentGuard,
    InvalidFingerprintError,
    PayloadMismatchError,
    UnsupportedPayloadError,
)


def test_same_key_different_arguments_is_rejected(guard: AgentGuard) -> None:
    calls: list[str] = []

    @guard.once(key="welcome:1", action="send_welcome_email")
    def send(to: str) -> str:
        calls.append(to)
        return to

    assert send("first@example.com") == "first@example.com"
    with pytest.raises(PayloadMismatchError) as info:
        send("second@example.com")

    assert calls == ["first@example.com"]
    assert info.value.record is not None
    assert info.value.record.state is ActionState.SUCCEEDED
    assert "different payload fingerprint" in str(info.value)


def test_same_key_different_direct_payload_is_rejected(guard: AgentGuard) -> None:
    guard.execute_once("invoice", "create", lambda: "first", payload={"amount": 10})
    with pytest.raises(PayloadMismatchError):
        guard.execute_once("invoice", "create", lambda: "second", payload={"amount": 20})
    record = guard.get("invoice", action="create")
    assert record is not None
    assert record.result == "first"


def test_dict_ordering_does_not_affect_fingerprint(guard: AgentGuard) -> None:
    guard.execute_once(
        "k", "act", lambda: "first", payload={"a": 1, "b": 2, "nested": {"x": 1, "y": 2}}
    )
    assert (
        guard.execute_once(
            "k", "act", lambda: "second", payload={"nested": {"y": 2, "x": 1}, "b": 2, "a": 1}
        )
        == "first"
    )


def test_payload_type_matters(guard: AgentGuard) -> None:
    guard.execute_once("k", "act", lambda: "int", payload={"value": 1})
    with pytest.raises(PayloadMismatchError):
        guard.execute_once("k", "act", lambda: "str", payload={"value": "1"})
    with pytest.raises(PayloadMismatchError):
        guard.execute_once("k", "act", lambda: "bool", payload={"value": True})


def test_mismatch_is_checked_before_failed_state(guard: AgentGuard) -> None:
    def boom() -> None:
        raise ValueError("provider down")

    with pytest.raises(ValueError):
        guard.execute_once("k", "act", boom, payload={"v": 1})

    # A different payload is a mismatch, not merely a previous failure.
    with pytest.raises(PayloadMismatchError):
        guard.execute_once("k", "act", lambda: "ok", payload={"v": 2})

    # The original payload still reports the failure.
    from agentguard import ActionPreviouslyFailedError

    with pytest.raises(ActionPreviouslyFailedError):
        guard.execute_once("k", "act", lambda: "ok", payload={"v": 1})


def test_unsupported_payload_is_rejected_before_claiming(guard: AgentGuard) -> None:
    class Opaque:
        pass

    calls: list[int] = []
    with pytest.raises(UnsupportedPayloadError) as info:
        guard.execute_once(
            "k", "act", lambda: calls.append(1) or "x", payload={"connection": Opaque()}
        )
    assert calls == []
    assert "payload['connection']" in str(info.value)
    assert "Opaque" in str(info.value)
    assert guard.get("k", action="act") is None


def test_explicit_fingerprint_overrides_arguments(guard: AgentGuard) -> None:
    guard.execute_once("k", "act", lambda: "first", fingerprint="logical-v1")
    assert guard.execute_once("k", "act", lambda: "second", fingerprint="logical-v1") == "first"
    with pytest.raises(PayloadMismatchError):
        guard.execute_once("k", "act", lambda: "third", fingerprint="logical-v2")


def test_invalid_fingerprint_material_rejected(guard: AgentGuard) -> None:
    with pytest.raises(InvalidFingerprintError):
        guard.execute_once("k", "act", lambda: 1, fingerprint="")
    with pytest.raises(InvalidFingerprintError):
        guard.execute_once("k", "act", lambda: 1, fingerprint=123)  # type: ignore[arg-type]


def test_fingerprint_changes_when_defaults_change(guard: AgentGuard) -> None:
    @guard.once(key="k", action="act")
    def send(subject: str = "one") -> str:
        return subject

    assert send() == "one"
    with pytest.raises(PayloadMismatchError):
        send(subject="two")
    assert send(subject="one") == "one"


def test_fingerprint_is_not_stored_in_plaintext(guard: AgentGuard) -> None:
    guard.execute_once("k", "act", lambda: "x", payload={"card": "4111111111111111"})
    record = guard.get("k", action="act")
    assert record is not None
    assert len(record.fingerprint) == 64
    assert "4111111111111111" not in record.fingerprint
