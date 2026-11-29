"""Guided AgentGuard demo: watch each guarantee happen, in order.

Run from the repository root:

    python examples/demo.py

Everything runs against a temporary database and a stubbed provider, so the demo
works offline and leaves no files behind.

Sections:

1. The first call runs; the retry is blocked.
2. The same key with different arguments is a bug, not a retry.
3. A crash inside the callback leaves a claim that blocks everyone.
4. Uncertainty is explicit: reconcile to UNKNOWN; never retry blindly.
5. After checking the provider, record the truth.
6. A raised exception is FAILED, and retries are opt-in.
7. What ended up in the database.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from agentguard import (
    ActionInProgressError,
    ActionPreviouslyFailedError,
    ActionState,
    ActionStateUnknownError,
    AgentGuard,
    PayloadMismatchError,
)

# Runs in a separate OS process, claims an action, "calls the provider", and dies
# without cleanup. The claim was committed before the callback, so it survives.
CHILD_SCRIPT = """
import os
import sys
from pathlib import Path

from agentguard import AgentGuard

database, key, action, marker = sys.argv[1:5]
guard = AgentGuard(database, stale_after_seconds=0.0)


def callback():
    Path(marker).write_text("provider accepted the charge", encoding="utf-8")
    os._exit(7)  # hard crash: no cleanup, no final commit


guard.execute_once(key, action, callback)
"""


def heading(number: int, title: str) -> None:
    print(f"\n{number}. {title}")
    print("-" * (len(title) + 4))


def check(label: str, passed: bool) -> None:
    print(f"   [{'ok' if passed else 'FAIL'}] {label}")
    if not passed:
        raise SystemExit(1)


def expect_raises(
    exc_type: type[BaseException], label: str, call: Callable[[], Any]
) -> BaseException:
    try:
        call()
    except exc_type as exc:
        print(f"   [ok] {label} ({type(exc).__name__})")
        return exc
    except BaseException as exc:
        print(f"   [FAIL] {label}: raised {type(exc).__name__} instead")
        raise SystemExit(1) from exc
    print(f"   [FAIL] {label}: nothing was raised")
    raise SystemExit(1)


def child_env() -> dict[str, str]:
    """Let the subprocess import agentguard the same way this process did."""
    env = dict(os.environ)
    entries = [entry for entry in sys.path if entry]
    if entries:
        env["PYTHONPATH"] = os.pathsep.join(entries)
    return env


def main() -> None:
    with tempfile.TemporaryDirectory() as directory:
        database = Path(directory) / "agentguard.db"
        guard = AgentGuard(database)
        sends: list[str] = []

        # ------------------------------------------------------------------
        heading(1, "The first call runs; the retry is blocked")

        @guard.once(
            key=lambda customer_id, email: f"welcome:{customer_id}",
            action="send_welcome_email",
        )
        def send_welcome_email(customer_id: int, email: str) -> dict[str, str]:
            sends.append(email)
            return {"message_id": "msg_1", "to": email}

        first = send_welcome_email(42, "customer@example.com")
        second = send_welcome_email(42, "customer@example.com")
        print(f"   first  -> {first}")
        print(f"   second -> {second}")
        check("the first call executed the callback", len(sends) == 1)
        check("the retry returned the stored result", second == first)

        # ------------------------------------------------------------------
        heading(2, "The same key with different arguments is a bug, not a retry")

        expect_raises(
            PayloadMismatchError,
            "welcome:42 with a different address is rejected",
            lambda: send_welcome_email(42, "someone-else@example.com"),
        )
        check("the provider was never called again", len(sends) == 1)

        # ------------------------------------------------------------------
        heading(3, "A crash inside the callback leaves a claim that blocks everyone")

        crash_key = "charge:order-9001"
        crash_action = "charge_card"
        marker = Path(directory) / "provider-was-called.txt"
        completed = subprocess.run(
            [
                sys.executable,
                "-c",
                CHILD_SCRIPT,
                str(database),
                crash_key,
                crash_action,
                str(marker),
            ],
            capture_output=True,
            text=True,
            timeout=120,
            env=child_env(),
        )
        if completed.returncode != 7:
            print(completed.stdout)
            print(completed.stderr)
        check("the worker died with exit code 7", completed.returncode == 7)
        check("the provider call happened before the crash", marker.exists())

        record = guard.get(crash_key, action=crash_action)
        if record is None:
            print("   [FAIL] the crashed claim was not persisted")
            raise SystemExit(1)
        check(
            "the record is stuck IN_PROGRESS",
            record.state is ActionState.IN_PROGRESS,
        )

        charged: list[str] = []
        expect_raises(
            ActionInProgressError,
            "a retry is blocked while the claim is held",
            lambda: guard.execute_once(crash_key, crash_action, lambda: charged.append("charged")),
        )
        check("the retry never reached the provider", charged == [])

        stale_ids = [item.id for item in guard.inspect_stale()]
        check("inspect_stale() surfaces it for a human", stale_ids == [record.id])

        # ------------------------------------------------------------------
        heading(4, "Uncertainty is explicit: reconcile to UNKNOWN; never retry blindly")

        reconciled = guard.reconcile(
            record.id,
            state=ActionState.UNKNOWN,
            note="worker crashed after calling the provider",
        )
        check("the record is now UNKNOWN", reconciled.state is ActionState.UNKNOWN)
        expect_raises(
            ActionStateUnknownError,
            "every later attempt is blocked",
            lambda: guard.execute_once(crash_key, crash_action, lambda: charged.append("charged")),
        )
        check("still exactly one provider call", charged == [])

        # ------------------------------------------------------------------
        heading(5, "After checking the provider, record the truth")

        resolved = guard.reconcile(
            record.id,
            state=ActionState.SUCCEEDED,
            result={"charge_id": "ch_demo_9001"},
            note="provider dashboard confirms the charge",
        )
        check(
            "the record is SUCCEEDED with a backfilled result",
            resolved.state is ActionState.SUCCEEDED
            and resolved.result == {"charge_id": "ch_demo_9001"},
        )
        replay = guard.execute_once(crash_key, crash_action, lambda: charged.append("charged"))
        check("a duplicate now returns the recorded result", replay == resolved.result)
        check("and still never calls the provider", charged == [])

        # ------------------------------------------------------------------
        heading(6, "A raised exception is FAILED, and retries are opt-in")

        attempts = {"count": 0}

        def charge_again() -> str:
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise ConnectionError("timed out before the provider answered")
            return "ch_retry_ok"

        expect_raises(
            ConnectionError,
            "the first attempt raises through to the caller",
            lambda: guard.execute_once("charge:order-9002", "charge_card", charge_again),
        )
        expect_raises(
            ActionPreviouslyFailedError,
            "an automatic retry is refused",
            lambda: guard.execute_once("charge:order-9002", "charge_card", charge_again),
        )
        retried = guard.execute_once(
            "charge:order-9002", "charge_card", charge_again, retry_failed=True
        )
        check("an explicit retry is allowed and succeeds", retried == "ch_retry_ok")

        # ------------------------------------------------------------------
        heading(7, "What ended up in the database")

        print(f"   {'action':<20} {'key':<26} {'state':<12} {'attempt':^7}  result")
        for item in guard.list_actions(limit=20):
            result = repr(item.result) if item.result_available else "(none)"
            print(
                f"   {item.action:<20} {item.idempotency_key:<26} "
                f"{item.state.value:<12} {item.attempt:^7}  {result}"
            )

        print(
            "\nEvery guarantee above is enforced by a committed SQLite claim, not by a\n"
            "log line written after the fact. See docs/limitations.md for the one window\n"
            "AgentGuard cannot close: a crash between the provider accepting and the\n"
            "local success commit."
        )


if __name__ == "__main__":
    main()
