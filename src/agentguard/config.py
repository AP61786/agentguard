"""Validated, immutable configuration for an :class:`~agentguard.guard.AgentGuard`."""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .exceptions import InvalidConfigError
from .models import DuplicatePolicy
from .validation import validate_namespace

DEFAULT_STALE_AFTER_SECONDS = 300.0
DEFAULT_BUSY_TIMEOUT_MS = 5_000
DEFAULT_MAX_RESULT_BYTES = 65_536
_MAX_BUSY_TIMEOUT_MS = 600_000
_MAX_RESULT_BYTES = 64 * 1024 * 1024


def _require_int(value: Any, *, name: str, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise InvalidConfigError(f"{name} must be an integer, got {type(value).__name__}")
    if not minimum <= value <= maximum:
        raise InvalidConfigError(f"{name} must be between {minimum} and {maximum}, got {value}")
    return value


def _require_seconds(value: Any, *, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InvalidConfigError(f"{name} must be a number, got {type(value).__name__}")
    seconds = float(value)
    if not math.isfinite(seconds):
        raise InvalidConfigError(f"{name} must be finite")
    if seconds < 0:
        raise InvalidConfigError(f"{name} must be zero or greater")
    return seconds


@dataclass(frozen=True, slots=True)
class GuardConfig:
    """Configuration for a guard instance.

    Attributes:
        database_path: Absolute path to the SQLite file. Created on first use.
        namespace: Default namespace for actions protected by this guard.
        stale_after_seconds: How long an ``IN_PROGRESS`` claim is considered alive
            before :meth:`inspect_stale` reports it. Zero means "immediately stale",
            which is useful in tests.
        busy_timeout_ms: How long SQLite waits for a write lock before failing.
        on_duplicate: Whether a duplicate successful call returns the cached result
            or always raises.
        capture_results: Store successful return values as JSON when possible.
        max_result_bytes: Maximum serialized result size to store.
        create_parent_dirs: Create the database's parent directory if missing.
    """

    database_path: Path
    namespace: str = "default"
    stale_after_seconds: float = DEFAULT_STALE_AFTER_SECONDS
    busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS
    on_duplicate: DuplicatePolicy = DuplicatePolicy.RETURN_RESULT
    capture_results: bool = True
    max_result_bytes: int = DEFAULT_MAX_RESULT_BYTES
    create_parent_dirs: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(self, "database_path", self._validated_path(self.database_path))
        object.__setattr__(self, "namespace", validate_namespace(self.namespace))
        object.__setattr__(
            self,
            "stale_after_seconds",
            _require_seconds(self.stale_after_seconds, name="stale_after_seconds"),
        )
        object.__setattr__(
            self,
            "busy_timeout_ms",
            _require_int(
                self.busy_timeout_ms,
                name="busy_timeout_ms",
                minimum=0,
                maximum=_MAX_BUSY_TIMEOUT_MS,
            ),
        )
        object.__setattr__(self, "on_duplicate", self._validated_policy(self.on_duplicate))
        if not isinstance(self.capture_results, bool):
            raise InvalidConfigError("capture_results must be a boolean")
        object.__setattr__(
            self,
            "max_result_bytes",
            _require_int(
                self.max_result_bytes,
                name="max_result_bytes",
                minimum=1,
                maximum=_MAX_RESULT_BYTES,
            ),
        )
        if not isinstance(self.create_parent_dirs, bool):
            raise InvalidConfigError("create_parent_dirs must be a boolean")

    @staticmethod
    def _validated_path(raw: Any) -> Path:
        if not isinstance(raw, (str, Path)):
            raise InvalidConfigError(
                f"database_path must be a string or Path, got {type(raw).__name__}"
            )
        text = str(raw).strip()
        if not text:
            raise InvalidConfigError("database_path must not be empty")
        if text == ":memory:" or text.startswith("file:"):
            raise InvalidConfigError(
                "in-memory and URI database paths are not supported; use a real file path "
                "so that every connection and every process sees the same database"
            )
        path = Path(text).expanduser()
        if not path.is_absolute():
            path = path.resolve()
        if path.exists() and path.is_dir():
            raise InvalidConfigError(f"database_path points to a directory: {path}")
        return path

    @staticmethod
    def _validated_policy(raw: Any) -> DuplicatePolicy:
        if isinstance(raw, DuplicatePolicy):
            return raw
        if isinstance(raw, str):
            try:
                return DuplicatePolicy(raw)
            except ValueError:
                pass
        allowed = ", ".join(repr(policy.value) for policy in DuplicatePolicy)
        raise InvalidConfigError(f"on_duplicate must be one of {allowed}, got {raw!r}")
