# State machine

## States

| State | Written when | Meaning |
| --- | --- | --- |
| `IN_PROGRESS` | A caller wins the atomic claim | The callback is running, or the process died while running it |
| `SUCCEEDED` | The callback returned normally | The action ran; the result may be cached |
| `FAILED` | The callback raised an ordinary `Exception` | The attempt raised; it does not prove the side effect was avoided |
| `UNKNOWN` | Interrupt, stale reconciliation, or explicit operator decision | The outcome cannot be determined locally |

## Diagram

```
                              claim (BEGIN IMMEDIATE + UNIQUE)
             ┌──────────────────────────────────────────────────────┐
             │                                                      ▼
          (no record)                                         IN_PROGRESS
                                                                  │
             ┌────────────────────────────┬───────────────────────┼────────────────────┐
             │                            │                       │                    │
   callback returns              callback raises          lease expires +       operator calls
             │                       Exception               reconcile            reconcile()
             ▼                            ▼                       ▼                    │
         SUCCEEDED                     FAILED                  UNKNOWN ◄──────────────┤
             │                            │                       │                    │
             │  reconcile (backfill)      │  reconcile            │  reconcile         │
             └──────────► SUCCEEDED       ├──────────► SUCCEEDED  ├──────────► SUCCEEDED
                                          └──────────► UNKNOWN    └──────────► FAILED
                                          │
                                          │  retry_failed=True + claim
                                          ▼
                                     IN_PROGRESS (attempt + 1)
```

## Transition table

| From | To | Trigger | Code path |
| --- | --- | --- | --- |
| — | `IN_PROGRESS` | First claim | `SQLiteStorage.claim` |
| `IN_PROGRESS` | `SUCCEEDED` | Callback returned | `complete_success` |
| `IN_PROGRESS` | `FAILED` | Callback raised `Exception` | `complete_failure` |
| `IN_PROGRESS` | `UNKNOWN` | Callback raised `BaseException` (not `Exception`) | `complete_failure` |
| `IN_PROGRESS` | `UNKNOWN`/`FAILED`/`SUCCEEDED` | Explicit reconciliation | `reconcile` |
| `FAILED` | `IN_PROGRESS` | `retry_failed=True` claim | `claim` (attempt + 1) |
| `FAILED` | `SUCCEEDED`/`UNKNOWN` | Explicit reconciliation | `reconcile` |
| `UNKNOWN` | `SUCCEEDED`/`FAILED` | Explicit reconciliation | `reconcile` |
| `SUCCEEDED` | `SUCCEEDED` | Reconciliation to backfill a missing result | `reconcile` |

## Forbidden transitions

| Transition | Why |
| --- | --- |
| `UNKNOWN` → `IN_PROGRESS` | Would retry a possibly-performed side effect |
| `SUCCEEDED` → `IN_PROGRESS` | Would duplicate a completed action |
| `SUCCEEDED` → `FAILED`/`UNKNOWN` | A completed action cannot be made uncertain |
| `IN_PROGRESS` → `IN_PROGRESS` (reconcile) | Reconciliation resolves; it does not reopen |
| stale `IN_PROGRESS` → executable | Staleness is advisory; only a human decision may change it |
| `UNKNOWN` → `UNKNOWN` | No-op; rejected to catch mistakes |

## Rules

1. **One record per identity.** `UNIQUE (namespace, action, idempotency_key)`.
2. **The claim commits before execution.** A committed claim is the duplicate barrier.
3. **Every change is a compare-and-set.** `UPDATE ... WHERE id = ? AND state = ?`;
   zero rows means re-read, not force.
4. **`UNKNOWN` never transitions automatically.** Only `reconcile()` moves it.
5. **`SUCCEEDED` never becomes executable.** Its only legal change is a result backfill.
6. **A retry is a new attempt on the same record.** `attempt` increments; history is not
   duplicated.
7. **Timestamps are UTC.** `updated_at` changes on every transition; `completed_at` is
   set for `SUCCEEDED` and `FAILED`.

## Leases and staleness

A claim writes `lease_expires_at = now + stale_after_seconds` (default 300 s).

- `inspect_stale()` returns `IN_PROGRESS` records whose lease is in the past.
- Staleness **never** changes a record's state and **never** allows execution.
- `heartbeat()` extends the lease of a long-running action.
- A healthy but slow action without a heartbeat appears stale; that is a false positive
  for inspection only, and it is fixed by heartbeating.

Why leases instead of resetting stale records? Because "the process is gone" and "the
process is slow" are indistinguishable from the outside. Resetting would risk running a
side effect twice — exactly what the library exists to prevent.

## Reconciliation semantics

`guard.reconcile(...)` is an operator decision recorded in the database:

- `state=SUCCEEDED` with `result=` records that the action did happen (for example, the
  provider dashboard shows the charge). Duplicate calls then return that result.
- `state=FAILED` records that the action did not happen and that a future attempt may be
  safe. A retry still requires `retry_failed=True`.
- `state=UNKNOWN` records that uncertainty was acknowledged but not resolved.

Each reconciliation appends to `metadata["reconciliations"]` with the timestamp,
previous state, new state, and note (last 10 entries kept).

## Failure-window examples

| Scenario | Record state | Next action |
| --- | --- | --- |
| Crashed before calling the provider | `IN_PROGRESS` → stale | Reconcile `FAILED`, then retry explicitly if safe |
| Crashed after provider accepted | `IN_PROGRESS` → stale | Reconcile `UNKNOWN`; check the provider; then `SUCCEEDED` or `FAILED` |
| Provider returned an error | `FAILED` | Inspect; retry only if the error proves nothing happened |
| User pressed Ctrl+C mid-call | `UNKNOWN` | Treat as possibly performed |
| Success could not be written to SQLite | `IN_PROGRESS` → stale | Reconcile `SUCCEEDED` with a backfilled result |
