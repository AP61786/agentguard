# State machine (summary)

Full detail, including diagrams and reconciliation rules:
[`docs/state_machine.md`](docs/state_machine.md).

## States

| State | Written when | Executable again? |
| --- | --- | --- |
| `IN_PROGRESS` | A caller wins the atomic claim | No — blocked until an outcome is recorded |
| `SUCCEEDED` | The callback returned normally | No — returns the stored result |
| `FAILED` | The callback raised an ordinary exception | Only with explicit `retry_failed=True` |
| `UNKNOWN` | Interrupted, crashed past lease expiry, or reconciled by an operator | No — requires explicit `reconcile()` |

## Allowed transitions

```
                 claim
   (none) ─────────────────► IN_PROGRESS
                                 │  │  │
              callback returns   │  │  └──────── callback raises BaseException
                                 │  │            (KeyboardInterrupt/SystemExit)
                                 │  └──────────────► UNKNOWN
                                 │        callback raises Exception
                                 └──────────────────► FAILED
                                 │
                                 └──────────────────► SUCCEEDED

   IN_PROGRESS ── reconcile ──► SUCCEEDED | FAILED | UNKNOWN
   UNKNOWN     ── reconcile ──► SUCCEEDED | FAILED
   FAILED      ── reconcile ──► SUCCEEDED | UNKNOWN
   FAILED      ── retry_failed=True + claim ──► IN_PROGRESS
   SUCCEEDED   ── reconcile (result backfill only) ──► SUCCEEDED
```

`SUCCEEDED` is terminal for execution. No code path moves a record out of
`SUCCEEDED` into an executable state, and no code path moves `UNKNOWN` back to
`IN_PROGRESS`. A retry of a `FAILED` record is a new attempt on the same record
(`attempt` increments); it is only available when the caller explicitly opts in.

## Rules

1. A record is created exactly once per `(namespace, action, key)`.
2. The claim and the record insert happen in one `BEGIN IMMEDIATE` transaction.
3. Every later state change is a compare-and-set update guarded by the current state.
4. `UNKNOWN` never transitions automatically. Reconciliation is an explicit API call.
5. `SUCCEEDED` never transitions to anything executable.
6. Every transition updates `updated_at`; terminal outcomes set `completed_at`.
