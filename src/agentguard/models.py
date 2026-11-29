"""Domain models: action states, policies, timestamps, and stored records."""

from __future__ import annotations

import enum
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any


class ActionState(enum.StrEnum):
    """The four states a protected action can be in."""

    IN_PROGRESS = "IN_PROGRESS"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    UNKNOWN = "UNKNOWN"

    @property
    def is_terminal(self) -> bool:
        """True for states that must never be executed again automatically."""
        return self is not ActionState.IN_PROGRESS


class DuplicatePolicy(enum.StrEnum):
    """What a duplicate call to a ``SUCCEEDED`` action should do."""

    RETURN_RESULT = "return_result"
    """Return the cached result when one is stored (the default)."""

    RAISE = "raise"
    """Always raise :class:`~agentguard.exceptions.DuplicateActionError`."""


def utc_now() -> datetime:
    """Return the current time as a timezone-aware UTC datetime."""
    return datetime.now(UTC)


def format_timestamp(value: datetime) -> str:
    """Format a datetime as a fixed-width UTC ISO-8601 string.

    The fixed width (microseconds, ``Z`` suffix) means SQLite string comparison is
    chronological comparison, which keeps lease-expiry queries index-friendly.
    """
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def parse_timestamp(value: str) -> datetime:
    """Parse a timestamp written by :func:`format_timestamp` (or any ISO-8601)."""
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


@dataclass(frozen=True, slots=True)
class ActionRecord:
    """A persistent record of one logical action identity.

    Instances are immutable snapshots read from the database. ``result`` is the
    JSON-decoded cached return value, or ``None`` when no result was stored; use
    ``result_available`` to tell those two cases apart.
    """

    id: str
    namespace: str
    action: str
    idempotency_key: str
    fingerprint: str
    state: ActionState
    attempt: int
    created_at: datetime
    updated_at: datetime
    started_at: datetime | None = None
    completed_at: datetime | None = None
    lease_expires_at: datetime | None = None
    result: Any = None
    result_available: bool = False
    result_error: str | None = None
    error_type: str | None = None
    error_message: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    is_stale: bool = False

    def __repr__(self) -> str:
        """Payload-free representation, safe to include in logs."""
        key = self.idempotency_key
        if len(key) > 80:
            key = key[:77] + "..."
        return (
            f"ActionRecord(id={self.id!r}, namespace={self.namespace!r}, "
            f"action={self.action!r}, key={key!r}, "
            f"state={self.state.value!r}, attempt={self.attempt}, "
            f"result_available={self.result_available}, is_stale={self.is_stale})"
        )

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-friendly dictionary of the record."""
        return {
            "id": self.id,
            "namespace": self.namespace,
            "action": self.action,
            "idempotency_key": self.idempotency_key,
            "fingerprint": self.fingerprint,
            "state": self.state.value,
            "attempt": self.attempt,
            "created_at": format_timestamp(self.created_at),
            "updated_at": format_timestamp(self.updated_at),
            "started_at": format_timestamp(self.started_at) if self.started_at else None,
            "completed_at": format_timestamp(self.completed_at) if self.completed_at else None,
            "lease_expires_at": (
                format_timestamp(self.lease_expires_at) if self.lease_expires_at else None
            ),
            "result": self.result,
            "result_available": self.result_available,
            "result_error": self.result_error,
            "error_type": self.error_type,
            "error_message": self.error_message,
            "metadata": self.metadata,
            "is_stale": self.is_stale,
        }
