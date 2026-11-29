# Architecture (summary)

The full architecture document is [`docs/architecture.md`](docs/architecture.md).
This file is the short decision record required by the build plan.

## Layers

```
AgentGuard (guard.py)          public facade, argument validation, config
   ├── decorator.py            @guard.once(...) -> fingerprint -> engine
   ├── IdempotencyEngine       claim, run callback, record outcome
   │      (idempotency.py)
   ├── SQLiteStorage           transactions, SQL, row <-> model mapping
   │      (storage.py)
   └── GuardConfig             validated immutable configuration
          (config.py)
```

Supporting modules: `models.py` (states, records, timestamps), `exceptions.py`
(typed errors), `serialization.py` (canonical fingerprints, safe JSON results),
`validation.py` (key/action/namespace rules).

## Key decisions

| Decision | Rationale |
| --- | --- |
| SQLite, one file, no server | Zero-ops local durability; ships with Python |
| `BEGIN IMMEDIATE` + `UNIQUE` | The write lock makes select-then-insert atomic; the constraint is the final backstop |
| Claim commits **before** the callback runs | Long callbacks must not hold the write lock; a committed claim is what blocks duplicates |
| Identity is `(namespace, action, key)` | Separates apps and operations that reuse key strings |
| Fingerprint stored, not in identity | A different payload for the same identity is an error, not a new action |
| One connection per operation | Thread-safe by construction; no shared cursor state; SQLite connections are cheap |
| WAL + `synchronous=FULL` | Durable commits are required for a claim to mean anything after a crash |
| Result JSON with size cap | No pickle, no arbitrary code execution; failure to store a result never re-runs the action |
| Lease-based staleness | Distinguishes "still running" from "the process died" without auto-reclaiming |
| `UNKNOWN` is terminal until reconciled | Automatic retry after an uncertain side effect is exactly the bug we prevent |
| Sync-only v1 | Async wrappers would silently mark coroutines successful; not acceptable |

## Why the claim is a separate transaction

If the claim and the callback ran inside one transaction, every slow email or payment
call would hold SQLite's write lock, serialising the whole database and risking
timeouts. Instead the claim commits first; the callback then runs outside any
transaction. A crash after the claim leaves `IN_PROGRESS`, which is conservative:
blocked, then stale, then reconciled — never re-executed.

## Why `UNKNOWN` exists

`FAILED` means "the callback raised". It does **not** prove the side effect did not
happen. `UNKNOWN` means "we genuinely cannot tell", which is the honest state after a
crash or an interrupt between the provider call and the local commit. Only a human (or
a provider-side lookup) can resolve it, so only an explicit `reconcile()` call can
move it.
