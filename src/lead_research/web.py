"""Polite, public-only fetching.

* Only http(s) on public addresses: hosts that resolve to private, loopback or link-local
  addresses are refused, so a crafted search result cannot reach internal services.
* robots.txt is honoured for our user agent; a robots file that cannot be read means "don't".
* One request per host per ``min_interval`` seconds, a size cap, and a timeout.
* Pages behind a login are never requested; we have no credentials and send no cookies.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
import time
from collections.abc import Callable
from html.parser import HTMLParser
from typing import Protocol
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx


class FetchRefused(Exception):
    """The URL is not ours to fetch (robots, private address, scheme, size)."""


class _Text(HTMLParser):
    SKIP = frozenset({"script", "style", "noscript", "svg", "template"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.links: list[str] = []
        self.emails: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self.SKIP:
            self._skip += 1
        if tag in {"a", "span", "td", "th"}:
            self.parts.append(" ")
        if tag == "a":
            href = dict(attrs).get("href") or ""
            if href.lower().startswith("mailto:"):
                self.emails.append(href[7:].split("?")[0].strip())
            elif href:
                self.links.append(href)
        if tag in {"p", "br", "div", "li", "h1", "h2", "h3", "section"}:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self.SKIP and self._skip:
            self._skip -= 1

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.parts.append(data)


class Page:
    def __init__(self, url: str, html: str) -> None:
        parser = _Text()
        parser.feed(html)
        self.url = url
        lines = (" ".join(line.split()) for line in "".join(parser.parts).splitlines())
        self.text = "\n".join(line for line in lines if line)
        self.links = [urljoin(url, link) for link in parser.links]
        self.emails = parser.emails


class Fetcher(Protocol):
    async def fetch(self, url: str) -> Page: ...


class StaticFetcher:
    """Serves HTML from a dict; for tests, evals and offline demos."""

    def __init__(self, pages: dict[str, str]) -> None:
        self.pages = pages
        self.requested: list[str] = []

    async def fetch(self, url: str) -> Page:
        self.requested.append(url)
        if url not in self.pages:
            raise FetchRefused(f"{url} returned HTTP 404")
        return Page(url, self.pages[url])


def _public_host(host: str) -> bool:
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return False
    for info in infos:
        address = ipaddress.ip_address(info[4][0])
        if not address.is_global:
            return False
    return bool(infos)


class PoliteFetcher:
    def __init__(
        self,
        user_agent: str,
        *,
        min_interval: float = 2.0,
        timeout: float = 15.0,
        max_bytes: int = 2_000_000,
        client: httpx.AsyncClient | None = None,
        host_check: Callable[[str], bool] = _public_host,
    ) -> None:
        if "+" not in user_agent and "@" not in user_agent:
            raise ValueError(
                "user agent must say how to reach you, e.g. 'LeadBot/1.0 (+https://...)'"
            )
        self.user_agent = user_agent
        self.min_interval = min_interval
        self.max_bytes = max_bytes
        self._client = client or httpx.AsyncClient(
            timeout=timeout, follow_redirects=False, headers={"User-Agent": user_agent}
        )
        self._host_check = host_check
        self._robots: dict[str, RobotFileParser | None] = {}
        self._last: dict[str, float] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def aclose(self) -> None:
        await self._client.aclose()

    def _check_url(self, url: str) -> str:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise FetchRefused(f"not an http(s) URL: {url}")
        if parts.username or parts.password:
            raise FetchRefused("URLs with credentials are not fetched")
        if not self._host_check(parts.hostname):
            raise FetchRefused(f"{parts.hostname} is not a public host")
        return f"{parts.scheme}://{parts.netloc}"

    async def _wait_turn(self, origin: str) -> None:
        lock = self._locks.setdefault(origin, asyncio.Lock())
        async with lock:
            wait = self._last.get(origin, 0.0) + self.min_interval - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            self._last[origin] = time.monotonic()

    async def _get(self, url: str) -> httpx.Response:
        origin = self._check_url(url)
        await self._wait_turn(origin)
        async with self._client.stream("GET", url) as response:
            body = b""
            async for chunk in response.aiter_bytes():
                body += chunk
                if len(body) > self.max_bytes:
                    raise FetchRefused(f"{url} is larger than {self.max_bytes} bytes")
            return httpx.Response(response.status_code, headers=response.headers, content=body)

    async def _load_robots(self, origin: str) -> RobotFileParser | None:
        """The site's robots rules, or None when they cannot be read (treated as "keep out")."""
        try:
            response = await self._get(f"{origin}/robots.txt")
        except (httpx.HTTPError, FetchRefused):
            return None
        if response.status_code in (401, 403) or response.status_code >= 500:
            return None
        parser = RobotFileParser()
        # A missing robots file (404) allows everything.
        parser.parse([] if response.status_code >= 400 else response.text.splitlines())
        return parser

    async def allowed(self, url: str) -> bool:
        origin = self._check_url(url)
        if origin not in self._robots:
            self._robots[origin] = await self._load_robots(origin)
        robots = self._robots[origin]
        return robots is not None and robots.can_fetch(self.user_agent, url)

    async def fetch(self, url: str, max_redirects: int = 3) -> Page:
        """Fetch one page. Redirects are followed by hand so every hop is checked again."""
        for _ in range(max_redirects + 1):
            if not await self.allowed(url):
                raise FetchRefused(f"robots.txt disallows {url}")
            response = await self._get(url)
            location = response.headers.get("location")
            if response.status_code not in (301, 302, 303, 307, 308) or not location:
                break
            url = urljoin(url, location)
        else:
            raise FetchRefused(f"more than {max_redirects} redirects")
        if response.status_code != 200:
            raise FetchRefused(f"{url} returned HTTP {response.status_code}")
        if "html" not in response.headers.get("content-type", "text/html"):
            raise FetchRefused(f"{url} is not an HTML page")
        return Page(url, response.text)
