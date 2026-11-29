# Limitations

AgentGuard is useful precisely because it is honest about what it can and cannot do.
This document lists the boundaries. Read it before trusting AgentGuard with money,
legal notices, or anything else that cannot be undone.

## 1. Not exactly-once for external systems

AgentGuard guarantees **at-most-once execution inside its own claim boundary**. It does
not guarantee that an external provider receives a side effect exactly once.

The unavoidable window:

```
claim committed ──► provider accepts ──► CRASH ──► success never recorded
```

At that point the database says `IN_PROGRESS`, and nobody — not AgentGuard, not the
provider, not the operating system — knows whether the email was sent or the charge was
created. AgentGuard's answer is to stop: the record becomes stale, is reconciled to
`UNKNOWN`, and is never retried automatically.

**Use the provider's own idempotency key whenever it exists.** For payments, pass the
same key to the payment API and to AgentGuard. AgentGuard is a second layer, not a
replacement for provider-side deduplication.

## 2. `FAILED` does not prove the side effect did not happen

A callback can raise *after* the provider accepted the request (for example, a timeout
while reading the response). AgentGuard records `FAILED` because the callback raised,
but that is not proof of non-execution. Retrying is an explicit, human decision
(`retry_failed=True`), and the operator is responsible for verifying it.

## 3. `UNKNOWN` requires manual reconciliation

There is no automatic resolution of `UNKNOWN`. AgentGuard cannot call your provider,
read your logs, or decide whether a charge exists. An operator must inspect the external
system and call `guard.reconcile(...)`.

Until that happens, every attempt to run the action is blocked. That is intentional.

## 4. Direct provider calls bypass protection

AgentGuard only sees calls that go through `guard.once(...)` or
`guard.execute_once(...)`. Any code path that calls the provider directly — a script, a
notebook, another service, a manual dashboard action — is unprotected.

Likewise, two different AgentGuard databases do not coordinate with each other. Two
services using two SQLite files can both execute the same logical action.

## 5. One host, one filesystem

SQLite locking is reliable on a local filesystem. Network filesystems (SMB/CIFS, NFS,
some container volume drivers) may not implement POSIX locks correctly. Multi-host
deployment is **not supported** in 0.1.

Do not place the database on a share and assume the unique constraint protects you.

## 6. Local database security

- The SQLite file is **not encrypted**. Action identifiers, timestamps, error messages,
  and cached JSON results are readable by anyone who can read the file.
- On POSIX, AgentGuard sets `0600` on a database file it creates. It does not change
  permissions of an existing file, and it cannot fix a permissive parent directory.
- Anyone who can write the database can delete, forge, or replay records. AgentGuard
  does not defend against a malicious local process or a compromised host.
- Backups must be consistent. In WAL mode, copying only the `.db` file while writers are
  active can miss commits. Use SQLite's backup API or stop writers first.

## 7. Cached results are lossy

Successful results are stored as JSON. On a duplicate call you receive the JSON-decoded
form: datetimes become strings, dataclasses become dicts, enums become their values,
tuples become lists. Objects that cannot be represented are not stored at all; the
action is still `SUCCEEDED` and the duplicate call raises `DuplicateActionError`.

Results larger than `max_result_bytes` (default 64 KiB) are not stored.

## 8. No async support in 0.1

Async callbacks are rejected rather than faked. Wrapping an async function with a
synchronous claim would mark a never-awaited coroutine as a successful action, which
would be a correctness bug. Use a synchronous function around the side effect, or await
the coroutine yourself and guard the synchronous boundary.

## 9. No automatic retries, scheduling, or queues

AgentGuard does not run anything for you. It does not retry `FAILED` actions, resume
`UNKNOWN` ones, or schedule work. It only decides whether a caller may execute now.

## 10. Wall-clock leases

Leases use the local wall clock. A large backward clock jump can make a record appear
stale early; a large forward jump can delay detection. Staleness only affects
inspection — it never triggers execution — so a clock problem cannot cause a duplicate,
but it can cause a false positive in `inspect_stale()` or a delayed alert.

A slow but healthy action without `heartbeat()` also appears stale. That is expected.

## 11. Unbounded storage growth

Completed records are kept forever unless you delete them. For long-running systems,
archive old rows periodically:

```sql
DELETE FROM actions
 WHERE state IN ('SUCCEEDED', 'FAILED')
   AND updated_at < '2025-01-01T00:00:00.000000Z';
```

Do this only for records you are certain you will never need to deduplicate again.
Deleting a `SUCCEEDED` record allows the same key to execute again.

## 12. Error messages contain identifiers

Exception messages include the action name, namespace, idempotency key, and record id so
you can debug. Do not put secrets, tokens, or personal data into idempotency keys. The
payload itself is never logged or stored, only its SHA-256 fingerprint.

## 13. High write contention

SQLite allows one writer at a time. Under heavy concurrent writes, a caller may wait up
to `busy_timeout_ms` (default 5 s) and then receive `StorageError`. That is a
**fail-closed** outcome: no claim, no execution. Do not catch `StorageError` and call the
provider directly.

If you routinely hit the timeout, reduce transaction duration (do not put slow work
inside the claim — AgentGuard already avoids this), increase the timeout, or shard by
namespace into separate databases.

## 14. Schema migrations

Schema version 1 has no migration tooling. A database created by a future version is
refused rather than silently misread. Future releases will document migrations.

## 15. Not a compliance feature

AgentGuard is an engineering control against duplicate side effects. It is not an audit
log, a financial ledger, or a compliance record. Reconciliation notes are operator
comments, not a tamper-proof trail.

## 16. What you should still build

- Provider-side idempotency keys for every external API that supports them.
- A reconciliation runbook: who checks `UNKNOWN` records, how, and how often.
- Monitoring for `inspect_stale()` results and `StorageError` rates.
- A retention policy for old action records.
- Alerts when an action stays `IN_PROGRESS` longer than its expected runtime.
