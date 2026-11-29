# Implementation Plan

## Phase 0 — Environment (done)

- Python 3.14.3 available (project targets 3.12+).
- Clean `.venv` created; `pytest`, `ruff`, `hatchling`, `build` installed.
- Working directory was empty; nothing to preserve.

## Phase 1 — Specification and design (done)

| File | Purpose |
| --- | --- |
| `PROJECT_SPECIFICATION.md` | Scope, API, identity, contract, acceptance criteria |
| `ARCHITECTURE.md` | Short architecture decision record (links to `docs/`) |
| `STATE_MACHINE.md` | Short state summary (links to `docs/`) |
| `IMPLEMENTATION_PLAN.md` | This plan and progress log |

Critical failure scenarios considered before coding:

1. **Crash after claim, before provider call.** Record stays `IN_PROGRESS`; duplicates
   are blocked; after lease expiry it is inspectable and reconcilable to `UNKNOWN`.
2. **Crash after provider call, before success commit.** Same record state. AgentGuard
   cannot know whether the provider accepted. It must never retry. Documented as the
   core limitation.
3. **Two processes race on the same key.** `BEGIN IMMEDIATE` serialises the
   select-then-insert; the `UNIQUE` constraint is the backstop. The loser sees the
   winner's state.
4. **Success write fails after the callback returned.** The record stays
   `IN_PROGRESS`; `StorageError` is raised to the caller; the record becomes stale and
   must be reconciled. The action is never silently re-run.
5. **Result is not JSON-serializable.** Record is still `SUCCEEDED`, with
   `result_error` explaining why no result was stored. Duplicate calls raise
   `DuplicateActionError` rather than re-running.
6. **Async callback passed to a sync API.** Rejected before claiming; a coroutine
   must never be recorded as a successful action.
7. **Stale record auto-reclaimed.** Explicitly forbidden; staleness only produces an
   inspection result and a reconciliation path.

## Phase 2 — Core library (done)

`exceptions.py`, `validation.py`, `serialization.py`, `models.py`, `config.py`,
`storage.py`, `idempotency.py`, `decorator.py`, `guard.py`, `__init__.py`,
`pyproject.toml`.

## Phase 3 — Reliability (done)

- Atomic claim with `BEGIN IMMEDIATE` + unique constraint.
- Compare-and-set state transitions.
- Lease-based stale detection (`inspect_stale`) and `reconcile`.
- Payload fingerprints with a deterministic canonical encoder and clear errors.
- Crash/interrupt handling: ordinary exceptions → `FAILED`; `BaseException`
  (interrupts) → `UNKNOWN`.
- `retry_failed` opt-in for `FAILED` only.

## Phase 4 — Testing (done)

Seven required test modules plus `test_serialization.py`, `test_validation.py`, and a
subprocess worker script. Real SQLite files, real threads, real OS processes.

## Phase 5 — Documentation (done)

`README.md`, `docs/architecture.md`, `docs/state_machine.md`, `docs/limitations.md`,
`examples/`, `CHANGELOG.md`, `CONTRIBUTING.md`.

`examples/demo.py` is a guided, self-checking walkthrough of every guarantee: first run,
blocked retry, payload mismatch, a real subprocess crash, `inspect_stale`, reconcile to
`UNKNOWN`, reconcile to `SUCCEEDED` with a backfilled result, and an explicit retry. It
exits non-zero if any printed check fails, and `tests/test_demo_example.py` runs it.

## Phase 6 — Release preparation (done)

Build sdist + wheel, install into a fresh venv, import and run examples, verify no
database files or secrets are packaged. Publishing is deliberately **not** performed.

Verification record:

| Check | Result |
| --- | --- |
| `pytest -q` | 171 passed |
| `ruff check .` / `ruff format --check .` | clean, 25 files formatted |
| `python -m build` | `agentguard-0.1.0.tar.gz`, `agentguard-0.1.0-py3-none-any.whl` |
| Wheel contents | only `agentguard/*` + `py.typed` + `dist-info`; no `.db`, `.env`, `__pycache__` |
| Wheel metadata | `Requires-Python: >=3.12`; no runtime `Requires-Dist` |
| Fresh venv + wheel | import OK, all four examples run |
| Fresh venv + sdist | builds and installs, import OK, `Requires:` empty |

## Structural changes from the suggested layout

| Change | Reason |
| --- | --- |
| Added `src/agentguard/validation.py` | Key/action/namespace rules used by both config and API; avoids circular imports |
| Added `src/agentguard/py.typed` | PEP 561 typing marker |
| Added `tests/test_serialization.py`, `tests/test_validation.py` | Dedicated coverage for fingerprint/result encoding and input rules |
| Added `tests/mp_worker.py` | Real multi-process crash/claim tests on Windows and POSIX |
| Added `RELEASING.md` | Explicit, manual release checklist; publishing is never automatic |
| Root `ARCHITECTURE.md` / `STATE_MACHINE.md` are summaries | The canonical docs live in `docs/`; root files satisfy the requested layout without duplicating content |
