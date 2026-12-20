"""HTTP calls to third-party APIs (Shopify, HubSpot, job boards, search) with retries.

Rate limits (429), server errors and timeouts are retried with exponential backoff and jitter,
honouring ``Retry-After``. Other client errors fail at once with the status and a short body, so
a bad token or a wrong id is visible immediately instead of after a minute of retries.
"""

from __future__ import annotations

import asyncio
import random
from typing import Any

import httpx

RETRY_STATUSES = frozenset({408, 425, 429, 500, 502, 503, 504})


class IntegrationError(Exception):
    def __init__(self, service: str, message: str, status: int | None = None) -> None:
        super().__init__(f"{service}: {message}")
        self.service = service
        self.status = status


def _delay(attempt: int, backoff: float, response: httpx.Response | None) -> float:
    if response is not None:
        try:
            return min(float(response.headers.get("retry-after", "")), 60.0)
        except ValueError:
            pass
    return float(backoff * (2**attempt) * (0.5 + random.random()))  # noqa: S311


async def request(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    service: str,
    max_retries: int = 3,
    backoff: float = 0.5,
    **kwargs: Any,
) -> httpx.Response:
    last = "no attempt made"
    for attempt in range(max_retries + 1):
        response: httpx.Response | None = None
        try:
            response = await client.request(method, url, **kwargs)
        except httpx.TimeoutException as exc:
            last = f"timeout: {exc}"
        except httpx.TransportError as exc:
            last = f"transport error: {exc}"
        else:
            if response.status_code < 400:
                return response
            last = f"HTTP {response.status_code}: {response.text[:300]}"
            if response.status_code not in RETRY_STATUSES:
                raise IntegrationError(service, last, response.status_code)
        if attempt < max_retries:
            await asyncio.sleep(_delay(attempt, backoff, response))
    status = response.status_code if response is not None else None
    raise IntegrationError(service, f"gave up after {max_retries + 1} attempts ({last})", status)
