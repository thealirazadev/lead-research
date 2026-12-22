"""Polite, public-only fetching.

* Only http(s) on public addresses: hosts that resolve to private, loopback or link-local
  addresses are refused, so a crafted search result cannot reach internal services. The host is
  resolved once and the connection goes to that checked address (TLS still verifies the real
  host name), so a DNS answer that changes between the check and the request (DNS rebinding)
  can't redirect it.
* robots.txt is honoured for our user agent, following its redirects; a robots file that cannot
  be read means "don't".
* One request per host per ``min_interval`` seconds, a size cap, and a timeout.
* Pages behind a login are never requested; we have no credentials and send no cookies.
"""

from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
import time
from collections.abc import Awaitable, Callable
from html.parser import HTMLParser
from typing import Protocol
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

import httpx

REDIRECTS = frozenset({301, 302, 303, 307, 308})
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


class FetchRefused(Exception):
    """The URL is not ours to fetch (robots, private address, scheme, size)."""


class HostRefused(FetchRefused):
    """The host is not public (or doesn't resolve): never fetched, robots.txt included."""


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
                addresses = unquote(href[7:].split("?")[0]).split(",")
                self.emails += [a.strip() for a in addresses if a.strip()]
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
        # Linked (mailto:) addresses, then any written out in the visible text: "Write to
        # hello@acme.com" publishes an address as plainly as a link does.
        written = (m.rstrip(".") for m in _EMAIL.findall(self.text))
        self.emails = list(dict.fromkeys([*parser.emails, *written]))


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


Resolver = Callable[[str], Awaitable[str | None]]


async def public_address(host: str) -> str | None:
    """The address to connect to for ``host``, after checking that every address it resolves to
    is public. Raises FetchRefused otherwise."""
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise HostRefused(f"{host} does not resolve") from exc
    addresses = [str(info[4][0]) for info in infos]
    if not addresses or not all(ipaddress.ip_address(a).is_global for a in addresses):
        raise HostRefused(f"{host} is not a public host")
    return addresses[0]


class PoliteFetcher:
    def __init__(
        self,
        user_agent: str,
        *,
        min_interval: float = 2.0,
        timeout: float = 15.0,
        max_bytes: int = 2_000_000,
        client: httpx.AsyncClient | None = None,
        resolver: Resolver = public_address,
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
        self._resolve = resolver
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
        parts = urlsplit(url)
        host = parts.hostname or ""
        address = await self._resolve(host)
        target, headers, extensions = url, {}, {}
        if address and address != host:  # connect to the address that was checked
            pinned = f"[{address}]" if ":" in address else address
            netloc = f"{pinned}:{parts.port}" if parts.port else pinned
            target = urlunsplit(parts._replace(netloc=netloc))
            headers["Host"] = parts.netloc
            if parts.scheme == "https":
                extensions["sni_hostname"] = host  # TLS verifies the certificate for the host
        await self._wait_turn(origin)
        async with self._client.stream(
            "GET", target, headers=headers, extensions=extensions
        ) as response:
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body += chunk
                if len(body) > self.max_bytes:
                    raise FetchRefused(f"{url} is larger than {self.max_bytes} bytes")
            # The body is already decoded: drop the headers that would make httpx decode it again.
            kept = [
                (name, value)
                for name, value in response.headers.multi_items()
                if name.lower() not in ("content-encoding", "content-length")
            ]
            return httpx.Response(response.status_code, headers=kept, content=bytes(body))

    async def _load_robots(self, origin: str) -> RobotFileParser | None:
        """The site's robots rules, or None when they cannot be read (treated as "keep out")."""
        url = f"{origin}/robots.txt"
        try:
            for _ in range(5):  # RFC 9309: follow at least five redirects
                response = await self._get(url)
                location = response.headers.get("location")
                if response.status_code not in REDIRECTS or not location:
                    break
                url = urljoin(url, location)
            else:
                return None
        except HostRefused:
            raise
        except (httpx.HTTPError, FetchRefused):
            return None
        # Forbidden, rate limited (429: the site asks us to back off) or broken: keep out.
        if response.status_code in (401, 403, 429) or response.status_code >= 500:
            return None
        if 300 <= response.status_code < 400:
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
            if response.status_code not in REDIRECTS or not location:
                break
            url = urljoin(url, location)
        else:
            raise FetchRefused(f"more than {max_redirects} redirects")
        if response.status_code != 200:
            raise FetchRefused(f"{url} returned HTTP {response.status_code}")
        if "html" not in response.headers.get("content-type", "text/html"):
            raise FetchRefused(f"{url} is not an HTML page")
        return Page(url, response.text)
