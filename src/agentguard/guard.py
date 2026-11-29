"""The public :class:`AgentGuard` facade.

Typical use::

    from agentguard import AgentGuard

    guard = AgentGuard(database_path="./agentguard.db")

    @guard.once(key="customer_123_welcome_email", action="send_welcome_email")
    def send_welcome_email():
        return email_provider.send(to="customer@example.com", subject="Welcome")

    send_welcome_email()   # executes
    send_welcome_email()   # blocked, returns the stored result

A guard instance holds no long-lived database connection, so it is safe to share
between threads. Separate processes coordinate through SQLite itself.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .config import (
    DEFAULT_BUSY_TIMEOUT_MS,
    DEFAULT_MAX_RESULT_BYTES,
    DEFAULT_STALE_AFTER_SECONDS,
    GuardConfig,
)
from .decorator import build_once_decorator
from .exceptions import (
    AgentGuardValidationError,
    InvalidConfigError,
    ReconciliationError,
    RecordNotFoundError,
    ResultNotSerializableError,
)
from .idempotency import UNSET, IdempotencyEngine
from .models import ActionRecord, ActionState, DuplicatePolicy
from .serialization import dumps_result, fingerprint_payload
from .storage import SQLiteStorage
from .validation import (
    validate_action,
    validate_fingerprint_material,
    validate_key,
    validate_namespace,
)

logger = logging.getLogger("agentguard")

_MAX_LIST_LIMIT = 1_000


class AgentGuard:
    """Idempotency and duplicate-action protection backed by SQLite.

    Args:
        database_path: Path to the SQLite database file. Relative paths are resolved
            against the current working directory. Created on first use.
        namespace: Default namespace used to isolate this application's actions.
        stale_after_seconds: Lease duration for an ``IN_PROGRESS`` claim. After it
            expires, :meth:`inspect_stale` reports the record. Staleness never
            triggers automatic execution.
        busy_timeout_ms: How long SQLite waits for a write lock.
        on_duplicate: ``"return_result"`` (default) returns a cached successful
            result; ``"raise"`` always raises
            :class:`~agentguard.exceptions.DuplicateActionError`.
        capture_results: Store successful return values as JSON when possible.
        max_result_bytes: Maximum size of a cached result.
        create_parent_dirs: Create the database's parent directory if needed.

    Raises:
        InvalidConfigError: A configuration value is invalid.
        StorageError: The database cannot be opened or initialized.
    """

    def __init__(
        self,
        database_path: str | Path,
        *,
        namespace: str = "default",
        stale_after_seconds: float = DEFAULT_STALE_AFTER_SECONDS,
        busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS,
        on_duplicate: DuplicatePolicy | str = DuplicatePolicy.RETURN_RESULT,
        capture_results: bool = True,
        max_result_bytes: int = DEFAULT_MAX_RESULT_BYTES,
        create_parent_dirs: bool = True,
    ) -> None:
        self._config = GuardConfig(
            database_path=Path(database_path) if isinstance(database_path, str) else database_path,
            namespace=namespace,
            stale_after_seconds=stale_after_seconds,
            busy_timeout_ms=busy_timeout_ms,
            on_duplicate=on_duplicate,  # type: ignore[arg-type]
            capture_results=capture_results,
            max_result_bytes=max_result_bytes,
            create_parent_dirs=create_parent_dirs,
        )
        self._storage = SQLiteStorage(self._config)
        self._storage.initialize()
        self._engine = IdempotencyEngine(self._storage, self._config)
        self._once = build_once_decorator(
            self._engine.execute, default_namespace=self._config.namespace
        )

    # ------------------------------------------------------------------ properties

    @property
    def config(self) -> GuardConfig:
        """The immutable configuration in use."""
        return self._config

    @property
    def database_path(self) -> Path:
        """Absolute path of the SQLite database file."""
        return self._config.database_path

    def __repr__(self) -> str:
        return (
            f"AgentGuard(database_path={str(self._config.database_path)!r}, "
            f"namespace={self._config.namespace!r})"
        )

    # ---------------------------------------------------------------- execution API

    def once(
        self,
        *,
        key: str | Callable[..., str],
        action: str,
        namespace: str | None = None,
        payload: Callable[..., Any] | Any | None = None,
        fingerprint: str | Callable[..., str] | None = None,
        retry_failed: bool = False,
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Decorate a synchronous function so it runs at most once per identity.

        See :func:`agentguard.decorator.build_once_decorator` for parameter details.
        """
        return self._once(
            key=key,
            action=action,
            namespace=namespace,
            payload=payload,
            fingerprint=fingerprint,
            retry_failed=retry_failed,
        )

    def execute_once(
        self,
        key: str,
        action: str,
        callback: Callable[[], Any],
        *,
        payload: Any = UNSET,
        fingerprint: str | None = None,
        namespace: str | None = None,
        retry_failed: bool = False,
    ) -> Any:
        """Run ``callback`` at most once for ``(namespace, action, key)``.

        Args:
            key: Stable idempotency key naming the logical operation.
            action: Action name; part of the uniqueness scope.
            callback: Zero-argument callable performing the side effect.
            payload: Optional JSON-safe description of the input. Hashed into the
                payload fingerprint so a reused key with different input raises
                :class:`~agentguard.exceptions.PayloadMismatchError`.
            fingerprint: Optional stable string used instead of ``payload``. It is
                hashed before storage.
            namespace: Overrides the guard's default namespace.
            retry_failed: Explicitly allow a new attempt for a ``FAILED`` record.

        Returns:
            The callback's return value, or the cached result of a previous
            successful call.
        """
        validate_key(key)
        validate_action(action)
        resolved_namespace = self._resolve_namespace(namespace)
        if not callable(callback):
            raise AgentGuardValidationError(
                f"callback must be callable, got {type(callback).__name__}"
            )
        if fingerprint is not None:
            fingerprint_hash = fingerprint_payload(validate_fingerprint_material(fingerprint))
        elif payload is not UNSET:
            fingerprint_hash = fingerprint_payload(payload)
        else:
            fingerprint_hash = fingerprint_payload(None)
        return self._engine.execute(
            key=key,
            action=action,
            namespace=resolved_namespace,
            fingerprint_hash=fingerprint_hash,
            callback=callback,
            retry_failed=retry_failed,
        )

    # ------------------------------------------------------------------ inspection

    def get(self, key: str, *, action: str, namespace: str | None = None) -> ActionRecord | None:
        """Return the record for an identity, or ``None`` if it was never claimed."""
        validate_key(key)
        validate_action(action)
        return self._storage.get(
            namespace=self._resolve_namespace(namespace), action=action, key=key
        )

    def get_by_id(self, record_id: str) -> ActionRecord | None:
        """Return the record with ``record_id``, or ``None``."""
        if not isinstance(record_id, str) or not record_id:
            raise AgentGuardValidationError("record_id must be a non-empty string")
        return self._storage.get_by_id(record_id)

    def list_actions(
        self,
        *,
        state: ActionState | str | None = None,
        action: str | None = None,
        namespace: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[ActionRecord]:
        """List records newest-first, optionally filtered."""
        resolved_state = self._coerce_state(state) if state is not None else None
        if action is not None:
            validate_action(action)
        self._validate_pagination(limit, offset)
        return self._storage.list_actions(
            namespace=self._resolve_namespace(namespace),
            action=action,
            state=resolved_state,
            limit=limit,
            offset=offset,
        )

    def inspect_stale(
        self,
        *,
        namespace: str | None = None,
        action: str | None = None,
        limit: int = 100,
    ) -> list[ActionRecord]:
        """Return ``IN_PROGRESS`` records whose lease has expired.

        A stale record usually means the process that claimed it crashed. It is
        *not* retried or reset by this call. Decide with
        :meth:`reconcile` whether the side effect happened.
        """
        if action is not None:
            validate_action(action)
        self._validate_pagination(limit, 0)
        return self._storage.list_stale(
            namespace=self._resolve_namespace(namespace), action=action, limit=limit
        )

    # ------------------------------------------------------------------ recovery

    def reconcile(
        self,
        record_id: str | None = None,
        *,
        key: str | None = None,
        action: str | None = None,
        namespace: str | None = None,
        state: ActionState | str,
        result: Any = UNSET,
        error_message: str | None = None,
        note: str | None = None,
    ) -> ActionRecord:
        """Record an explicit operator decision about an uncertain action.

        Reconciliation resolves uncertainty; it never reopens execution. Legal
        targets are ``SUCCEEDED``, ``FAILED``, and ``UNKNOWN``. A ``SUCCEEDED``
        record can only be reconciled onto itself to backfill a result.

        Args:
            record_id: The record to reconcile. Mutually exclusive with
                ``key``/``action``.
            key: Identity lookup alternative to ``record_id``.
            action: Required together with ``key``.
            namespace: Namespace for the key lookup.
            state: Target state (``ActionState`` or its string value).
            result: Optional result to store when the target is ``SUCCEEDED``.
            error_message: Optional error description for ``FAILED``/``UNKNOWN``.
            note: Optional human note stored in the record's reconciliation history.
        """
        target = self._coerce_state(state)
        if target is ActionState.IN_PROGRESS:
            raise ReconciliationError(
                "cannot reconcile to IN_PROGRESS; reconciliation only resolves records. "
                "Use retry_failed=True on execute_once() to start a new attempt for a "
                "FAILED record."
            )

        if record_id is not None:
            if key is not None or action is not None:
                raise AgentGuardValidationError("pass either record_id or key/action, not both")
            if not isinstance(record_id, str) or not record_id:
                raise AgentGuardValidationError("record_id must be a non-empty string")
            resolved_id = record_id
        else:
            if key is None or action is None:
                raise AgentGuardValidationError(
                    "reconcile requires record_id, or both key and action"
                )
            validate_key(key)
            validate_action(action)
            found = self._storage.get(
                namespace=self._resolve_namespace(namespace), action=action, key=key
            )
            if found is None:
                raise RecordNotFoundError(
                    f"no action record for action={action!r} key={key!r} in namespace "
                    f"{self._resolve_namespace(namespace)!r}"
                )
            resolved_id = found.id

        result_json: str | None = None
        if result is not UNSET:
            if target is not ActionState.SUCCEEDED:
                raise AgentGuardValidationError(
                    "result= can only be supplied when reconciling to SUCCEEDED"
                )
            try:
                result_json = dumps_result(result)
            except ResultNotSerializableError as exc:
                raise ResultNotSerializableError(
                    f"cannot store the reconciliation result: {exc}"
                ) from exc
            if len(result_json.encode("utf-8")) > self._config.max_result_bytes:
                raise ResultNotSerializableError("reconciliation result exceeds max_result_bytes")

        return self._storage.reconcile(
            resolved_id,
            new_state=target,
            result_json=result_json,
            error_message=error_message,
            note=note,
        )

    def heartbeat(self, key: str, *, action: str, namespace: str | None = None) -> ActionRecord:
        """Extend the lease of a long-running action.

        Call this from inside the callback (or from a watchdog) when the work may
        exceed ``stale_after_seconds``. Without a heartbeat, a slow but healthy
        action will appear stale and be reported by :meth:`inspect_stale`.
        """
        validate_key(key)
        validate_action(action)
        resolved_namespace = self._resolve_namespace(namespace)
        record = self._storage.get(namespace=resolved_namespace, action=action, key=key)
        if record is None:
            raise RecordNotFoundError(
                f"no action record for action={action!r} key={key!r} in namespace "
                f"{resolved_namespace!r}"
            )
        self._storage.heartbeat(record.id, stale_after_seconds=self._config.stale_after_seconds)
        updated = self._storage.get_by_id(record.id)
        if updated is None:  # pragma: no cover - row cannot disappear mid-call
            raise RecordNotFoundError(f"action record {record.id} does not exist")
        return updated

    # ------------------------------------------------------------------ internals

    def _resolve_namespace(self, namespace: str | None) -> str:
        if namespace is None:
            return self._config.namespace
        return validate_namespace(namespace)

    @staticmethod
    def _coerce_state(state: ActionState | str) -> ActionState:
        if isinstance(state, ActionState):
            return state
        if isinstance(state, str):
            try:
                return ActionState(state)
            except ValueError:
                pass
        allowed = ", ".join(repr(member.value) for member in ActionState)
        raise InvalidConfigError(f"state must be one of {allowed}, got {state!r}")

    @staticmethod
    def _validate_pagination(limit: int, offset: int) -> None:
        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or not 1 <= limit <= _MAX_LIST_LIMIT
        ):
            raise AgentGuardValidationError(
                f"limit must be an integer between 1 and {_MAX_LIST_LIMIT}"
            )
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise AgentGuardValidationError("offset must be a non-negative integer")
