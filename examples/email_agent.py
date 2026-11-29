"""Duplicate email prevention.

An "agent" decides to send the same welcome email twice: once normally, and once
because a retry policy fired after a simulated timeout. AgentGuard ensures the second
attempt does not reach the provider.

Run with:

    python examples/email_agent.py
"""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any

from agentguard import AgentGuard


class StubEmailProvider:
    """A tiny stand-in for a real email API. It records every send."""

    def __init__(self) -> None:
        self.outbox: list[dict[str, Any]] = []

    def send(self, *, to: str, subject: str, body: str) -> dict[str, Any]:
        message = {"to": to, "subject": subject, "body": body, "id": f"msg_{len(self.outbox) + 1}"}
        self.outbox.append(message)
        return message


def main() -> None:
    provider = StubEmailProvider()

    with tempfile.TemporaryDirectory() as directory:
        guard = AgentGuard(Path(directory) / "agentguard.db")

        @guard.once(
            key=lambda customer_id, email: f"welcome:{customer_id}",
            action="send_welcome_email",
        )
        def send_welcome_email(customer_id: int, email: str) -> dict[str, Any]:
            return provider.send(
                to=email,
                subject="Welcome to Example Co",
                body=f"Hi customer {customer_id}, thanks for joining!",
            )

        first = send_welcome_email(123, "customer@example.com")
        print("First attempt: ", first["id"])

        # The agent's orchestrator retries the tool call after a timeout. The payload
        # is identical, so AgentGuard returns the original message instead of sending
        # a second email.
        second = send_welcome_email(123, "customer@example.com")
        print("Retry attempt: ", second["id"])
        print("Same result:   ", first == second)
        print("Emails sent:   ", len(provider.outbox))

        # A different customer is a different logical operation.
        other = send_welcome_email(456, "other@example.com")
        print("Other customer:", other["id"])
        print("Emails sent:   ", len(provider.outbox))

        # Reusing customer 123's key with a different address is a programming error,
        # not a new email.
        from agentguard import PayloadMismatchError

        try:
            send_welcome_email(123, "attacker@example.com")
        except PayloadMismatchError:
            print("Mismatch:       blocked (same key, different payload)")

        assert len(provider.outbox) == 2
        print("\nFinal outbox:")
        for message in provider.outbox:
            print(f"  {message['id']} -> {message['to']}")


if __name__ == "__main__":
    main()
