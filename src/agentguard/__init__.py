"""AgentGuard — idempotency and duplicate action protection for AI agents.

Block before executing. Do not merely log duplicate actions after they happen.

Quick start::

    from agentguard import AgentGuard

    guard = AgentGuard(database_path="./agentguard.db")

    @guard.once(key="customer_123_welcome_email", action="send_welcome_email")
    def send_welcome_email():
        return email_provider.send(to="customer@example.com", subject="Welcome")

    send_welcome_email()   # executes and records the result
    send_welcome_email()   # does not execute; returns the stored result

See ``README.md`` and ``docs/`` for the full reliability contract.
"""

from __future__ import annotations

from .exceptions import (
    ActionInProgressError,
    ActionNotInProgressError,
    ActionPreviouslyFailedError,
    ActionStateUnknownError,
    AgentGuardError,
    AgentGuardValidationError,
    AsyncNotSupportedError,
    DuplicateActionError,
    IdempotencyError,
    InvalidActionError,
    InvalidConfigError,
    InvalidFingerprintError,
    InvalidKeyError,
    InvalidNamespaceError,
    PayloadMismatchError,
    ReconciliationError,
    RecordNotFoundError,
    ResultNotSerializableError,
    StorageError,
    UnsupportedPayloadError,
)
from .guard import AgentGuard
from .models import ActionRecord, ActionState, DuplicatePolicy

__version__ = "0.1.0"

__all__ = [
    "ActionInProgressError",
    "ActionNotInProgressError",
    "ActionPreviouslyFailedError",
    "ActionRecord",
    "ActionState",
    "ActionStateUnknownError",
    "AgentGuard",
    "AgentGuardError",
    "AgentGuardValidationError",
    "AsyncNotSupportedError",
    "DuplicateActionError",
    "DuplicatePolicy",
    "IdempotencyError",
    "InvalidActionError",
    "InvalidConfigError",
    "InvalidFingerprintError",
    "InvalidKeyError",
    "InvalidNamespaceError",
    "PayloadMismatchError",
    "ReconciliationError",
    "RecordNotFoundError",
    "ResultNotSerializableError",
    "StorageError",
    "UnsupportedPayloadError",
    "__version__",
]
