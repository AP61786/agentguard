# AgentGuard Core — Project Specification

**Version:** 0.1.0 (first release)
**Status:** Implemented
**License:** MIT

## 1. Problem

AI agents and ordinary Python services retry work. Retries happen for many reasons:
network timeouts, a crashed worker, a queue redelivery, a user double-clicking, an
orchestrator restarting a task, or an LLM deciding to call the same tool twice.

If the retried work has an external side effect — sending an email, charging a card,
creating a ticket, posting a message — the retry can duplicate that side effect.

Most teams discover the problem after it happens and add logging that *reports* the
duplicate. Logging is too late. AgentGuard's core principle is:

> **Block before executing. Do not merely log duplicate actions after they happen.**

## 2. What AgentGuard Core is

A small, dependency-free Python library that gives a function a durable, atomic
"claim" before it runs:

1. The caller supplies a **stable idempotency key** that names the logical operation.
2. AgentGuard atomically claims `(namespace, action, key)` in SQLite.
3. Only the process that wins the claim executes the callback.
4. The outcome is persisted: `SUCCEEDED`, `FAILED`, or `UNKNOWN`.
5. Later calls with the same identity are blocked and receive the stored result or a
   clear, typed exception.

It works with no LLM, no API key, no network, and no server. SQLite is the only
dependency, and it ships with Python.

## 3. What AgentGuard Core is not

- Not a SaaS platform, dashboard, or control plane.
- Not a workflow engine, queue, or scheduler.
- Not a distributed lock across machines.
- Not a guarantee of exactly-once execution for external systems (see §8).
- Not protection against a process that bypasses AgentGuard or edits the database.

## 4. Scope of the first release

### In scope

| Capability | Description |
| --- | --- |
| Persistent idempotency keys | Stored in SQLite, survive process restart |
| Duplicate prevention | A second call never invokes the callback |
| Atomic claiming | `BEGIN IMMEDIATE` + `UNIQUE` constraint |
| Action state machine | `IN_PROGRESS`, `SUCCEEDED`, `FAILED`, `UNKNOWN` |
| Payload fingerprints | Same key + different payload is rejected |
| Result caching | JSON-safe results returned on duplicate calls |
| Crash detection | Lease expiry surfaces stale `IN_PROGRESS` records |
| Reconciliation | Explicit operator decisions for uncertain records |
| Inspection | `get`, `list_actions`, `inspect_stale` |
| Sync API | Decorator `@guard.once(...)` and `guard.execute_once(...)` |

### Explicitly out of scope

FastAPI, PostgreSQL, Redis, Celery, Docker, dashboards, web UI, multi-host
coordination, automatic retries of external side effects, async decorators, LLM
integrations, hosted storage, encryption at rest, and secret management.

## 5. Public API

```python
from agentguard import AgentGuard, ActionState

guard = AgentGuard(database_path="./agentguard.db")
```

### 5.1 Decorator

```python
@guard.once(key="customer_123_welcome_email", action="send_welcome_email")
def send_welcome_email() -> dict:
    return email_provider.send(to="customer@example.com", subject="Welcome")
```

Supported parameters:

| Parameter | Type | Default | Purpose |
| --- | --- | --- | --- |
| `key` | `str` or `callable(*args, **kwargs) -> str` | required | Logical operation identity |
| `action` | `str` | required | Action name / namespace of behaviour |
| `namespace` | `str \| None` | guard default | Isolation between apps/agents |
| `payload` | `callable(*args, **kwargs) \| Any \| None` | function arguments | Material hashed into the fingerprint |
| `fingerprint` | `str \| callable` | `None` | Explicit fingerprint material (overrides payload) |
| `retry_failed` | `bool` | `False` | Allow re-running a `FAILED` record |

### 5.2 Direct API

```python
result = guard.execute_once(
    key="invoice_123",
    action="create_invoice",
    callback=create_invoice,
    payload={"customer_id": 123, "amount_cents": 4200},
)
```

### 5.3 Inspection and recovery

```python
guard.get("invoice_123", action="create_invoice")
guard.get_by_id(record_id)
guard.list_actions(state=ActionState.UNKNOWN, limit=50)
guard.inspect_stale()  # IN_PROGRESS with an expired lease
guard.reconcile(record_id, state=ActionState.UNKNOWN, note="provider not reachable")
guard.heartbeat("invoice_123", action="create_invoice")  # extend a long-running lease
```

## 6. Logical identity

The uniqueness scope is exactly:

```
(namespace, action, idempotency_key)
```

- `namespace` isolates applications, agents, or tenants sharing one database.
- `action` separates different operations that happen to share a key string.
- `idempotency_key` is supplied by the developer and must be stable across retries.

A `UNIQUE` constraint enforces this at the database level. The payload fingerprint is
**not** part of the identity: reusing an identity with a different fingerprint is a
programming error, and AgentGuard raises `PayloadMismatchError` instead of silently
treating the two payloads as the same action.

## 7. States

| State | Meaning | Later calls |
| --- | --- | --- |
| `IN_PROGRESS` | A process claimed the action and has not recorded an outcome | Blocked (`ActionInProgressError`) |
| `SUCCEEDED` | The callback returned | Stored result returned, or `DuplicateActionError` |
| `FAILED` | The callback raised | Blocked (`ActionPreviouslyFailedError`) unless `retry_failed=True` |
| `UNKNOWN` | Outcome cannot be determined | Always blocked (`ActionStateUnknownError`) |

Full transition table: `docs/state_machine.md`.

## 8. Reliability contract (what is and is not promised)

**Promised:** at most one execution *within AgentGuard's claim boundary*. Once a claim
is committed, no other AgentGuard caller will execute that identity while the record
is `IN_PROGRESS`, `SUCCEEDED`, `FAILED`, or `UNKNOWN`.

**Not promised:** exactly-once delivery to an external provider. If the provider
accepts an email and the process dies before recording success, AgentGuard cannot
know. The record stays `IN_PROGRESS`, becomes stale after its lease expires, and must
be reconciled to `UNKNOWN`. It is never retried automatically.

Providers with their own idempotency keys (for example payment APIs) should be given
the same key so the provider can also deduplicate. AgentGuard is a second layer, not a
replacement.

## 9. Storage

SQLite, one table (`actions`), schema version 1, WAL journal mode, `synchronous=FULL`,
`BEGIN IMMEDIATE` for every write, parameterized SQL only, and one short-lived
connection per operation. No pickle. Results are stored as JSON with a size cap.

## 10. Non-functional requirements

- Python 3.12+ (developed and tested on CPython 3.14).
- Zero runtime dependencies.
- Fully type-annotated public API, `py.typed` marker.
- Ruff-clean, pytest suite using real SQLite files and real subprocesses.
- No payload contents in logs or exception messages.

## 11. Acceptance criteria

1. Installable locally (`pip install -e .`, and from a built wheel).
2. A decorated function executes on first call and is blocked on the second.
3. Records survive application restart.
4. Concurrent callers (threads and OS processes) cannot both claim one identity.
5. Reused keys with different payloads raise `PayloadMismatchError`.
6. Uncertain outcomes are representable as `UNKNOWN` and never retried blindly.
7. The test suite demonstrates all of the above against real SQLite files.
