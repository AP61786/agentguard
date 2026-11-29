"""AI agent tool-call protection.

An LLM agent may call the same tool more than once: the model retries, the orchestrator
redelivers, or the user clicks "run" again. Tool calls usually have external side
effects (creating a ticket, booking a meeting, posting a message). AgentGuard makes the
tool idempotent.

Key choice matters. Use something stable that identifies the logical operation, such as
the tool-call id from the orchestrator, or a deterministic composition of the arguments.
Never use a random id per attempt.

Run with:

    python examples/ai_agent_tool.py
"""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any

from agentguard import AgentGuard


class StubCalendar:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def create_event(self, *, title: str, starts_at: str, attendee: str) -> dict[str, Any]:
        event = {
            "id": f"evt_{len(self.events) + 1}",
            "title": title,
            "starts_at": starts_at,
            "attendee": attendee,
        }
        self.events.append(event)
        return event


def main() -> None:
    calendar = StubCalendar()

    with tempfile.TemporaryDirectory() as directory:
        guard = AgentGuard(Path(directory) / "agentguard.db")

        @guard.once(
            # Stable identity: the orchestrator's tool-call id. If the agent loop
            # retries the same call, this key is unchanged.
            key="toolcall_7f3a_schedule_meeting",
            action="calendar.create_event",
            namespace="support-agent",
        )
        def schedule_meeting(title: str, starts_at: str, attendee: str) -> dict[str, Any]:
            return calendar.create_event(title=title, starts_at=starts_at, attendee=attendee)

        first = schedule_meeting(
            title="Kickoff with Acme",
            starts_at="2026-12-02T15:00:00Z",
            attendee="ops@acme.example",
        )
        print("Tool call 1:", first)

        # The model "decides" to call the tool again with the same arguments.
        second = schedule_meeting(
            title="Kickoff with Acme",
            starts_at="2026-12-02T15:00:00Z",
            attendee="ops@acme.example",
        )
        print("Tool call 2:", second)
        print("Same event: ", first == second)
        print("Events:     ", len(calendar.events))

        # The same tool with different arguments under the same call id is rejected:
        # the key identifies one logical operation, not a family of them.
        from agentguard import PayloadMismatchError

        try:
            schedule_meeting(
                title="Kickoff with Acme (moved)",
                starts_at="2026-12-02T16:00:00Z",
                attendee="ops@acme.example",
            )
        except PayloadMismatchError:
            print("Changed args: blocked (same tool-call id, different payload)")

        # A new tool call gets a new key and executes normally.
        @guard.once(
            key="toolcall_91bc_schedule_meeting",
            action="calendar.create_event",
            namespace="support-agent",
        )
        def schedule_second_meeting() -> dict[str, Any]:
            return calendar.create_event(
                title="Follow-up with Acme",
                starts_at="2026-12-09T15:00:00Z",
                attendee="ops@acme.example",
            )

        print("New call:    ", schedule_second_meeting())
        print("Events:      ", len(calendar.events))

        record = guard.get(
            "toolcall_7f3a_schedule_meeting",
            action="calendar.create_event",
            namespace="support-agent",
        )
        assert record is not None
        print("\nRecord:", record)
        print("Cached result returned on retries:", record.result)

        assert len(calendar.events) == 2


if __name__ == "__main__":
    main()
