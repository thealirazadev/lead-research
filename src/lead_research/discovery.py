"""Where candidate companies come from: a public search API, or a seed list you provide.

Search goes through an official API (Brave Search) rather than scraping a search engine's result
pages, which their terms forbid. Every candidate is still fetched politely afterwards.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import httpx

from teamcore.http import request

from .models import Candidate


@dataclass(frozen=True)
class SearchResult:
    title: str
    url: str
    snippet: str


class SearchProvider(Protocol):
    async def search(self, query: str, count: int = 10) -> list[SearchResult]: ...


class BraveSearch:
    URL = "https://api.search.brave.com/res/v1/web/search"

    def __init__(self, api_key: str, client: httpx.AsyncClient | None = None) -> None:
        self._client = client or httpx.AsyncClient(timeout=15)
        self._owns_client = client is None
        self._headers = {"X-Subscription-Token": api_key, "Accept": "application/json"}

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def search(self, query: str, count: int = 10) -> list[SearchResult]:
        # Rate limits (429) and server errors are retried with backoff; a bad key fails at once.
        response = await request(
            self._client,
            "GET",
            self.URL,
            service="brave",
            params={"q": query, "count": min(count, 20)},
            headers=self._headers,
        )
        results = response.json().get("web", {}).get("results", [])
        return [
            SearchResult(r.get("title", ""), r["url"], r.get("description", ""))
            for r in results
            if isinstance(r, dict) and isinstance(r.get("url"), str)
        ]


class StaticSearch:
    """Canned results keyed by query; for tests and offline demos."""

    def __init__(self, results: dict[str, list[SearchResult]]) -> None:
        self.results = results
        self.queries: list[str] = []

    async def search(self, query: str, count: int = 10) -> list[SearchResult]:
        self.queries.append(query)
        return self.results.get(query, [])[:count]


def load_seeds(path: str | Path) -> list[Candidate]:
    """A JSON list of {name, domain} or a text file with one domain per line."""
    text = Path(path).read_text(encoding="utf-8")
    if text.lstrip().startswith("["):
        return [Candidate(found_at=str(path), **item) for item in json.loads(text)]
    return [
        Candidate(name=line.strip(), domain=line.strip(), found_at=str(path))
        for line in text.splitlines()
        if line.strip() and not line.startswith("#")
    ]
