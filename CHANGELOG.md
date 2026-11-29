# Changelog

All notable changes to AgentGuard are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

## [0.1.0] — 2026-11-29

First working release. Scope: a small, dependency-free Python library that prevents
duplicate external side effects from agents and applications.

### Added

- `AgentGuard` facade with persistent SQLite storage.
- `@guard.once(key=..., action=...)` decorator, including callable keys, payload
  selection, explicit fingerprints, and `retry_failed`.
- `guard.execute_once(key, action, callback, payload=...)` direct API.
- Atomic claiming with `BEGIN IMMEDIATE` plus a
  `UNIQUE (namespace, action, idempotency_key)` constraint.
- Action state machine: `IN_PROGRESS`, `SUCCEEDED`, `FAILED`, `UNKNOWN`.
- Payload fingerprints: canonical, type-aware SHA-256 hashing with clear errors for
  unsupported values.
- JSON result caching with size limits, no pickle, and safe handling of
  unserializable or corrupt results.
- Duplicate policies: return a cached result or always raise `DuplicateActionError`.
- Lease-based stale detection (`inspect_stale`) and explicit reconciliation
  (`reconcile`) with an audit trail in record metadata.
- `heartbeat()` for long-running actions.
- Typed exception hierarchy with payload-free messages.
- Validation for keys, action names, namespaces, configuration, and pagination.
- Async rejection: `async def` callbacks and awaitable return values are refused
  rather than recorded as successful.
- 171 automated tests using real SQLite files, real threads, and real OS subprocesses,
  including an abrupt-crash worker and an end-to-end run of the guided demo.
- Documentation: README, architecture, state machine, limitations, and five runnable
  examples, including `examples/demo.py`, a guided walkthrough of every guarantee.

### Known limitations

- At-most-once within AgentGuard's claim boundary only; not exactly-once for external
  providers.
- Single host; network filesystems are unsupported.
- No async API, no automatic retries, no retention policy, no encryption at rest.
- See `docs/limitations.md`.

[0.1.0]: https://github.com/agentguard/agentguard/releases/tag/v0.1.0
