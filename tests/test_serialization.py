"""Fingerprint canonicalization and safe result serialization."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, timezone
from decimal import Decimal
from enum import Enum
from uuid import UUID

import pytest

from agentguard import ResultNotSerializableError, UnsupportedPayloadError
from agentguard.serialization import (
    canonical_json,
    dumps_result,
    fingerprint_payload,
    loads_result,
)


class Color(Enum):
    RED = "red"


@dataclass(frozen=True)
class Point:
    x: int
    y: int


class Model:
    def model_dump(self) -> dict[str, int]:
        return {"value": 1}


def test_fingerprint_is_sha256_hex() -> None:
    fingerprint = fingerprint_payload({"a": 1})
    assert len(fingerprint) == 64
    assert all(character in "0123456789abcdef" for character in fingerprint)


def test_dict_order_does_not_change_canonical_form() -> None:
    assert canonical_json({"a": 1, "b": 2}) == canonical_json({"b": 2, "a": 1})


def test_nested_structures_are_deterministic() -> None:
    left = {"outer": [{"x": 1, "y": 2}, {"y": 2, "x": 1}]}
    right = {"outer": [{"y": 2, "x": 1}, {"x": 1, "y": 2}]}
    assert fingerprint_payload(left) == fingerprint_payload(right)


def test_types_are_distinguished() -> None:
    values = [1, "1", 1.0, True, None, b"1"]
    fingerprints = {fingerprint_payload(value) for value in values}
    assert len(fingerprints) == len(values)


def test_datetime_is_not_its_iso_string() -> None:
    moment = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    assert fingerprint_payload(moment) != fingerprint_payload(moment.isoformat())


def test_equivalent_instants_are_equal() -> None:
    utc = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    offset = datetime(2026, 1, 1, 13, 0, tzinfo=timezone(timedelta(hours=1)))
    assert fingerprint_payload(utc) == fingerprint_payload(offset)


def test_decimal_normalization() -> None:
    assert fingerprint_payload(Decimal("1.00")) == fingerprint_payload(Decimal("1.0"))
    assert fingerprint_payload(Decimal("100")) == fingerprint_payload(Decimal("1E+2"))


def test_set_order_does_not_matter() -> None:
    assert fingerprint_payload({"a", "b", "c"}) == fingerprint_payload({"c", "b", "a"})


def test_tuple_and_list_are_different() -> None:
    assert fingerprint_payload((1, 2)) != fingerprint_payload([1, 2])


def test_supported_rich_types_are_stable() -> None:
    payload = {
        "uuid": UUID("12345678-1234-5678-1234-567812345678"),
        "date": date(2026, 1, 1),
        "time": time(12, 30),
        "delta": timedelta(minutes=5),
        "bytes": b"\x00\x01",
        "point": Point(1, 2),
        "color": Color.RED,
        "model": Model(),
    }
    assert fingerprint_payload(payload) == fingerprint_payload(dict(payload))
    assert "Point" in canonical_json(payload)
    assert "Color" in canonical_json(payload)


def test_unsupported_object_reports_path() -> None:
    class Connection:
        pass

    with pytest.raises(UnsupportedPayloadError) as info:
        fingerprint_payload({"args": (1, {"conn": Connection()})})
    message = str(info.value)
    assert "payload['args'][1]['conn']" in message
    assert "Connection" in message


def test_non_finite_floats_are_rejected() -> None:
    with pytest.raises(UnsupportedPayloadError):
        fingerprint_payload({"value": float("nan")})
    with pytest.raises(UnsupportedPayloadError):
        fingerprint_payload({"value": float("inf")})


def test_non_finite_decimal_is_rejected() -> None:
    with pytest.raises(UnsupportedPayloadError):
        fingerprint_payload({"value": Decimal("NaN")})


def test_non_string_dict_keys_are_rejected() -> None:
    with pytest.raises(UnsupportedPayloadError, match="dictionary keys must be strings"):
        fingerprint_payload({1: "value"})


def test_deep_nesting_is_rejected() -> None:
    payload: dict[str, object] = {}
    cursor = payload
    for _ in range(60):
        child: dict[str, object] = {}
        cursor["child"] = child
        cursor = child
    with pytest.raises(UnsupportedPayloadError, match="nesting"):
        fingerprint_payload(payload)


def test_dumps_result_converts_rich_types() -> None:
    encoded = dumps_result(
        {
            "when": datetime(2026, 1, 1, 12, 0, tzinfo=UTC),
            "date": date(2026, 1, 1),
            "uuid": UUID("12345678-1234-5678-1234-567812345678"),
            "amount": Decimal("10.50"),
            "raw": b"\x00\x01",
            "color": Color.RED,
            "point": Point(3, 4),
            "items": {3, 1, 2},
            "pair": (1, 2),
        }
    )
    decoded = loads_result(encoded)
    assert decoded["when"] == "2026-01-01T12:00:00+00:00"
    assert decoded["date"] == "2026-01-01"
    assert decoded["uuid"] == "12345678-1234-5678-1234-567812345678"
    assert decoded["amount"] == "10.5"
    assert decoded["raw"] == "AAE="
    assert decoded["color"] == "red"
    assert decoded["point"] == {"x": 3, "y": 4}
    assert decoded["items"] == [1, 2, 3]
    assert decoded["pair"] == [1, 2]


def test_dumps_result_rejects_arbitrary_objects() -> None:
    class Opaque:
        pass

    with pytest.raises(ResultNotSerializableError):
        dumps_result({"value": Opaque()})


def test_dumps_result_rejects_nan() -> None:
    with pytest.raises(ResultNotSerializableError):
        dumps_result({"value": float("nan")})


def test_dumps_result_is_ascii_safe_and_round_trips_unicode() -> None:
    encoded = dumps_result({"greeting": "héllo üñïçødé"})
    assert encoded.isascii()
    assert loads_result(encoded) == {"greeting": "héllo üñïçødé"}


def test_loads_result_rejects_invalid_json() -> None:
    with pytest.raises(ValueError):
        loads_result("{not json")
