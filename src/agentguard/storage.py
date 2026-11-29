"""SQLite persistence: schema, atomic claims, compare-and-set transitions.

Design notes
------------
* One short-lived connection per operation. SQLite connections are cheap, and this
  makes the storage object safe to share between threads without shared cursors.
* Every write uses ``BEGIN IMMEDIATE``. SQLite grants a single RESERVED lock, so the
  read-then-insert inside :meth:`SQLiteStorage.claim` is atomic with respect to other
  writers, including writers in other processes.
* The ``UNIQUE (namespace, action, idempotency_key)`` constraint is the final
  backstop: even if a future code path forgot ``BEGIN IMMEDIATE``, two records for
  the same identity cannot exist.
* The claim transaction commits *before* the callback runs. Long external calls must
  never hold the database write lock.
* No SQL string ever interpolates caller data. Only fixed column names and integer
  pragma values are interpolated.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .exceptions import (
    ActionNotInProgressError,
    ReconciliationError,
    RecordNotFoundError,
    StorageError,
)
from .models import (
    ActionRecord,
    ActionState,
    format_timestamp,
    parse_timestamp,
    utc_now,
)
from .serialization import loads_result

if TYPE_CHECKING:
    from .config import GuardConfig

logger = logging.getLogger("agentguard")

SCHEMA_VERSION = 1
_MAX_ERROR_MESSAGE = 2_000
_MAX_ERROR_TYPE = 200
_MAX_RESULT_ERROR = 200
_MAX_RECONCILIATION_HISTORY = 10

_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS actions (
        id                TEXT PRIMARY KEY,
        namespace         TEXT NOT NULL,
        action            TEXT NOT NULL,
        idempotency_key   TEXT NOT NULL,
        fingerprint       TEXT NOT NULL,
        state             TEXT NOT NULL
                          CHECK (state IN ('IN_PROGRESS', 'SUCCEEDED', 'FAILED', 'UNKNOWN')),
        attempt           INTEGER NOT NULL DEFAULT 1,
        created_at        TEXT NOT NULL,
        updated_at        TEXT NOT NULL,
        started_at        TEXT,
        completed_at      TEXT,
        lease_expires_at  TEXT,
        result_json       TEXT,
        result_error      TEXT,
        error_type        TEXT,
        error_message     TEXT,
        metadata_json     TEXT,
        UNIQUE (namespace, action, idempotency_key)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_actions_state_updated ON actions (state, updated_at)",
    "CREATE INDEX IF NOT EXISTS idx_actions_namespace_key ON actions (namespace, idempotency_key)",
    "CREATE INDEX IF NOT EXISTS idx_actions_lease ON actions (state, lease_expires_at)",
    "CREATE INDEX IF NOT EXISTS idx_actions_action ON actions (namespace, action, updated_at)",
)

_SELECT_BY_KEY = "SELECT * FROM actions WHERE namespace = ? AND action = ? AND idempotency_key = ?"
_SELECT_BY_ID = "SELECT * FROM actions WHERE id = ?"

_INSERT = """
    INSERT INTO actions (
        id, namespace, action, idempotency_key, fingerprint, state, attempt,
        created_at, updated_at, started_at, lease_expires_at, metadata_json
    ) VALUES (?, ?, ?, ?, ?, 'IN_PROGRESS', 1, ?, ?, ?, ?, ?)
"""

_RETRY_UPDATE = """
    UPDATE actions
       SET state = 'IN_PROGRESS',
           attempt = attempt + 1,
           started_at = ?,
           updated_at = ?,
           lease_expires_at = ?,
           completed_at = NULL
     WHERE id = ? AND state = 'FAILED'
"""

_COMPLETE_SUCCESS = """
    UPDATE actions
       SET state = 'SUCCEEDED',
           result_json = ?,
           result_error = ?,
           completed_at = ?,
           updated_at = ?,
           lease_expires_at = NULL,
           error_type = NULL,
           error_message = NULL
     WHERE id = ? AND state IN ('IN_PROGRESS', 'UNKNOWN')
"""

_COMPLETE_FAILURE = """
    UPDATE actions
       SET state = ?,
           error_type = ?,
           error_message = ?,
           completed_at = ?,
           updated_at = ?,
           lease_expires_at = NULL
     WHERE id = ? AND state IN ('IN_PROGRESS', 'UNKNOWN')
"""

_HEARTBEAT = """
    UPDATE actions
       SET lease_expires_at = ?, updated_at = ?
     WHERE id = ? AND state = 'IN_PROGRESS'
"""

_RECONCILABLE_FROM: dict[ActionState, frozenset[ActionState]] = {
    ActionState.IN_PROGRESS: frozenset(
        {ActionState.SUCCEEDED, ActionState.FAILED, ActionState.UNKNOWN}
    ),
    ActionState.FAILED: frozenset({ActionState.SUCCEEDED, ActionState.UNKNOWN}),
    ActionState.UNKNOWN: frozenset({ActionState.SUCCEEDED, ActionState.FAILED}),
    # SUCCEEDED is terminal for execution; it may only be reconciled onto itself to
    # backfill a result that could not be stored at completion time.
    ActionState.SUCCEEDED: frozenset({ActionState.SUCCEEDED}),
}


class ClaimReason(StrEnum):
    """Why :meth:`SQLiteStorage.claim` returned what it returned."""

    CLAIMED = "claimed"
    RETRY_CLAIMED = "retry_claimed"
    DUPLICATE_SUCCEEDED = "duplicate_succeeded"
    DUPLICATE_IN_PROGRESS = "duplicate_in_progress"
    DUPLICATE_FAILED = "duplicate_failed"
    DUPLICATE_UNKNOWN = "duplicate_unknown"
    PAYLOAD_MISMATCH = "payload_mismatch"


@dataclass(frozen=True, slots=True)
class ClaimOutcome:
    """Result of an atomic claim attempt."""

    claimed: bool
    record: ActionRecord
    reason: ClaimReason


class _ClaimRace(Exception):
    """Internal signal: a concurrent writer won the insert race."""


def _reason_for(state: ActionState) -> ClaimReason:
    return {
        ActionState.SUCCEEDED: ClaimReason.DUPLICATE_SUCCEEDED,
        ActionState.IN_PROGRESS: ClaimReason.DUPLICATE_IN_PROGRESS,
        ActionState.FAILED: ClaimReason.DUPLICATE_FAILED,
        ActionState.UNKNOWN: ClaimReason.DUPLICATE_UNKNOWN,
    }[state]


def _sqlite_detail(exc: sqlite3.Error) -> str:
    """Render a SQLite error without SQL text or bound parameter values."""
    return f"{type(exc).__name__}: {exc}"


def _truncate(value: str | None, limit: int) -> str | None:
    if value is None:
        return None
    return value if len(value) <= limit else value[:limit]


class SQLiteStorage:
    """Persistent action store backed by a single SQLite database file."""

    def __init__(self, config: GuardConfig) -> None:
        self._config = config
        self._path = config.database_path
        self._ready = False
        self._init_lock = threading.Lock()

    @property
    def database_path(self) -> Path:
        """Absolute path of the SQLite database file."""
        return self._path

    # ------------------------------------------------------------------ lifecycle

    def initialize(self) -> None:
        """Create the database file and schema if needed. Safe to call repeatedly.

        Raises:
            StorageError: if the file cannot be opened, the schema version is newer
                than this library supports, or the schema cannot be created.
        """
        if self._ready:
            return
        with self._init_lock:
            if self._ready:
                return
            if self._config.create_parent_dirs:
                try:
                    self._path.parent.mkdir(parents=True, exist_ok=True)
                except OSError as exc:
                    raise StorageError(
                        f"cannot create directory for AgentGuard database "
                        f"at {self._path}: {exc.strerror or exc}"
                    ) from exc
            existed = self._path.exists()
            conn = self._connect()
            try:
                self._enable_wal(conn)
                conn.execute("BEGIN IMMEDIATE")
                try:
                    version = conn.execute("PRAGMA user_version").fetchone()[0]
                    if version > SCHEMA_VERSION:
                        raise StorageError(
                            f"AgentGuard database at {self._path} uses schema version "
                            f"{version}, but this version of agentguard supports at most "
                            f"{SCHEMA_VERSION}. Upgrade agentguard."
                        )
                    if version < SCHEMA_VERSION:
                        for statement in _SCHEMA_STATEMENTS:
                            conn.execute(statement)
                        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
                    conn.execute("COMMIT")
                except BaseException:
                    _safe_rollback(conn)
                    raise
            except StorageError:
                raise
            except sqlite3.Error as exc:
                raise StorageError(
                    f"cannot initialize AgentGuard database at {self._path}: {_sqlite_detail(exc)}"
                ) from exc
            finally:
                conn.close()

            if os.name == "posix" and not existed:
                # The database may hold identifiers and error messages. Keep it
                # private to the creating user by default.
                try:
                    os.chmod(self._path, 0o600)
                except OSError:  # pragma: no cover - unusual filesystem
                    logger.debug("could not restrict permissions on %s", self._path)
            self._ready = True

    def _connect(self) -> sqlite3.Connection:
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(
                str(self._path),
                timeout=self._config.busy_timeout_ms / 1000,
                isolation_level=None,
            )
            conn.row_factory = sqlite3.Row
            conn.execute(f"PRAGMA busy_timeout = {int(self._config.busy_timeout_ms)}")
            # FULL makes a committed claim durable across power loss. Without that,
            # a claim could vanish and allow a duplicate after a crash.
            conn.execute("PRAGMA synchronous = FULL")
            conn.execute("PRAGMA foreign_keys = ON")
        except sqlite3.Error as exc:
            if conn is not None:
                conn.close()
            raise StorageError(
                f"cannot open AgentGuard database at {self._path}: {_sqlite_detail(exc)}"
            ) from exc
        return conn

    def _enable_wal(self, conn: sqlite3.Connection) -> None:
        """Switch the database to WAL once, retrying on transient lock contention.

        ``PRAGMA journal_mode`` is a persistent database property, so it only needs
        to be set at initialization. It cannot run inside a transaction, and SQLite
        returns ``database is locked`` immediately instead of honoring the busy
        timeout, hence the explicit retry loop.
        """
        deadline = time.monotonic() + 5.0
        last_error: str | None = None
        while True:
            try:
                mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
                if mode == "wal":
                    return
                result = str(conn.execute("PRAGMA journal_mode = WAL").fetchone()[0]).lower()
                if result == "wal":
                    return
                last_error = f"journal mode remained {result!r}"
            except sqlite3.OperationalError as exc:
                message = str(exc).lower()
                if "locked" not in message and "busy" not in message:
                    raise
                last_error = _sqlite_detail(exc)
            if time.monotonic() >= deadline:
                raise StorageError(
                    f"could not enable WAL journal mode at {self._path}: {last_error}"
                )
            time.sleep(0.02)

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        """Run a write transaction with an immediate write lock."""
        self.initialize()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                _safe_rollback(conn)
                raise
            try:
                conn.execute("COMMIT")
            except sqlite3.Error:
                _safe_rollback(conn)
                raise
        except sqlite3.Error as exc:
            raise StorageError(
                f"AgentGuard database operation failed at {self._path}: {_sqlite_detail(exc)}"
            ) from exc
        finally:
            conn.close()

    @contextmanager
    def _reader(self) -> Iterator[sqlite3.Connection]:
        """Open a read-only connection. No explicit transaction is needed."""
        self.initialize()
        conn = self._connect()
        try:
            yield conn
        except sqlite3.Error as exc:
            raise StorageError(
                f"AgentGuard database read failed at {self._path}: {_sqlite_detail(exc)}"
            ) from exc
        finally:
            conn.close()

    # ---------------------------------------------------------------------- claim

    def claim(
        self,
        *,
        namespace: str,
        action: str,
        key: str,
        fingerprint: str,
        stale_after_seconds: float,
        retry_failed: bool,
    ) -> ClaimOutcome:
        """Atomically claim an action identity or report the existing record.

        The returned record is always the current persisted record. ``claimed`` is
        true only when the caller now owns execution (a fresh claim or an explicit
        retry of a ``FAILED`` record).
        """
        for attempt in range(2):
            try:
                return self._claim_once(
                    namespace=namespace,
                    action=action,
                    key=key,
                    fingerprint=fingerprint,
                    stale_after_seconds=stale_after_seconds,
                    retry_failed=retry_failed,
                )
            except _ClaimRace:
                logger.debug(
                    "claim race detected for action=%s key=%s (attempt %d)",
                    action,
                    key,
                    attempt + 1,
                )
        raise StorageError(
            "could not claim the action because of a repeated uniqueness conflict; "
            "the database may be modified by another tool"
        )

    def _claim_once(
        self,
        *,
        namespace: str,
        action: str,
        key: str,
        fingerprint: str,
        stale_after_seconds: float,
        retry_failed: bool,
    ) -> ClaimOutcome:
        now = utc_now()
        lease = now + timedelta(seconds=stale_after_seconds)
        with self._transaction() as conn:
            row = conn.execute(_SELECT_BY_KEY, (namespace, action, key)).fetchone()
            if row is None:
                record_id = uuid.uuid4().hex
                metadata = json.dumps({"created_by": "agentguard"}, separators=(",", ":"))
                try:
                    conn.execute(
                        _INSERT,
                        (
                            record_id,
                            namespace,
                            action,
                            key,
                            fingerprint,
                            format_timestamp(now),
                            format_timestamp(now),
                            format_timestamp(now),
                            format_timestamp(lease),
                            metadata,
                        ),
                    )
                except sqlite3.IntegrityError as exc:
                    raise _ClaimRace from exc
                inserted = conn.execute(_SELECT_BY_ID, (record_id,)).fetchone()
                if inserted is None:  # pragma: no cover - would indicate corruption
                    raise StorageError("inserted action record could not be read back")
                logger.debug("claimed action=%s key=%s record_id=%s", action, key, record_id)
                return ClaimOutcome(
                    claimed=True,
                    record=self._row_to_record(inserted, now),
                    reason=ClaimReason.CLAIMED,
                )

            existing = self._row_to_record(row, now)
            if existing.fingerprint != fingerprint:
                return ClaimOutcome(
                    claimed=False, record=existing, reason=ClaimReason.PAYLOAD_MISMATCH
                )

            if existing.state is ActionState.FAILED and retry_failed:
                cursor = conn.execute(
                    _RETRY_UPDATE,
                    (
                        format_timestamp(now),
                        format_timestamp(now),
                        format_timestamp(lease),
                        existing.id,
                    ),
                )
                if cursor.rowcount == 1:
                    updated = conn.execute(_SELECT_BY_ID, (existing.id,)).fetchone()
                    if updated is None:  # pragma: no cover
                        raise StorageError("retried action record could not be read back")
                    logger.debug(
                        "explicit retry claimed action=%s key=%s record_id=%s attempt=%d",
                        action,
                        key,
                        existing.id,
                        existing.attempt + 1,
                    )
                    return ClaimOutcome(
                        claimed=True,
                        record=self._row_to_record(updated, now),
                        reason=ClaimReason.RETRY_CLAIMED,
                    )
                # The record changed under us (for example an operator reconciled it).
                refreshed = conn.execute(_SELECT_BY_ID, (existing.id,)).fetchone()
                if refreshed is None:  # pragma: no cover
                    raise StorageError("action record disappeared during a retry")
                existing = self._row_to_record(refreshed, now)

            return ClaimOutcome(claimed=False, record=existing, reason=_reason_for(existing.state))

    # ------------------------------------------------------------------ outcomes

    def complete_success(
        self, record_id: str, *, result_json: str | None, result_error: str | None
    ) -> None:
        """Record a successful outcome.

        ``UNKNOWN`` is included as a source state because a concurrent
        reconciliation may have marked the record uncertain while the callback was
        still running; observing the callback return is stronger evidence than the
        reconciliation, so success wins.
        """
        now = utc_now()
        with self._transaction() as conn:
            cursor = conn.execute(
                _COMPLETE_SUCCESS,
                (
                    result_json,
                    _truncate(result_error, _MAX_RESULT_ERROR),
                    format_timestamp(now),
                    format_timestamp(now),
                    record_id,
                ),
            )
            if cursor.rowcount == 1:
                return
            row = conn.execute(_SELECT_BY_ID, (record_id,)).fetchone()
            if row is None:
                raise RecordNotFoundError(f"action record {record_id} does not exist")
            if row["state"] == ActionState.SUCCEEDED.value:
                return
            raise StorageError(
                f"cannot record success for record {record_id}: current state is {row['state']}"
            )

    def complete_failure(
        self,
        record_id: str,
        *,
        state: ActionState,
        error_type: str | None,
        error_message: str | None,
    ) -> None:
        """Record ``FAILED`` (ordinary exception) or ``UNKNOWN`` (interruption)."""
        if state not in (ActionState.FAILED, ActionState.UNKNOWN):
            raise ValueError("complete_failure only records FAILED or UNKNOWN")
        now = utc_now()
        completed_at = format_timestamp(now) if state is ActionState.FAILED else None
        with self._transaction() as conn:
            cursor = conn.execute(
                _COMPLETE_FAILURE,
                (
                    state.value,
                    _truncate(error_type, _MAX_ERROR_TYPE),
                    _truncate(error_message, _MAX_ERROR_MESSAGE),
                    completed_at,
                    format_timestamp(now),
                    record_id,
                ),
            )
            if cursor.rowcount == 1:
                return
            row = conn.execute(_SELECT_BY_ID, (record_id,)).fetchone()
            if row is None:
                raise RecordNotFoundError(f"action record {record_id} does not exist")
            if row["state"] == state.value or row["state"] == ActionState.SUCCEEDED.value:
                return
            raise StorageError(
                f"cannot record {state.value} for record {record_id}: "
                f"current state is {row['state']}"
            )

    def heartbeat(self, record_id: str, *, stale_after_seconds: float) -> None:
        """Extend the lease of a running action."""
        now = utc_now()
        lease = now + timedelta(seconds=stale_after_seconds)
        with self._transaction() as conn:
            cursor = conn.execute(
                _HEARTBEAT,
                (format_timestamp(lease), format_timestamp(now), record_id),
            )
            if cursor.rowcount == 1:
                return
            row = conn.execute(_SELECT_BY_ID, (record_id,)).fetchone()
            if row is None:
                raise RecordNotFoundError(f"action record {record_id} does not exist")
            raise ActionNotInProgressError(
                f"cannot heartbeat record {record_id}: current state is {row['state']}"
            )

    # ------------------------------------------------------------------ reconcile

    def reconcile(
        self,
        record_id: str,
        *,
        new_state: ActionState,
        result_json: str | None = None,
        error_type: str | None = None,
        error_message: str | None = None,
        note: str | None = None,
    ) -> ActionRecord:
        """Apply an explicit operator decision to a record.

        Legal transitions are defined by ``_RECONCILABLE_FROM``. ``IN_PROGRESS`` is
        never a target: reconciliation resolves uncertainty, it does not reopen
        execution.
        """
        if new_state is ActionState.IN_PROGRESS:
            raise ReconciliationError(
                "cannot reconcile a record to IN_PROGRESS; only retry_failed=True on a "
                "FAILED record starts a new attempt"
            )
        now = utc_now()
        with self._transaction() as conn:
            row = conn.execute(_SELECT_BY_ID, (record_id,)).fetchone()
            if row is None:
                raise RecordNotFoundError(f"action record {record_id} does not exist")
            current = ActionState(row["state"])
            allowed = _RECONCILABLE_FROM[current]
            if new_state not in allowed:
                raise ReconciliationError(
                    f"cannot reconcile record {record_id} from {current.value} to "
                    f"{new_state.value}; allowed targets: "
                    f"{', '.join(sorted(state.value for state in allowed))}"
                )
            if new_state is current and current is not ActionState.SUCCEEDED:
                raise ReconciliationError(f"record {record_id} is already {current.value}")

            assignments = ["state = ?", "updated_at = ?", "lease_expires_at = NULL"]
            params: list[Any] = [new_state.value, format_timestamp(now)]
            if new_state in (ActionState.SUCCEEDED, ActionState.FAILED):
                # Keep the first terminal timestamp when a record is reconciled more
                # than once (for example, a result backfill on a SUCCEEDED record).
                assignments.append("completed_at = COALESCE(completed_at, ?)")
                params.append(format_timestamp(now))
            if result_json is not None:
                # Storing a result clears the reason a previous result was missing.
                assignments.extend(["result_json = ?", "result_error = NULL"])
                params.append(result_json)
            if error_type is not None or error_message is not None:
                assignments.extend(["error_type = ?", "error_message = ?"])
                params.extend(
                    [
                        _truncate(error_type, _MAX_ERROR_TYPE),
                        _truncate(error_message, _MAX_ERROR_MESSAGE),
                    ]
                )
            assignments.append("metadata_json = ?")
            params.append(
                _merge_reconciliation_metadata(row["metadata_json"], current, new_state, note, now)
            )
            params.append(record_id)
            cursor = conn.execute(
                f"UPDATE actions SET {', '.join(assignments)} WHERE id = ?",
                params,
            )
            if cursor.rowcount != 1:  # pragma: no cover - guarded by BEGIN IMMEDIATE
                raise StorageError(f"reconciliation of record {record_id} did not apply")
            updated = conn.execute(_SELECT_BY_ID, (record_id,)).fetchone()
            if updated is None:  # pragma: no cover
                raise StorageError("reconciled record could not be read back")
            logger.debug(
                "reconciled record_id=%s from=%s to=%s", record_id, current.value, new_state.value
            )
            return self._row_to_record(updated, now)

    # ---------------------------------------------------------------------- reads

    def get(self, *, namespace: str, action: str, key: str) -> ActionRecord | None:
        """Return the record for an identity, or ``None``."""
        with self._reader() as conn:
            row = conn.execute(_SELECT_BY_KEY, (namespace, action, key)).fetchone()
            return self._row_to_record(row, utc_now()) if row is not None else None

    def get_by_id(self, record_id: str) -> ActionRecord | None:
        """Return the record with ``record_id``, or ``None``."""
        with self._reader() as conn:
            row = conn.execute(_SELECT_BY_ID, (record_id,)).fetchone()
            return self._row_to_record(row, utc_now()) if row is not None else None

    def list_actions(
        self,
        *,
        namespace: str | None = None,
        action: str | None = None,
        state: ActionState | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[ActionRecord]:
        """List records newest-first with optional filters."""
        clauses: list[str] = []
        params: list[Any] = []
        if namespace is not None:
            clauses.append("namespace = ?")
            params.append(namespace)
        if action is not None:
            clauses.append("action = ?")
            params.append(action)
        if state is not None:
            clauses.append("state = ?")
            params.append(state.value)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM actions{where} ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        now = utc_now()
        with self._reader() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_record(row, now) for row in rows]

    def list_stale(
        self,
        *,
        now: datetime | None = None,
        namespace: str | None = None,
        action: str | None = None,
        limit: int = 100,
    ) -> list[ActionRecord]:
        """List ``IN_PROGRESS`` records whose lease has expired."""
        moment = now or utc_now()
        clauses = [
            "state = 'IN_PROGRESS'",
            "lease_expires_at IS NOT NULL",
            "lease_expires_at < ?",
        ]
        params: list[Any] = [format_timestamp(moment)]
        if namespace is not None:
            clauses.append("namespace = ?")
            params.append(namespace)
        if action is not None:
            clauses.append("action = ?")
            params.append(action)
        sql = (
            f"SELECT * FROM actions WHERE {' AND '.join(clauses)} "
            "ORDER BY lease_expires_at ASC LIMIT ?"
        )
        params.append(limit)
        with self._reader() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_record(row, moment) for row in rows]

    # --------------------------------------------------------------------- mapper

    def _row_to_record(self, row: sqlite3.Row, now: datetime) -> ActionRecord:
        state = ActionState(row["state"])
        lease = parse_timestamp(row["lease_expires_at"]) if row["lease_expires_at"] else None
        result: Any = None
        result_available = False
        result_error = row["result_error"]
        raw_result = row["result_json"]
        if raw_result is not None:
            try:
                result = loads_result(raw_result)
                result_available = True
            except ValueError:
                # Corrupt cached JSON must never crash inspection or re-run an
                # action. Treat it as "no result available".
                result_error = result_error or "corrupt_result_json"
                logger.warning("record %s has corrupt result JSON; ignoring it", row["id"])
        metadata: dict[str, Any] = {}
        if row["metadata_json"]:
            try:
                parsed = json.loads(row["metadata_json"])
            except ValueError:
                parsed = None
            if isinstance(parsed, dict):
                metadata = parsed
        return ActionRecord(
            id=row["id"],
            namespace=row["namespace"],
            action=row["action"],
            idempotency_key=row["idempotency_key"],
            fingerprint=row["fingerprint"],
            state=state,
            attempt=int(row["attempt"]),
            created_at=parse_timestamp(row["created_at"]),
            updated_at=parse_timestamp(row["updated_at"]),
            started_at=parse_timestamp(row["started_at"]) if row["started_at"] else None,
            completed_at=parse_timestamp(row["completed_at"]) if row["completed_at"] else None,
            lease_expires_at=lease,
            result=result,
            result_available=result_available,
            result_error=result_error,
            error_type=row["error_type"],
            error_message=row["error_message"],
            metadata=metadata,
            is_stale=(state is ActionState.IN_PROGRESS and lease is not None and lease < now),
        )


def _safe_rollback(conn: sqlite3.Connection) -> None:
    with suppress(sqlite3.Error):
        conn.execute("ROLLBACK")


def _merge_reconciliation_metadata(
    raw_metadata: str | None,
    previous: ActionState,
    new_state: ActionState,
    note: str | None,
    now: datetime,
) -> str:
    metadata: dict[str, Any] = {}
    if raw_metadata:
        try:
            parsed = json.loads(raw_metadata)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            metadata = parsed
    history = metadata.get("reconciliations")
    if not isinstance(history, list):
        history = []
    history.append(
        {
            "at": format_timestamp(now),
            "from": previous.value,
            "to": new_state.value,
            "note": _truncate(note, 1_000),
        }
    )
    metadata["reconciliations"] = history[-_MAX_RECONCILIATION_HISTORY:]
    return json.dumps(metadata, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
