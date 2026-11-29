"""Shared pytest fixtures.

Tests run against real SQLite files in ``tmp_path``. Nothing here mocks the storage
layer; the only injected fault is an explicit monkeypatch in one recovery test.
"""

from __future__ import annotations

import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from agentguard import AgentGuard  # noqa: E402
from agentguard.serialization import fingerprint_payload  # noqa: E402


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "agentguard.db"


@pytest.fixture
def guard(db_path: Path) -> AgentGuard:
    return AgentGuard(db_path)


@pytest.fixture
def worker_script() -> Path:
    return Path(__file__).with_name("mp_worker.py")


@pytest.fixture
def held_claim() -> Any:
    """Factory that runs a real claim and blocks inside the callback.

    Yields a small namespace with ``release`` (call to let the callback finish),
    ``errors`` (exceptions raised by the worker thread) and ``outcome``.
    """

    @contextmanager
    def _held(
        active_guard: AgentGuard,
        *,
        key: str = "held",
        action: str = "held_action",
        result: Any = "done",
    ) -> Iterator[SimpleNamespace]:
        started = threading.Event()
        release = threading.Event()
        errors: list[BaseException] = []
        outcome: dict[str, Any] = {}

        def callback() -> Any:
            started.set()
            if not release.wait(30):
                raise AssertionError("test never released the held claim")
            return result

        def run() -> None:
            try:
                outcome["value"] = active_guard.execute_once(key, action, callback)
            except BaseException as exc:
                errors.append(exc)

        thread = threading.Thread(target=run, name="agentguard-held-claim", daemon=True)
        thread.start()
        if not started.wait(30):
            raise AssertionError("held callback did not start")
        try:
            yield SimpleNamespace(
                release=release.set,
                errors=errors,
                outcome=outcome,
                key=key,
                action=action,
            )
        finally:
            release.set()
            thread.join(30)

    return _held


@pytest.fixture
def simulate_crash() -> Any:
    """Create a persisted IN_PROGRESS record with an already-expired lease.

    This reproduces exactly the database state left behind by a process that died
    between claiming an action and recording its outcome, without killing pytest.
    The real crash path is exercised in ``test_recovery.py`` with a subprocess.
    """

    def _simulate(
        active_guard: AgentGuard,
        *,
        key: str = "crashed",
        action: str = "crashed_action",
        fingerprint: str | None = None,
    ) -> Any:
        claim = active_guard._storage.claim(
            namespace=active_guard.config.namespace,
            action=action,
            key=key,
            fingerprint=fingerprint or fingerprint_payload(None),
            stale_after_seconds=0.0,
            retry_failed=False,
        )
        assert claim.claimed, "simulated crash must create a fresh claim"
        time.sleep(0.01)
        return claim.record

    return _simulate
