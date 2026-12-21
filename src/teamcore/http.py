"""HTTP calls to third-party APIs (models, Shopify, HubSpot, job boards, search) with retries.

One retry policy for every outbound call. Rate limits (429), overload and server errors, timeouts
and dropped connections are retried with exponential backoff and jitter, honouring
``Retry-After``. Other client errors fail at once with the status and a short body, so a bad token
or a wrong id is visible immediately instead of after a minute of retries.

Retrying is only safe when sending the request twice does no harm. ``GET``, ``HEAD``, ``PUT``,
``DELETE`` and ``OPTIONS`` are idempotent by definition. A ``POST`` that creates something (a CRM
record, a note, a pull request) is not: after a timeout or a 5xx the server may already have done
it. Such calls are retried only when the request provably never took effect: the connection was
never made, or the server answered 429 (refused before doing anything). Pass ``idempotent=True``
for a ``POST`` that is safe to repeat, such as a search, a GraphQL read or a model call.
"""

from __future__ import annotations

import asyncio
import random
from contextlib import AbstractAsyncContextManager, nullcontext
from typing import Any

import httpx

RETRY_STATUSES = frozenset({408, 425, 429, 500, 502, 503, 504})
IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "PUT", "DELETE", "OPTIONS"})
# Failures after which a non-idempotent request certainly did not reach the server's logic.
_NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
MAX_RETRY_AFTER = 60.0


class IntegrationError(Exception):
    def __init__(self, service: str, message: str, status: int | None = None) -> None:
        super().__init__(f"{service}: {message}")
        self.service = service
        self.status = status


def backoff_delay(attempt: int, backoff: float, response: httpx.Response | None = None) -> float:
    """``Retry-After`` when the server sent one (capped), else exponential backoff with jitter."""
    if response is not None:
        try:
            return max(0.0, min(float(response.headers.get("retry-after", "")), MAX_RETRY_AFTER))
        except ValueError:
            pass
    return float(backoff * (2**attempt) * (0.5 + random.random()))  # noqa: S311


def _retryable(
    exc: Exception | None,
    response: httpx.Response | None,
    idempotent: bool,
    statuses: frozenset[int],
) -> bool:
    if response is not None:
        if response.status_code not in statuses:
            return False
        return idempotent or response.status_code == 429
    return idempotent or isinstance(exc, _NOT_SENT)


async def request(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    service: str,
    max_retries: int = 3,
    backoff: float = 0.5,
    idempotent: bool | None = None,
    retry_statuses: frozenset[int] = RETRY_STATUSES,
    slot: AbstractAsyncContextManager[Any] | None = None,
    **kwargs: Any,
) -> httpx.Response:
    """Send one request with the shared retry policy and return the first 2xx/3xx response.

    ``slot`` (for example an ``asyncio.Semaphore``) is held only while a request is in flight,
    never during a backoff sleep, so a concurrency cap isn't eaten by waiting.
    """
    if max_retries < 0:
        raise ValueError("max_retries must be >= 0")
    safe = method.upper() in IDEMPOTENT_METHODS if idempotent is None else idempotent
    last = "no attempt made"
    status: int | None = None
    for attempt in range(max_retries + 1):
        response: httpx.Response | None = None
        error: Exception | None = None
        try:
            async with slot if slot is not None else nullcontext():
                response = await client.request(method, url, **kwargs)
        except httpx.TimeoutException as exc:
            error, last = exc, f"timeout: {exc}"
        except httpx.TransportError as exc:
            error, last = exc, f"transport error: {exc}"
        else:
            if response.status_code < 400:
                return response
            status = response.status_code
            last = f"HTTP {status}: {response.text[:300]}"
        if not _retryable(error, response, safe, retry_statuses):
            if response is not None and response.status_code not in retry_statuses:
                raise IntegrationError(service, last, status)
            raise IntegrationError(service, f"not retried, may have been applied ({last})", status)
        if attempt < max_retries:
            await asyncio.sleep(backoff_delay(attempt, backoff, response))
    raise IntegrationError(service, f"gave up after {max_retries + 1} attempts ({last})", status)
