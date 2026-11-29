"""Basic AgentGuard usage: decorator, direct API, and inspection.

Run with:

    python examples/basic_usage.py
"""

from __future__ import annotations

import tempfile
from pathlib import Path

from agentguard import AgentGuard


def main() -> None:
    with tempfile.TemporaryDirectory() as directory:
        guard = AgentGuard(Path(directory) / "agentguard.db")
        executions: list[str] = []

        @guard.once(key="customer_123_welcome_email", action="send_welcome_email")
        def send_welcome_email() -> dict[str, str]:
            executions.append("send_welcome_email")
            return {"message_id": "msg_123", "status": "sent"}

        print("First call: ", send_welcome_email())
        print("Second call:", send_welcome_email())
        print("Executions: ", executions)

        record = guard.get("customer_123_welcome_email", action="send_welcome_email")
        assert record is not None
        print("Record:     ", record)
        print("State:      ", record.state.value)
        print("Result:     ", record.result)

        # Direct API for callers that do not want a decorator.
        def create_invoice() -> str:
            executions.append("create_invoice")
            return "inv_9001"

        print(
            "Direct:     ",
            guard.execute_once(
                "invoice_9001",
                "create_invoice",
                create_invoice,
                payload={"customer_id": 123, "amount_cents": 4200},
            ),
        )
        print(
            "Direct dup: ",
            guard.execute_once(
                "invoice_9001",
                "create_invoice",
                create_invoice,
                payload={"customer_id": 123, "amount_cents": 4200},
            ),
        )

        print("All actions:", [item.action for item in guard.list_actions(limit=10)])
        print("Executions: ", executions)


if __name__ == "__main__":
    main()
