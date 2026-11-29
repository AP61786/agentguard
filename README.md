# AgentGuard

**Idempotency and duplicate action protection for AI agents and Python applications.**

> Block before executing. Do not merely log duplicate actions after they happen.

AgentGuard gives a Python function a durable, atomic claim before it runs. If the same
logical action is attempted twice — a retried agent tool call, a redelivered job, a
double-clicked button, a restarted worker — the second attempt is **blocked**, not
logged after the damage is done.

- Zero runtime dependencies. SQLite only (ships with Python).
- Persistent: a restart never re-runs a completed action.
- Atomic: threads and OS processes cannot both claim the same action.
- Honest: uncertain outcomes become `UNKNOWN` and are never retried blindly.

```python
from agentguard import AgentGuard

guard = AgentGuard(database_path="./agentguard.db")

@guard.once(key="customer_123_welcome_email", action="send_welcome_email")
def send_welcome_email():
    return email_provider.send(to="customer@example.com", subject="Welcome")

send_welcome_email()   # executes, records the result
send_welcome_email()   # blocked, returns the stored result
```

---

## The problem

Retries are everywhere: network timeouts, queue redelivery, crashed workers, agent
loops, users clicking twice. Retrying a pure function is harmless. Retrying a function
that **charges a card, sends an email, creates a ticket, or posts a message** duplicates
a real-world side effect.

Typical mitigation is a log line that says "duplicate detected" — after the email has
already been sent. AgentGuard prevents the second execution instead.

## Installation

Requires **Python 3.12 or newer** (tested on CPython 3.14).

```bash
pip install agentguard
```

From a checkout:

```bash
git clone https://github.com/agentguard/agentguard.git
cd agentguard
python -m venv .venv
# Windows: .venv\Scripts\activate      POSIX: source .venv/bin/activate
pip install -e ".[dev]"
```

## Quick start

```python
from agentguard import AgentGuard

guard = AgentGuard(database_path="./agentguard.db")

@guard.once(
    key="customer_123_welcome_email",
    action="send_welcome_email",
)
def send_welcome_email():
    return email_provider.send(
        to="customer@example.com",
        subject="Welcome",
    )

result = send_welcome_email()
```

The first call claims the key and executes. The second call with the same key does
**not** execute: it returns the previously stored result when the result is JSON-safe,
otherwise it raises `DuplicateActionError`.

To watch every guarantee happen in order — including a real process crash and a manual
reconciliation — run `python examples/demo.py`.

## The three parts of an identity

AgentGuard's uniqueness scope is exactly:

```
(namespace, action, idempotency_key)
```

| Part | Meaning | Example |
| --- | --- | --- |
| `namespace` | Isolates apps, agents, or tenants sharing one database | `"support-agent"` |
| `action` | The kind of operation | `"send_welcome_email"` |
| `key` | A stable id for **this** logical operation | `"customer_123_welcome_email"` |

Rules:

- The key must be **stable across retries and restarts**. Never generate a random key
  per attempt — that would defeat the entire mechanism.
- The key must describe one logical operation. `"welcome:customer_123"` is good;
  `"send_email"` is too broad if it is used for every customer.
- Keys are 1–512 printable characters. Internal spaces and Unicode are allowed;
  leading/trailing whitespace and control characters are rejected.
- Action and namespace names are 1–200 characters matching `[A-Za-z0-9._:-]+`.

### Deriving keys from arguments

```python
@guard.once(key=lambda customer_id: f"welcome:{customer_id}", action="send_welcome_email")
def send_welcome_email(customer_id: int):
    ...
```

The callable receives the decorated function's arguments exactly as called, so it must
accept all of them:

```python
@guard.once(
    key=lambda customer_id, email: f"welcome:{customer_id}",
    action="send_welcome_email",
)
def send_welcome_email(customer_id: int, email: str):
    ...
```

### Payload fingerprints

AgentGuard hashes the call's arguments into a **payload fingerprint**. If the same
identity is reused with different arguments, it raises `PayloadMismatchError` instead
of silently treating the new payload as the old action.

```python
@guard.once(key="welcome:1", action="send_welcome_email")
def send(to: str): ...

send("first@example.com")    # executes
send("second@example.com")   # PayloadMismatchError — same key, different payload
```

The fingerprint is canonical: dictionary order does not matter, positional and keyword
calls of the same signature are equivalent, and types are distinguished (`1`, `"1"`,
and `True` are different payloads). The fingerprint is stored as a SHA-256 hash; the
payload itself is never stored or logged.

If your arguments contain objects that cannot be fingerprinted (a database connection,
an HTTP client), tell AgentGuard what the logical input actually is:

```python
@guard.once(
    key="welcome:1",
    action="send_welcome_email",
    payload=lambda to, conn: {"to": to},
)
def send(to: str, conn): ...

# Or supply a stable string directly:
guard.execute_once("invoice_123", "create_invoice", callback, fingerprint="invoice:v1")
```

## Direct API

For code that prefers explicit control over decorators:

```python
result = guard.execute_once(
    key="invoice_123",
    action="create_invoice",
    callback=create_invoice,
    payload={"customer_id": 123, "amount_cents": 4200},
)
```

`execute_once` accepts a zero-argument callable. Use `functools.partial` or a closure
for arguments.

## Duplicate behavior

| Situation | Behavior |
| --- | --- |
| First call | Claim, execute, record `SUCCEEDED` |
| Duplicate after success, result stored | Return the stored result; callback not called |
| Duplicate after success, no stored result | Raise `DuplicateActionError` |
| Duplicate while running | Raise `ActionInProgressError` |
| Duplicate after failure | Raise `ActionPreviouslyFailedError` |
| Duplicate after unknown outcome | Raise `ActionStateUnknownError` |
| Same key, different payload | Raise `PayloadMismatchError` |

Pass `on_duplicate="raise"` to always raise `DuplicateActionError` instead of returning
cached results:

```python
guard = AgentGuard("./agentguard.db", on_duplicate="raise")
```

Set `capture_results=False` if you never want return values persisted.

## Action states

| State | Meaning | Can it run again? |
| --- | --- | --- |
| `IN_PROGRESS` | A process claimed it and has not recorded an outcome | No |
| `SUCCEEDED` | The callback returned | No |
| `FAILED` | The callback raised | Only with explicit `retry_failed=True` |
| `UNKNOWN` | The outcome cannot be determined | No — reconcile first |

### `SUCCEEDED`

The action ran. It will never run again for that identity.

### `FAILED`

The callback raised an ordinary exception. AgentGuard records the error type and
message and does **not** retry automatically.

> A `FAILED` record means "the callback raised". It does not prove the external side
> effect did not happen — a provider can accept a request and then the client raises on
> a timeout while reading the response.

If you are certain a retry is safe, opt in explicitly:

```python
@guard.once(key="k", action="send", retry_failed=True)
def send(): ...

# or
guard.execute_once("k", "send", callback, retry_failed=True)
```

Each retry increments `attempt` on the same record. Only `FAILED` records can be
retried this way.

### `UNKNOWN`

This is the honest state for "we genuinely cannot tell". It is written when:

- a process crashed after claiming but before recording success, and the claim's lease
  expired (detected by `inspect_stale()`), and an operator reconciled it; or
- the callback was interrupted (`KeyboardInterrupt`, `SystemExit`) after it may have
  performed part of the side effect.

`UNKNOWN` is never retried automatically, not even with `retry_failed=True`. Inspect
the provider, then decide:

```python
stale = guard.inspect_stale()          # IN_PROGRESS records with expired leases

guard.reconcile(
    stale[0].id,
    state="UNKNOWN",
    note="worker crashed; checking the provider",
)

# Later, after checking the provider:
guard.reconcile(
    stale[0].id,
    state="SUCCEEDED",
    result={"provider_id": "ch_123"},
    note="provider dashboard confirms the charge",
)
```

Reconciliation is the **only** way out of `UNKNOWN`. See
[`docs/limitations.md`](docs/limitations.md) for why.

## Error handling

All exceptions derive from `AgentGuardError`.

```python
from agentguard import (
    AgentGuardError,
    DuplicateActionError,
    ActionInProgressError,
    PayloadMismatchError,
    ActionStateUnknownError,
    StorageError,
)

try:
    send_welcome_email()
except ActionInProgressError:
    # Another worker is on it. Do not retry in a tight loop.
    ...
except ActionStateUnknownError as exc:
    # The side effect may have happened. Inspect before doing anything.
    record = exc.record
    ...
except PayloadMismatchError:
    # Programming error: the same key means two different things.
    ...
except DuplicateActionError:
    # Already succeeded, but no cached result can be returned.
    ...
```

| Exception | Cause |
| --- | --- |
| `PayloadMismatchError` | Key reused with different payload material |
| `ActionInProgressError` | Another caller holds the claim |
| `ActionPreviouslyFailedError` | Previous attempt failed; no automatic retry |
| `ActionStateUnknownError` | Outcome unknown; reconciliation required |
| `DuplicateActionError` | Already succeeded without a returnable result |
| `UnsupportedPayloadError` | Payload cannot be fingerprinted deterministically |
| `InvalidKeyError` / `InvalidActionError` / `InvalidNamespaceError` | Bad identifier |
| `AsyncNotSupportedError` | Async callback or awaitable result |
| `StorageError` | SQLite could not be read or written |
| `RecordNotFoundError` | Unknown record id / identity |
| `ReconciliationError` | Illegal reconciliation transition |

**If you see `StorageError`, fail closed.** Do not catch it and call the provider
directly — that bypasses the claim and can duplicate the side effect.

## Inspection

```python
record = guard.get("customer_123_welcome_email", action="send_welcome_email")
record = guard.get_by_id(record_id)

guard.list_actions(state="FAILED", limit=50)
guard.list_actions(action="send_welcome_email", limit=20, offset=0)
guard.inspect_stale(limit=100)       # IN_PROGRESS with an expired lease
```

`ActionRecord` exposes: `id`, `namespace`, `action`, `idempotency_key`, `fingerprint`,
`state`, `attempt`, `created_at`, `updated_at`, `started_at`, `completed_at`,
`lease_expires_at`, `result`, `result_available`, `result_error`, `error_type`,
`error_message`, `metadata`, `is_stale`. `record.to_dict()` returns JSON-safe data.

Inspection is scoped to the guard's namespace by default. Pass `namespace="other"` to
look at another namespace's records; there is no "all namespaces" mode.

## Long-running actions

A claim has a lease (`stale_after_seconds`, default 300). If the work may exceed it,
extend the lease from inside the callback:

```python
@guard.once(key="export:42", action="export_report")
def export_report():
    for chunk in generate_chunks():
        ...
        guard.heartbeat("export:42", action="export_report")
    return "done"
```

Without a heartbeat, a slow but healthy action will be reported by `inspect_stale()`
after its lease expires. It is still **not** executed again — staleness only triggers
inspection.

## SQLite configuration

```python
guard = AgentGuard(
    database_path="./agentguard.db",
    namespace="my-app",
    stale_after_seconds=300.0,   # lease for IN_PROGRESS claims
    busy_timeout_ms=5000,        # how long to wait for a write lock
    on_duplicate="return_result",
    capture_results=True,
    max_result_bytes=65_536,
    create_parent_dirs=True,
)
```

How the database is used:

- **WAL journal mode**, `synchronous=FULL`. A committed claim survives power loss;
  without that, a vanished claim could allow a duplicate.
- **One short-lived connection per operation.** No connection pool, no shared cursors;
  the guard is safe to share between threads.
- **`BEGIN IMMEDIATE`** for every write. The claim's select-then-insert is atomic, and
  `UNIQUE (namespace, action, idempotency_key)` is the final backstop.
- **Parameterized SQL only.** Caller data is never interpolated into SQL.
- **POSIX permissions:** a newly created database file is set to `0600`.
- **No pickle, ever.** Results are stored as JSON with a size cap.
- In-memory (`:memory:`) and SQLite URI paths are rejected: every connection must see
  the same file, or the claim guarantee is meaningless.

Back up the database with SQLite's backup API or by stopping writers first. Copying
only the main `.db` file while WAL mode is active can miss recent commits in `-wal`.

AgentGuard is designed for **one host**. Network filesystems (SMB/NFS) may not provide
correct POSIX locking; multi-host coordination is out of scope for this release.

## Examples

- [`examples/demo.py`](examples/demo.py) — a guided walkthrough that prints each
  guarantee in order: first run, blocked retry, payload mismatch, real process crash,
  `UNKNOWN`, reconciliation, and an explicit retry.
- [`examples/basic_usage.py`](examples/basic_usage.py) — decorator and direct API.
- [`examples/email_agent.py`](examples/email_agent.py) — duplicate email prevention.
- [`examples/payment_example.py`](examples/payment_example.py) — duplicate charge
  prevention (**illustrative**; real payments must also use the provider's own
  idempotency keys).
- [`examples/ai_agent_tool.py`](examples/ai_agent_tool.py) — protecting an agent tool
  call that may be retried by the model or the orchestrator.

Run any example after installing:

```bash
python examples/email_agent.py
```

Each example uses a temporary database and a stubbed provider, so it runs offline and
leaves no files behind.

## What AgentGuard does not guarantee

AgentGuard provides **at-most-once execution inside its own claim boundary**. It does
not provide exactly-once delivery to an external system.

The unavoidable failure window:

1. AgentGuard claims the action.
2. The email provider accepts the email.
3. The process crashes before success is recorded.
4. AgentGuard cannot know whether the email was sent.

The record stays `IN_PROGRESS`, becomes stale, and must be reconciled. AgentGuard will
never blindly retry it. Provider-side idempotency keys, where available, remain your
best defence for the provider call itself.

Read [`docs/limitations.md`](docs/limitations.md) before using AgentGuard for money
movement or other irreversible effects.

## Supported Python versions

CPython 3.12, 3.13, and 3.14. The library uses `enum.StrEnum`, `datetime.UTC`, and
modern typing syntax.

## Testing

```bash
python -m pytest -q
python -m ruff check .
python -m ruff format --check .
```

The suite uses real SQLite files, real threads, and real OS subprocesses — including a
worker that crashes with `os._exit(7)` after claiming an action. Nothing about the
storage layer is mocked.

## Contributing

See [`CONTRIBUTING.md`](CONTRIBUTING.md). In short: keep the claim protocol simple,
never weaken a safety guarantee for convenience, add a test that would fail without
your change, and run Ruff and pytest before opening a pull request.

## License

MIT — see [`LICENSE`](LICENSE).
