"""Exception types raised by AgentGuard.

Every error raised by this library derives from :class:`AgentGuardError`, so callers
can catch the whole family with a single ``except``. The idempotency errors carry the
:class:`~agentguard.models.ActionRecord` that caused the block, which lets an
application inspect state without a second database round trip.

Exception messages never include payload contents. They include the action name,
namespace, idempotency key, record id, and state, because those are the identifiers a
developer needs to diagnose the block. Do not put secrets in idempotency keys.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .models import ActionRecord

_MAX_KEY_IN_MESSAGE = 80


class AgentGuardError(Exception):
    """Base class for every error raised by AgentGuard."""


class AgentGuardValidationError(AgentGuardError, ValueError):
    """Raised when a caller supplies an invalid argument or configuration value."""


class InvalidKeyError(AgentGuardValidationError):
    """The idempotency key is empty, too long, or contains control characters."""


class InvalidActionError(AgentGuardValidationError):
    """The action name is empty, too long, or contains unsupported characters."""


class InvalidNamespaceError(AgentGuardValidationError):
    """The namespace is empty, too long, or contains unsupported characters."""


class InvalidFingerprintError(AgentGuardValidationError):
    """Explicit fingerprint material is not a non-empty string."""


class InvalidConfigError(AgentGuardValidationError):
    """A configuration value is out of range or inconsistent."""


class UnsupportedPayloadError(AgentGuardError, TypeError):
    """The payload cannot be encoded deterministically for fingerprinting.

    This is raised *before* an action is claimed, so nothing is executed and no
    record is created. Pass ``payload=`` with JSON-safe data, or ``fingerprint=``
    with a stable string, to describe the logical input explicitly.
    """


class ResultNotSerializableError(UnsupportedPayloadError):
    """A successful return value could not be stored as JSON.

    The action is still recorded as ``SUCCEEDED``; only the cached result is lost.
    The action is never re-executed because of this error.
    """


class AsyncNotSupportedError(AgentGuardError, TypeError):
    """An async function or awaitable result was passed to the synchronous API."""


class StorageError(AgentGuardError):
    """The SQLite store could not be opened, read, or written."""


class RecordNotFoundError(AgentGuardError):
    """No action record matches the requested identity or record id."""


class ActionNotInProgressError(AgentGuardError):
    """A heartbeat was requested for a record that is not currently running."""


class IdempotencyError(AgentGuardError):
    """Base class for errors caused by an already-claimed action identity."""

    def __init__(self, message: str, *, record: ActionRecord | None = None) -> None:
        super().__init__(message)
        self.record = record


class DuplicateActionError(IdempotencyError):
    """The action already ran successfully and no cached result can be returned."""


class ActionInProgressError(DuplicateActionError):
    """Another caller currently holds the claim for this action identity."""


class ActionPreviouslyFailedError(DuplicateActionError):
    """The action previously failed and automatic retries are disabled."""


class ActionStateUnknownError(DuplicateActionError):
    """The action outcome is unknown and must be reconciled explicitly."""


class PayloadMismatchError(IdempotencyError):
    """The idempotency key was reused with a different payload fingerprint."""


class ReconciliationError(AgentGuardError):
    """A requested reconciliation is not a legal transition for the record."""


def describe_record(record: ActionRecord) -> str:
    """Build a short, payload-free description of a record for error messages."""
    key = record.idempotency_key
    if len(key) > _MAX_KEY_IN_MESSAGE:
        key = key[: _MAX_KEY_IN_MESSAGE - 3] + "..."
    return (
        f"action={record.action!r} key={key!r} namespace={record.namespace!r} "
        f"record_id={record.id} state={record.state.value}"
    )
