"""Input validation rules for idempotency keys, action names, and namespaces.

The rules are deliberately narrow and documented in the README:

* Keys: 1-512 printable characters, no leading/trailing whitespace, no control
  characters. Almost anything else is allowed because keys often encode ids.
* Actions and namespaces: 1-200 characters from ``[A-Za-z0-9._:-]``. They are
  identifiers used in queries and error messages, not free text.

Validation happens before any database work, so an invalid key can never create a
record.
"""

from __future__ import annotations

import re

from .exceptions import (
    InvalidActionError,
    InvalidFingerprintError,
    InvalidKeyError,
    InvalidNamespaceError,
)

MAX_KEY_LENGTH = 512
MAX_IDENTIFIER_LENGTH = 200

_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]*$")


def _has_control_characters(value: str) -> bool:
    return any(ord(char) < 32 or ord(char) == 127 for char in value)


def validate_key(key: object) -> str:
    """Validate and return an idempotency key.

    Raises:
        InvalidKeyError: if the key is not a string, is empty, is too long, has
            leading/trailing whitespace, or contains control characters.
    """
    if not isinstance(key, str):
        raise InvalidKeyError(f"idempotency key must be a string, got {type(key).__name__}")
    if not key:
        raise InvalidKeyError("idempotency key must not be empty")
    if len(key) > MAX_KEY_LENGTH:
        raise InvalidKeyError(
            f"idempotency key is {len(key)} characters; maximum is {MAX_KEY_LENGTH}"
        )
    if key != key.strip():
        raise InvalidKeyError("idempotency key must not have leading or trailing whitespace")
    if _has_control_characters(key):
        raise InvalidKeyError("idempotency key must not contain control characters")
    return key


def _validate_identifier(value: object, *, label: str, error: type[Exception]) -> str:
    if not isinstance(value, str):
        raise error(f"{label} must be a string, got {type(value).__name__}")
    if not value:
        raise error(f"{label} must not be empty")
    if len(value) > MAX_IDENTIFIER_LENGTH:
        raise error(f"{label} is {len(value)} characters; maximum is {MAX_IDENTIFIER_LENGTH}")
    if not _IDENTIFIER_RE.match(value):
        raise error(
            f"{label} must start with a letter or digit and contain only "
            "letters, digits, '.', '_', ':', or '-'"
        )
    return value


def validate_action(action: object) -> str:
    """Validate and return an action name."""
    return _validate_identifier(action, label="action", error=InvalidActionError)


def validate_namespace(namespace: object) -> str:
    """Validate and return a namespace."""
    return _validate_identifier(namespace, label="namespace", error=InvalidNamespaceError)


def validate_fingerprint_material(value: object) -> str:
    """Validate an explicitly supplied fingerprint string.

    The value is treated as payload material and hashed before storage, so it never
    appears in the database in plaintext.
    """
    if not isinstance(value, str):
        raise InvalidFingerprintError(
            f"fingerprint must be a string, got {type(value).__name__}; "
            "pass payload= for structured input"
        )
    if not value:
        raise InvalidFingerprintError("fingerprint must not be empty")
    if len(value) > 4096:
        raise InvalidFingerprintError(
            "fingerprint material is too long; maximum is 4096 characters"
        )
    return value
