# Architecture

This document explains how AgentGuard works, why it is built this way, and where the
guarantees come from. It is written to be read before changing the claim protocol.

## 1. Goals and non-goals

**Goals**

1. A second attempt at the same logical action must not execute the callback.
2. The decision must survive process restarts.
3. Two processes racing must not both win.
4. An uncertain outcome must be representable and must never be retried blindly.
5. The API must be small enough to read in one sitting.

**Non-goals**

- Exactly-once delivery to external providers (impossible without provider cooperation).
- Distributed coordination across hosts.
- A server, dashboard, queue, or workflow engine.
- Async execution in 0.1.

## 2. Components

```
┌──────────────────────────────────────────────────────────────────┐
│ AgentGuard (guard.py)                                            │
│   public API, argument validation, config, inspection            │
├───────────────┬───────────────────────────┬──────────────────────┤
│ decorator.py  │ IdempotencyEngine         │ storage.py           │
│ @guard.once   │ (idempotency.py)          │ SQLiteStorage        │
│ key/payload → │ claim → run → record      │ transactions, SQL,   │
│ fingerprint   │ duplicate → exceptions    │ row mapping          │
├───────────────┴───────────────────────────┴──────────────────────┤
│ models.py · serialization.py · validation.py · config.py         │
│ exceptions.py                                                    │
└──────────────────────────────────────────────────────────────────┘
```

| Module | Responsibility |
| --- | --- |
| `guard.py` | Facade: validates inputs, resolves namespaces, exposes inspection and reconciliation |
| `decorator.py` | Derives key + fingerprint from call arguments; rejects async functions |
| `idempotency.py` | The execution protocol: claim, invoke, record, translate outcomes to exceptions |
| `storage.py` | Schema, `BEGIN IMMEDIATE` transactions, compare-and-set updates, row mapping |
| `models.py` | `ActionState`, `DuplicatePolicy`, `ActionRecord`, UTC timestamp helpers |
| `serialization.py` | Canonical fingerprint encoding; safe JSON result encoding (no pickle) |
| `validation.py` | Key/action/namespace rules |
| `config.py` | Immutable validated configuration |
| `exceptions.py` | Typed error hierarchy |

Dependency direction is one-way: `guard → decorator/idempotency → storage → models`.
`serialization`, `validation`, and `exceptions` are leaves.

## 3. The claim protocol

### 3.1 Sequence

```
caller                engine                 storage                 SQLite
  │                     │                      │                      │
  ├─ execute_once ─────►│                      │                      │
  │                     ├─ validate + hash ───►│                      │
  │                     ├─ claim ─────────────►│ BEGIN IMMEDIATE ────►│
  │                     │                      ├─ SELECT by identity ►│
  │                     │                      ├─ INSERT (if absent) ►│
  │                     │                      ├─ COMMIT ────────────►│
  │                     │◄─ claimed ───────────┤                      │
  │                     ├─ callback()          │                      │
  │                     ├─ record outcome ────►│ BEGIN IMMEDIATE ────►│
  │                     │                      ├─ UPDATE state ──────►│
  │                     │                      ├─ COMMIT ────────────►│
  │◄──── result ────────┤                      │                      │
```

The claim transaction **commits before the callback runs**. This is deliberate:

- A long email or payment call must not hold SQLite's write lock.
- A committed claim is what blocks every other caller.
- If the process dies during the callback, the committed `IN_PROGRESS` record remains
  and blocks duplicates.

### 3.2 Why `BEGIN IMMEDIATE`

SQLite's default deferred transaction takes a read lock on `SELECT` and only upgrades to
a write lock on `INSERT`. Two processes could both read "no row", then one gets
`SQLITE_BUSY` on insert — or worse, with retries, both could believe they should run.

`BEGIN IMMEDIATE` acquires the RESERVED (write) lock up front. The subsequent `SELECT`
and `INSERT` are therefore atomic with respect to every other writer, in every process.

The `UNIQUE (namespace, action, idempotency_key)` constraint is the second line of
defence: even a future code path that forgot `BEGIN IMMEDIATE` cannot create two records
for one identity. `claim()` catches that constraint violation, rolls back, and re-reads
the winner's record.

### 3.3 Why a connection per operation

`SQLiteStorage` opens a connection, does one transaction, and closes it. This avoids:

- shared cursor state between threads,
- `check_same_thread` compromises,
- long-lived connections pinning WAL frames.

SQLite connections are cheap. The cost is a small per-operation overhead, which is
irrelevant next to an email or payment call. It also means an `AgentGuard` instance is
thread-safe without locks around the database.

## 4. State transitions

```
(none) ──claim──► IN_PROGRESS ──callback returns──► SUCCEEDED
                       │
                       ├──callback raises Exception──► FAILED
                       ├──callback raises BaseException──► UNKNOWN
                       ├──stale + reconcile──► UNKNOWN / FAILED / SUCCEEDED
                       └──reconcile──► UNKNOWN / FAILED / SUCCEEDED

FAILED ──retry_failed=True + claim──► IN_PROGRESS (attempt + 1)
UNKNOWN ──reconcile──► SUCCEEDED / FAILED
SUCCEEDED ──reconcile (result backfill only)──► SUCCEEDED
```

Every transition is a compare-and-set `UPDATE ... WHERE id = ? AND state = ?`. If the
row changed concurrently, the update affects zero rows and the code re-reads rather than
forcing a write.

`UNKNOWN` is never a source of `IN_PROGRESS`. There is no code path that turns an
uncertain record into an executable one.

## 5. Payload fingerprints

The fingerprint is `SHA-256(canonical_json(payload))`.

Canonical encoding:

- object keys sorted; compact separators; ASCII-escaped output;
- type tags for values JSON cannot distinguish (`datetime` vs its ISO string, tuple vs
  list, set, bytes, Decimal, UUID, Enum, dataclass, pydantic-like `model_dump()`);
- datetimes normalized to UTC so equivalent instants hash equally;
- Decimal normalized (`1.0` and `1.00` hash equally);
- sets sorted by their canonical element encoding;
- unsupported objects raise `UnsupportedPayloadError` with the exact path, instead of
  falling back to `repr()` (which contains memory addresses and is unstable).

The decorator binds call arguments to parameter names (`inspect.signature(...).bind`)
and applies defaults, so `f(x)` and `f(a=x)` are the same payload. A decorated method's
`self`/`cls` is excluded because an instance is not logical input and is usually not
fingerprintable.

The fingerprint is **not** part of the identity. Reusing an identity with a different
fingerprint is a programming error, reported as `PayloadMismatchError`.

## 6. Result storage

Successful return values are serialized to plain JSON with an explicit conversion hook:

| Python value | Stored as |
| --- | --- |
| `datetime`/`date`/`time` | ISO-8601 string |
| `UUID` | string |
| `Decimal` | string |
| `bytes` | base64 string |
| `Enum` | its value |
| dataclass | dict of fields |
| `set` | sorted list |
| object with `model_dump()` | the dumped value |
| anything else | not stored (`result_not_serializable`) |

The cache is intentionally lossy: a duplicate call receives the JSON-decoded form, not
the original object. That is documented and tested.

No pickle, no `eval`, no arbitrary object construction. Corrupt cached JSON is ignored
on read (`result_available=False`, `result_error="corrupt_result_json"`) and never
causes the action to run again.

If the result is too large (`max_result_bytes`), it is not stored. The action is still
`SUCCEEDED`, and a duplicate call raises `DuplicateActionError` rather than re-running.

## 7. Failure scenarios

### 7.1 Crash after claim, before the provider call

Record: `IN_PROGRESS`. Duplicates blocked. After the lease expires,
`inspect_stale()` reports it. An operator reconciles to `FAILED` (if they can prove
nothing happened) and may then retry explicitly, or to `UNKNOWN` and investigate.

### 7.2 Crash after the provider accepted, before success was recorded

Record: `IN_PROGRESS`. This is the fundamental uncertainty. AgentGuard cannot know.
The record becomes stale, is reconciled to `UNKNOWN`, and is never retried
automatically. The provider's own idempotency key is the correct tool for this window.

### 7.3 Two processes race

One wins `BEGIN IMMEDIATE` and inserts. The other reads the winner's `IN_PROGRESS`
record and raises `ActionInProgressError`. It never calls the callback.

### 7.4 Success write fails after the callback returned

`complete_success` raises `StorageError` to the caller; the record remains
`IN_PROGRESS`. The action did happen, so it must never be re-run. It becomes stale and
is reconciled, usually to `SUCCEEDED` with a backfilled result.

### 7.5 Result is not serializable

The action is recorded `SUCCEEDED` with `result_error="result_not_serializable"`. The
live caller still receives the real return value. Duplicate callers get
`DuplicateActionError`. The action is never re-run because caching failed.

### 7.6 Interrupt (`KeyboardInterrupt`, `SystemExit`)

Recorded as `UNKNOWN`, not `FAILED`, because the callback may have been stopped
mid-side-effect. The exception is re-raised unchanged.

### 7.7 Async callback

Rejected before claiming (`AsyncNotSupportedError`). A coroutine that was never awaited
must never be recorded as a successful action. A synchronous callback that *returns* an
awaitable is closed, recorded `FAILED`, and reported.

## 8. Database schema (version 1)

```sql
CREATE TABLE actions (
    id                TEXT PRIMARY KEY,          -- uuid4 hex
    namespace         TEXT NOT NULL,
    action            TEXT NOT NULL,
    idempotency_key   TEXT NOT NULL,
    fingerprint       TEXT NOT NULL,             -- sha256 hex
    state             TEXT NOT NULL CHECK (...),
    attempt           INTEGER NOT NULL DEFAULT 1,
    created_at        TEXT NOT NULL,             -- UTC, fixed-width ISO-8601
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
);
```

Indexes cover `(state, updated_at)`, `(namespace, idempotency_key)`,
`(state, lease_expires_at)`, and `(namespace, action, updated_at)`.

Timestamps use `YYYY-MM-DDTHH:MM:SS.ffffffZ`. Fixed width means SQLite string
comparison is chronological comparison, so stale-lease queries use the index directly.

`PRAGMA user_version = 1`. A database with a newer version is refused with
`StorageError` rather than being used with a mismatched schema.

## 9. Security posture

- Every SQL statement is parameterized. Only fixed internal column names are
  interpolated, in the reconciliation and listing query builders.
- No pickle, no `eval`, no dynamic imports from stored data.
- Payload contents are never logged and never stored. Fingerprints are hashes.
- Error messages include identifiers (action, key, namespace, record id) but not
  payloads. Do not put secrets in idempotency keys.
- On POSIX, a newly created database file is `0600`.
- A local database is not encrypted. Anyone who can read the file can read action
  identifiers and error messages.
- A process that can write the database can forge or delete records. AgentGuard does not
  defend against a malicious local process.

## 10. Performance characteristics

- Two transactions per fresh action (claim, completion), one per duplicate.
- `synchronous=FULL` trades throughput for durability of the claim. That trade is
  intentional: a lost claim is a duplicate side effect.
- Contention is bounded by SQLite's single-writer model. `busy_timeout_ms` (default
  5 s) controls how long a caller waits before receiving `StorageError`.
- The library is designed for moderate write rates (agent tool calls, jobs), not for
  high-throughput event streams.

## 11. Extension points intentionally omitted

- Pluggable storage backends: the claim semantics are SQLite-specific in 0.1. A future
  backend must preserve `BEGIN IMMEDIATE`-equivalent atomicity.
- Async decorator: requires a different execution protocol (claim, await, record) with
  cancellation handling. Not faked in 0.1.
- Automatic retention/pruning: deleting history is a policy decision; operators should
  archive completed records themselves.
