"""The idempotency engine: claim, execute, record, and block duplicates.

The engine is deliberately small. All durability lives in
:mod:`agentguard.storage`; all argument validation lives in
:mod:`agentguard.guard`; this module owns the execution protocol and the
translation of claim outcomes into typed exceptions.
"""

from __future__ import annotations

import inspect
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from .exceptions import (
    ActionInProgressError,
    ActionPreviouslyFailedError,
    ActionStateUnknownError,
    AsyncNotSupportedError,
    DuplicateActionError,
    PayloadMismatchError,
    StorageError,
    describe_record,
)
from .models import ActionState, DuplicatePolicy
from .serialization import ResultNotSerializableError, dumps_result
from .storage import ClaimOutcome, ClaimReason

if TYPE_CHECKING:
    from .config import GuardConfig
    from .storage import SQLiteStorage

logger = logging.getLogger("agentguard")


class _Unset:
    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return "UNSET"


UNSET = _Unset()
"""Sentinel meaning "the caller did not supply this argument"."""


def close_awaitable(value: Any) -> None:
    """Close an un-awaited coroutine so Python does not emit a warning."""
    close = getattr(value, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            logger.debug("failed to close an unsupported awaitable result", exc_info=True)


class IdempotencyEngine:
    """Runs callbacks behind an atomic, persistent claim."""

    def __init__(self, storage: SQLiteStorage, config: GuardConfig) -> None:
        self._storage = storage
        self._config = config

    def execute(
        self,
        *,
        key: str,
        action: str,
        namespace: str,
        fingerprint_hash: str,
        callback: Callable[[], Any],
        retry_failed: bool = False,
    ) -> Any:
        """Claim ``(namespace, action, key)`` and run ``callback`` at most once.

        Returns the callback's return value on a fresh execution, or the cached
        result for a duplicate successful call (subject to the configured policy).

        Raises:
            PayloadMismatchError: the key was reused with different payload material.
            ActionInProgressError: another caller holds the claim.
            ActionPreviouslyFailedError: the action failed and ``retry_failed`` is off.
            ActionStateUnknownError: the outcome is unknown and must be reconciled.
            DuplicateActionError: the action succeeded but no result can be returned.
            AsyncNotSupportedError: an async callback or awaitable result was passed.
            StorageError: the claim or the outcome could not be persisted.
        """
        if inspect.iscoroutinefunction(callback):
            raise AsyncNotSupportedError(
                "async callbacks are not supported by agentguard 0.1. The callback was "
                "not claimed and did not run. Await the coroutine yourself and wrap the "
                "side effect in a synchronous function."
            )

        outcome = self._storage.claim(
            namespace=namespace,
            action=action,
            key=key,
            fingerprint=fingerprint_hash,
            stale_after_seconds=self._config.stale_after_seconds,
            retry_failed=retry_failed,
        )
        if not outcome.claimed:
            return self._handle_blocked(outcome)

        record = outcome.record
        if outcome.reason is ClaimReason.RETRY_CLAIMED:
            logger.info(
                "explicit retry started action=%s key=%s attempt=%d",
                action,
                key,
                record.attempt,
            )

        try:
            value = callback()
        except BaseException as exc:
            self._record_callback_error(record.id, exc)
            raise

        if inspect.isawaitable(value):
            close_awaitable(value)
            error = AsyncNotSupportedError(
                "the callback returned an awaitable instead of a value; agentguard 0.1 "
                "supports synchronous callbacks only. The awaitable was not executed. "
                "The action record is marked FAILED."
            )
            self._record_callback_error(record.id, error)
            raise error

        self._record_success(record.id, value)
        return value

    # ------------------------------------------------------------------ internals

    def _handle_blocked(self, outcome: ClaimOutcome) -> Any:
        record = outcome.record
        reason = outcome.reason
        context = describe_record(record)

        if reason is ClaimReason.PAYLOAD_MISMATCH:
            raise PayloadMismatchError(
                f"{context}: this idempotency key was already used with a different "
                "payload fingerprint. AgentGuard refuses to treat a different payload "
                "as the same action. Use a new key for a different logical operation, "
                "or reuse the original payload.",
                record=record,
            )

        if reason is ClaimReason.DUPLICATE_IN_PROGRESS:
            hint = ""
            if record.is_stale:
                hint = (
                    " The claim's lease has expired, which usually means the process "
                    "crashed after claiming. It will NOT be retried automatically. Call "
                    "guard.inspect_stale() and then guard.reconcile(..., "
                    "state=ActionState.UNKNOWN) once you know whether the side effect "
                    "happened."
                )
            raise ActionInProgressError(
                f"{context}: the action is currently IN_PROGRESS and another caller "
                f"holds the claim (lease expires {record.lease_expires_at}). It was not "
                f"executed again.{hint}",
                record=record,
            )

        if reason is ClaimReason.DUPLICATE_FAILED:
            detail = ""
            if record.error_type or record.error_message:
                detail = f" Last error: {record.error_type}: {record.error_message}."
            raise ActionPreviouslyFailedError(
                f"{context}: the action previously FAILED and AgentGuard does not retry "
                f"failed external side effects automatically.{detail} Inspect the record "
                "and pass retry_failed=True only if you are certain the side effect did "
                "not happen.",
                record=record,
            )

        if reason is ClaimReason.DUPLICATE_UNKNOWN:
            raise ActionStateUnknownError(
                f"{context}: the outcome is UNKNOWN. The external provider may have "
                "accepted the action even though the application never received "
                "confirmation. AgentGuard will not execute it again. Inspect the "
                "provider, then call guard.reconcile(...) with SUCCEEDED, FAILED, or "
                "UNKNOWN.",
                record=record,
            )

        if reason is ClaimReason.DUPLICATE_SUCCEEDED:
            if self._config.on_duplicate is DuplicatePolicy.RAISE:
                raise DuplicateActionError(
                    f"{context}: the action already SUCCEEDED and the guard is "
                    "configured to raise on duplicates. It was not executed again.",
                    record=record,
                )
            if record.result_available:
                logger.debug(
                    "returning cached result action=%s key=%s record_id=%s",
                    record.action,
                    record.idempotency_key,
                    record.id,
                )
                return record.result
            reason_text = record.result_error or "no result was stored"
            raise DuplicateActionError(
                f"{context}: the action already SUCCEEDED but no cached result is "
                f"available ({reason_text}). It was not executed again. Inspect the "
                "record or call guard.reconcile(...) to backfill a result.",
                record=record,
            )

        raise StorageError(  # pragma: no cover - exhaustive over ClaimReason
            f"unexpected claim outcome {reason!r} for record {record.id}"
        )

    def _record_success(self, record_id: str, value: Any) -> None:
        result_json: str | None = None
        result_error: str | None = None
        if not self._config.capture_results:
            result_error = "result_capture_disabled"
        else:
            try:
                encoded = dumps_result(value)
            except ResultNotSerializableError:
                result_error = "result_not_serializable"
                logger.debug(
                    "result for record %s is not JSON-serializable; action is still "
                    "SUCCEEDED and will not be re-run",
                    record_id,
                )
            else:
                if len(encoded.encode("utf-8")) > self._config.max_result_bytes:
                    result_error = "result_too_large"
                else:
                    result_json = encoded
        try:
            self._storage.complete_success(
                record_id, result_json=result_json, result_error=result_error
            )
        except StorageError:
            # The side effect happened but we could not record it. The record stays
            # IN_PROGRESS, becomes stale, and must be reconciled. Never re-run.
            logger.error(
                "action succeeded but its outcome could not be recorded for record %s; "
                "the record remains IN_PROGRESS and requires reconciliation",
                record_id,
            )
            raise

    def _record_callback_error(self, record_id: str, exc: BaseException) -> None:
        # Ordinary exceptions are recorded as FAILED (a human must decide whether a
        # retry is safe). Interrupts such as KeyboardInterrupt or SystemExit are
        # recorded as UNKNOWN because the callback may have been stopped midway.
        state = ActionState.FAILED if isinstance(exc, Exception) else ActionState.UNKNOWN
        try:
            self._storage.complete_failure(
                record_id,
                state=state,
                error_type=type(exc).__name__,
                error_message=str(exc),
            )
        except StorageError:
            logger.error(
                "could not record %s outcome for record %s; it remains IN_PROGRESS and "
                "requires reconciliation",
                state.value,
                record_id,
            )
