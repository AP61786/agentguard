"""Duplicate payment request prevention — ILLUSTRATIVE ONLY.

This example uses a fake payment provider. It demonstrates the pattern; it is not
payment advice and it is not a PCI-compliant integration.

Two layers are shown:

1. AgentGuard prevents the same logical charge from being *submitted* twice.
2. The provider receives its own idempotency key, so a retry that slips past layer 1
   (for example after a crash between the provider call and the local commit) is also
   deduplicated by the provider.

Real payment integrations must implement layer 2. AgentGuard cannot guarantee
exactly-once delivery to an external system; see docs/limitations.md.

Run with:

    python examples/payment_example.py
"""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any

from agentguard import ActionPreviouslyFailedError, AgentGuard


class StubPaymentProvider:
    """A provider that deduplicates on its own idempotency key."""

    def __init__(self) -> None:
        self.charges: dict[str, dict[str, Any]] = {}
        self.calls = 0

    def charge(self, *, idempotency_key: str, amount_cents: int, currency: str) -> dict[str, Any]:
        self.calls += 1
        if idempotency_key in self.charges:
            # The provider returns the original charge instead of charging again.
            return self.charges[idempotency_key]
        charge = {
            "id": f"ch_{len(self.charges) + 1}",
            "amount_cents": amount_cents,
            "currency": currency,
            "status": "succeeded",
        }
        self.charges[idempotency_key] = charge
        return charge


def main() -> None:
    provider = StubPaymentProvider()

    with tempfile.TemporaryDirectory() as directory:
        guard = AgentGuard(Path(directory) / "agentguard.db")

        def charge_order(order_id: str, amount_cents: int) -> dict[str, Any]:
            key = f"order:{order_id}:charge"
            # The same key is passed to the provider for its own deduplication.
            return provider.charge(idempotency_key=key, amount_cents=amount_cents, currency="USD")

        receipt = guard.execute_once(
            "order:1001:charge",
            "charge_card",
            lambda: charge_order("1001", 4200),
            payload={"order_id": "1001", "amount_cents": 4200},
        )
        print("First charge:  ", receipt)

        # A webhook retry, a queue redelivery, or a double-click arrives. AgentGuard
        # returns the stored receipt and never calls the provider.
        duplicate = guard.execute_once(
            "order:1001:charge",
            "charge_card",
            lambda: charge_order("1001", 4200),
            payload={"order_id": "1001", "amount_cents": 4200},
        )
        print("Retry:         ", duplicate)
        print("Provider calls:", provider.calls)
        print("Charges held:  ", len(provider.charges))

        # A different order is a different charge.
        guard.execute_once(
            "order:1002:charge",
            "charge_card",
            lambda: charge_order("1002", 1500),
            payload={"order_id": "1002", "amount_cents": 1500},
        )
        print("Second order:  ", provider.charges["order:1002:charge"])
        print("Provider calls:", provider.calls)

        # --- Failure handling -------------------------------------------------
        # A failed attempt is recorded, not retried automatically. The operator must
        # decide whether the failure proves the charge did not happen.
        attempts = {"count": 0}

        def flaky_charge() -> dict[str, Any]:
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise ConnectionError("timed out reading the provider response")
            return charge_order("1003", 999)

        try:
            guard.execute_once("order:1003:charge", "charge_card", flaky_charge)
        except ConnectionError as exc:
            print("\nFailure recorded:", exc)

        try:
            guard.execute_once("order:1003:charge", "charge_card", flaky_charge)
        except ActionPreviouslyFailedError:
            print("Automatic retry: refused (FAILED requires an explicit decision)")

        # Here we know the timeout happened before the provider accepted the request
        # (the stub never recorded it), so a retry is safe. In a real system you would
        # verify this against the provider first.
        retried = guard.execute_once(
            "order:1003:charge", "charge_card", flaky_charge, retry_failed=True
        )
        print("Explicit retry: ", retried)

        print("\nFinal provider state:")
        for key, charge in provider.charges.items():
            print(f"  {key} -> {charge['id']} ({charge['amount_cents']} cents)")

        print(
            "\nRemember: if a crash happens after the provider accepts but before "
            "AgentGuard records success, the record becomes UNKNOWN and requires "
            "reconciliation. Never retry it blindly."
        )


if __name__ == "__main__":
    main()
