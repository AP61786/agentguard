"""Deterministic payload fingerprinting and safe result serialization.

Two different encoders are used on purpose:

``fingerprint_payload``
    A *structural* encoding. It preserves type information (a ``datetime`` is not
    the same as its ISO string, a tuple is not a list) and is canonicalised so that
    equal logical payloads always produce the same SHA-256 fingerprint, regardless
    of dictionary insertion order or process. Unsupported types raise
    :class:`UnsupportedPayloadError` instead of falling back to ``repr()``, because
    ``repr()`` contains memory addresses and would produce unstable fingerprints.

``dumps_result``
    A *plain JSON* encoding used to cache successful return values. It is lossy by
    design (datetimes become strings, enums become values, dataclasses become
    dicts), because the cache is read back by ``json.loads`` and must never execute
    code. There is no pickle anywhere in this library.

Nothing in this module can execute arbitrary code: only explicit type checks,
``dataclasses.fields``, and an optional duck-typed ``model_dump()`` are used.
"""

from __future__ import annotations

import base64
import dataclasses
import datetime as dt
import enum
import hashlib
import json
import math
import uuid
from decimal import Decimal
from typing import Any

from .exceptions import ResultNotSerializableError, UnsupportedPayloadError

MAX_CANONICAL_DEPTH = 50
_TAG = "__agentguard__"


def canonical_json(value: Any, *, path: str = "payload") -> str:
    """Return a canonical JSON string for ``value``.

    Raises:
        UnsupportedPayloadError: if any part of the payload cannot be encoded
            deterministically. The message names the offending path.
    """
    encoded = _canonicalize(value, path=path, depth=0)
    return json.dumps(encoded, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def fingerprint_payload(value: Any, *, path: str = "payload") -> str:
    """Return the SHA-256 hex digest of a payload's canonical encoding."""
    return hashlib.sha256(canonical_json(value, path=path).encode("ascii")).hexdigest()


def _unsupported(path: str, detail: str) -> UnsupportedPayloadError:
    return UnsupportedPayloadError(
        f"Cannot fingerprint payload at {path}: {detail}. "
        "Pass payload= with JSON-safe fields, or fingerprint= with a stable string."
    )


def _canonicalize(value: Any, *, path: str, depth: int) -> Any:
    if depth > MAX_CANONICAL_DEPTH:
        raise _unsupported(path, f"nesting exceeds {MAX_CANONICAL_DEPTH} levels")

    if value is None or isinstance(value, (bool, str, int)):
        return value

    if isinstance(value, float):
        if not math.isfinite(value):
            raise _unsupported(path, "non-finite floats (nan/inf) have no stable encoding")
        return value

    if isinstance(value, (bytes, bytearray)):
        return {_TAG: "bytes", "base64": base64.b64encode(bytes(value)).decode("ascii")}

    if isinstance(value, dt.datetime):
        moment = value.astimezone(dt.UTC) if value.tzinfo else value
        return {_TAG: "datetime", "value": moment.isoformat()}
    if isinstance(value, dt.date):
        return {_TAG: "date", "value": value.isoformat()}
    if isinstance(value, dt.time):
        return {_TAG: "time", "value": value.isoformat()}
    if isinstance(value, dt.timedelta):
        return {_TAG: "timedelta", "seconds": value.total_seconds()}

    if isinstance(value, uuid.UUID):
        return {_TAG: "uuid", "value": str(value)}

    if isinstance(value, Decimal):
        if not value.is_finite():
            raise _unsupported(path, "non-finite Decimal values have no stable encoding")
        return {_TAG: "decimal", "value": format(value.normalize(), "f")}

    if isinstance(value, enum.Enum):
        return {
            _TAG: "enum",
            "type": type(value).__qualname__,
            "name": value.name,
            "value": _canonicalize(value.value, path=f"{path}.value", depth=depth + 1),
        }

    if isinstance(value, dict):
        encoded: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise _unsupported(
                    path,
                    f"dictionary keys must be strings, found {type(key).__name__}",
                )
            encoded[key] = _canonicalize(item, path=f"{path}[{key!r}]", depth=depth + 1)
        return encoded

    if isinstance(value, (set, frozenset)):
        items = [
            _canonicalize(item, path=f"{path}[{index}]", depth=depth + 1)
            for index, item in enumerate(value)
        ]
        items.sort(key=lambda item: json.dumps(item, sort_keys=True, ensure_ascii=True))
        return {_TAG: "set", "items": items}

    if isinstance(value, tuple):
        return {
            _TAG: "tuple",
            "items": [
                _canonicalize(item, path=f"{path}[{index}]", depth=depth + 1)
                for index, item in enumerate(value)
            ],
        }

    if isinstance(value, list):
        return [
            _canonicalize(item, path=f"{path}[{index}]", depth=depth + 1)
            for index, item in enumerate(value)
        ]

    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {
            _TAG: "dataclass",
            "type": type(value).__qualname__,
            "fields": {
                field.name: _canonicalize(
                    getattr(value, field.name),
                    path=f"{path}.{field.name}",
                    depth=depth + 1,
                )
                for field in dataclasses.fields(value)
            },
        }

    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        try:
            dumped = model_dump()
        except Exception as exc:
            raise _unsupported(path, f"model_dump() failed: {type(exc).__name__}") from exc
        return {
            _TAG: "model",
            "type": type(value).__qualname__,
            "fields": _canonicalize(dumped, path=f"{path}.model_dump()", depth=depth + 1),
        }

    raise _unsupported(path, f"objects of type {type(value).__name__} are not supported")


def _result_default(value: Any) -> Any:
    """JSON ``default`` hook for caching results. Raises TypeError when unsafe."""
    if isinstance(value, dt.datetime):
        moment = value.astimezone(dt.UTC) if value.tzinfo else value
        return moment.isoformat()
    if isinstance(value, (dt.date, dt.time)):
        return value.isoformat()
    if isinstance(value, dt.timedelta):
        return value.total_seconds()
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, Decimal):
        return format(value.normalize(), "f")
    if isinstance(value, (bytes, bytearray)):
        return base64.b64encode(bytes(value)).decode("ascii")
    if isinstance(value, enum.Enum):
        return value.value
    if isinstance(value, (set, frozenset)):
        return sorted(
            value,
            key=lambda item: json.dumps(item, default=_result_default, sort_keys=True),
        )
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {field.name: getattr(value, field.name) for field in dataclasses.fields(value)}
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        return model_dump()
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def dumps_result(value: Any) -> str:
    """Serialize a successful callback result for storage.

    The encoding is plain JSON (with a small, explicit set of conversions). It is
    intentionally lossy: the cached value read back by a duplicate call is the
    JSON-decoded form, not the original Python object.

    Raises:
        ResultNotSerializableError: if the value cannot be represented safely.
    """
    try:
        return json.dumps(
            value,
            default=_result_default,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        )
    except (TypeError, ValueError, RecursionError) as exc:
        raise ResultNotSerializableError(
            f"result of type {type(value).__name__} cannot be stored as JSON: {exc}"
        ) from exc


def loads_result(raw: str) -> Any:
    """Decode a stored result. Raises ``ValueError`` on corrupt data."""
    return json.loads(raw)
