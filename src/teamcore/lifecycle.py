"""Closing what a service opened (HTTP clients, stores, engines) when it shuts down."""

from __future__ import annotations

import inspect
from typing import Any


async def close(*resources: Any) -> None:
    """Call the first of ``aclose``, ``close`` or ``dispose`` each resource has, in order.
    Objects with none of them are skipped, so callers can pass whatever they hold."""
    for resource in resources:
        for method in ("aclose", "close", "dispose"):
            closer = getattr(resource, method, None)
            if callable(closer):
                result = closer()
                if inspect.isawaitable(result):
                    await result
                break
