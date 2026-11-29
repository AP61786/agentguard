"""The ``@guard.once(...)`` decorator.

The decorator is a thin adapter: it derives the idempotency key and payload
fingerprint from the call arguments, then delegates to the engine's hashed
execution entry point. Keeping it thin means the decorator and the direct
``execute_once`` API share exactly one execution protocol.
"""

from __future__ import annotations

import functools
import inspect
from collections.abc import Callable
from typing import Any

from .exceptions import AsyncNotSupportedError, InvalidFingerprintError, InvalidKeyError
from .serialization import fingerprint_payload
from .validation import (
    validate_action,
    validate_fingerprint_material,
    validate_key,
    validate_namespace,
)

ExecuteHashed = Callable[..., Any]


def build_once_decorator(
    execute_hashed: ExecuteHashed, default_namespace: str
) -> Callable[..., Callable[[Callable[..., Any]], Callable[..., Any]]]:
    """Build the ``once`` decorator factory bound to an execution function."""

    def once(
        *,
        key: str | Callable[..., str],
        action: str,
        namespace: str | None = None,
        payload: Callable[..., Any] | Any | None = None,
        fingerprint: str | Callable[..., str] | None = None,
        retry_failed: bool = False,
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Protect a function with a persistent idempotency key.

        Args:
            key: A stable string identifying the logical operation, or a callable
                that receives the decorated function's arguments and returns one.
            action: The action name. Part of the uniqueness scope together with the
                key and namespace.
            namespace: Overrides the guard's default namespace.
            payload: Optional callable (or constant) producing the material hashed
                into the payload fingerprint. Defaults to the call's ``args`` and
                ``kwargs``. Supply this when arguments contain values that cannot be
                fingerprinted (connections, clients, file handles).
            fingerprint: Optional stable string (or callable returning one) used
                instead of ``payload``. It is hashed before storage.
            retry_failed: Allow re-running an action whose record is ``FAILED``.
                Defaults to ``False``; only enable it when a retry is safe.

        Raises:
            InvalidActionError: ``action`` is malformed.
            InvalidKeyError: ``key`` is not a string or callable.
            AsyncNotSupportedError: the decorated function is ``async def``.
        """
        validate_action(action)
        resolved_namespace = validate_namespace(
            default_namespace if namespace is None else namespace
        )
        if not isinstance(key, str) and not callable(key):
            raise InvalidKeyError(
                f"key must be a string or a callable returning a string, got {type(key).__name__}"
            )
        if isinstance(key, str):
            validate_key(key)
        if (
            fingerprint is not None
            and not isinstance(fingerprint, str)
            and not callable(fingerprint)
        ):
            raise InvalidFingerprintError(
                "fingerprint must be a string or a callable returning a string"
            )

        def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
            if inspect.iscoroutinefunction(func):
                raise AsyncNotSupportedError(
                    f"{func.__qualname__} is async; agentguard 0.1 supports synchronous "
                    "callbacks only. Move the side effect into a sync function, or call "
                    "the async function yourself and guard the sync boundary."
                )

            signature: inspect.Signature | None
            try:
                signature = inspect.signature(func)
            except (TypeError, ValueError):  # pragma: no cover - unusual callables
                signature = None
            parameter_names = list(signature.parameters) if signature is not None else []
            skip_first = bool(parameter_names) and parameter_names[0] in ("self", "cls")

            def normalized_payload(args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
                """Map the call onto parameter names so f(x) and f(a=x) agree."""
                if signature is None:  # pragma: no cover
                    return {"args": args, "kwargs": kwargs}
                bound = signature.bind(*args, **kwargs)
                bound.apply_defaults()
                arguments = dict(bound.arguments)
                if skip_first:
                    # A decorated method's instance is not part of the logical input,
                    # and is usually not fingerprintable.
                    arguments.pop(parameter_names[0], None)
                return {"arguments": arguments}

            @functools.wraps(func)
            def wrapper(*args: Any, **kwargs: Any) -> Any:
                resolved_key = key(*args, **kwargs) if callable(key) else key
                validate_key(resolved_key)
                if fingerprint is not None:
                    material = (
                        fingerprint(*args, **kwargs) if callable(fingerprint) else fingerprint
                    )
                    fingerprint_hash = fingerprint_payload(validate_fingerprint_material(material))
                else:
                    if payload is None:
                        material = normalized_payload(args, kwargs)
                    elif callable(payload):
                        material = payload(*args, **kwargs)
                    else:
                        material = payload
                    fingerprint_hash = fingerprint_payload(material)
                return execute_hashed(
                    key=resolved_key,
                    action=action,
                    namespace=resolved_namespace,
                    fingerprint_hash=fingerprint_hash,
                    callback=lambda: func(*args, **kwargs),
                    retry_failed=retry_failed,
                )

            wrapper.__agentguard_action__ = action  # type: ignore[attr-defined]
            wrapper.__agentguard_namespace__ = resolved_namespace  # type: ignore[attr-defined]
            return wrapper

        return decorator

    return once
