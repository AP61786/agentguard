# Contributing to AgentGuard

Thanks for taking the time to improve AgentGuard. This project values correctness and
developer trust over feature count.

## Development setup

```bash
git clone https://github.com/agentguard/agentguard.git
cd agentguard
python -m venv .venv
# Windows: .venv\Scripts\activate
# POSIX:   source .venv/bin/activate
pip install -e ".[dev]"
```

## Before you open a pull request

```bash
python -m pytest -q
python -m ruff check .
python -m ruff format --check .
```

All three must pass. The test suite uses real SQLite files, real threads, and real
subprocesses; do not replace those with mocks.

## Design rules

1. **Never weaken a safety guarantee for convenience.** A duplicate execution is worse
   than a blocked caller.
2. **No new runtime dependencies** without a discussion in an issue. The library must
   install and work with only the standard library.
3. **No pickle, no `eval`, no dynamic imports** of stored data.
4. **No payload contents in logs or exception messages.** Fingerprints are fine.
5. **Every new state transition needs a test**, including the forbidden ones.
6. **`UNKNOWN` must never become executable automatically.** This is the central promise.
7. **Fail closed on storage errors.** Never fall back to executing without a claim.

## What a good change looks like

- A focused commit with a clear problem statement.
- A test that fails before the change and passes after it.
- Documentation updated when behavior or limitations change.
- No unrelated formatting churn (run `ruff format` on the files you touch).

## Reporting bugs

Include:

- Python version and OS.
- AgentGuard version.
- The smallest snippet that reproduces the problem.
- The state of the relevant record (`guard.get(...).to_dict()`), with any sensitive
  identifiers removed.
- Whether the database is on a local disk or a network share.

Do **not** include production idempotency keys, payloads, or database files in a public
issue.

## Security issues

Please do not open a public issue for a security problem. Report it privately to the
maintainers and allow time for a fix before disclosure.

## Scope

AgentGuard Core is intentionally small. Changes that add a server, dashboard, queue,
database backend other than SQLite, or an async execution model are out of scope for
0.1. Open an issue to discuss the design before implementing a large change.

## License

By contributing you agree that your contribution is licensed under the MIT License.
