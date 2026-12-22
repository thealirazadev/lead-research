import gzip
from pathlib import Path

import httpx
import pytest
import respx

from lead_research.discovery import BraveSearch, SearchResult, StaticSearch, load_seeds
from lead_research.web import (
    FetchRefused,
    HostRefused,
    Page,
    PoliteFetcher,
    StaticFetcher,
    public_address,
)

UA = "TestBot/1.0 (+https://example.dev/bot)"


async def unpinned(host: str) -> str | None:
    """Allow every host and connect by name, so respx can match the URLs."""
    return None


def fetcher(**kwargs: object) -> PoliteFetcher:
    return PoliteFetcher(UA, min_interval=0, resolver=unpinned, **kwargs)  # type: ignore[arg-type]


def html(body: str) -> httpx.Response:
    return httpx.Response(
        200, text=f"<html><body>{body}</body></html>", headers={"content-type": "text/html"}
    )


def test_page_extracts_text_links_and_emails() -> None:
    page = Page(
        "https://a.test/x/",
        "<script>var x='hidden'</script><h1>Title</h1><p>Hello   world</p>"
        '<a href="../about">About</a><a href="mailto:hi@a.test?subject=x">Mail</a>',
    )
    assert page.text == "Title\nHello world About Mail"
    assert "hidden" not in page.text
    assert page.links == ["https://a.test/about"] and page.emails == ["hi@a.test"]
    encoded = Page("https://a.test/", '<a href="mailto:sales%40a.test,%20hello@a.test">x</a>')
    assert encoded.emails == ["sales@a.test", "hello@a.test"]
    written = Page(
        "https://a.test/",
        '<p>Write to hello@a.test.</p><a href="mailto:hello@a.test">Mail</a><p>or sales@a.test</p>',
    )
    assert written.emails == ["hello@a.test", "sales@a.test"]


def test_user_agent_must_identify() -> None:
    with pytest.raises(ValueError):
        PoliteFetcher("bot")


@respx.mock
async def test_robots_rules() -> None:
    respx.get("https://a.test/robots.txt").mock(
        return_value=httpx.Response(200, text="User-agent: *\nDisallow: /private\n")
    )
    respx.get("https://a.test/").mock(return_value=html("<p>home</p>"))
    f = fetcher()
    assert "home" in (await f.fetch("https://a.test/")).text
    with pytest.raises(FetchRefused, match="robots"):
        await f.fetch("https://a.test/private/x")
    await f.aclose()


@respx.mock
async def test_missing_robots_allows_but_server_error_refuses() -> None:
    respx.get("https://open.test/robots.txt").mock(return_value=httpx.Response(404))
    respx.get("https://open.test/").mock(return_value=html("ok"))
    respx.get("https://down.test/robots.txt").mock(return_value=httpx.Response(503))
    respx.get("https://err.test/robots.txt").mock(side_effect=httpx.ConnectError("x"))
    f = fetcher()
    assert await f.allowed("https://open.test/")
    await f.fetch("https://open.test/")
    assert not await f.allowed("https://down.test/")
    assert not await f.allowed("https://err.test/")


@respx.mock
async def test_rate_limited_robots_keeps_out() -> None:
    respx.get("https://busy.test/robots.txt").mock(return_value=httpx.Response(429))
    page = respx.get("https://busy.test/").mock(return_value=html("ok"))
    f = fetcher()
    with pytest.raises(FetchRefused, match="robots"):
        await f.fetch("https://busy.test/")
    assert not page.called
    await f.aclose()


@respx.mock
async def test_redirects_are_rechecked() -> None:
    respx.get("https://a.test/robots.txt").mock(return_value=httpx.Response(404))
    respx.get("https://a.test/").mock(
        return_value=httpx.Response(301, headers={"location": "/home"})
    )
    respx.get("https://a.test/home").mock(return_value=html("landed"))
    respx.get("https://a.test/loop").mock(
        return_value=httpx.Response(302, headers={"location": "/loop"})
    )
    f = fetcher()
    assert "landed" in (await f.fetch("https://a.test/")).text
    with pytest.raises(FetchRefused, match="redirects"):
        await f.fetch("https://a.test/loop")

    async def only_public(host: str) -> str | None:
        if host == "internal.test":
            raise HostRefused(f"{host} is not a public host")
        return None

    f2 = PoliteFetcher(UA, min_interval=0, resolver=only_public)
    respx.get("https://a.test/away").mock(
        return_value=httpx.Response(302, headers={"location": "http://internal.test/admin"})
    )
    with pytest.raises(FetchRefused, match="not a public host"):
        await f2.fetch("https://a.test/away")


@respx.mock
async def test_robots_redirects_are_followed() -> None:
    respx.get("https://moved.test/robots.txt").mock(
        return_value=httpx.Response(301, headers={"location": "https://www.moved.test/robots.txt"})
    )
    respx.get("https://www.moved.test/robots.txt").mock(
        return_value=httpx.Response(200, text="User-agent: *\nDisallow: /private\n")
    )
    respx.get("https://loop.test/robots.txt").mock(
        return_value=httpx.Response(302, headers={"location": "/robots.txt"})
    )
    respx.get("https://bare.test/robots.txt").mock(return_value=httpx.Response(302))
    f = fetcher()
    assert await f.allowed("https://moved.test/")
    assert not await f.allowed("https://moved.test/private/x")
    assert not await f.allowed("https://loop.test/")
    assert not await f.allowed("https://bare.test/")


@respx.mock
async def test_compressed_pages_are_decoded_once() -> None:
    respx.get("https://gz.test/robots.txt").mock(
        return_value=httpx.Response(
            200,
            content=gzip.compress(b"User-agent: *\nDisallow: /private\n"),
            headers={"content-encoding": "gzip", "content-type": "text/plain"},
        )
    )
    respx.get("https://gz.test/").mock(
        return_value=httpx.Response(
            200,
            content=gzip.compress(b"<html><body><p>compressed home</p></body></html>"),
            headers={"content-encoding": "gzip", "content-type": "text/html"},
        )
    )
    f = fetcher()
    assert "compressed home" in (await f.fetch("https://gz.test/")).text
    assert not await f.allowed("https://gz.test/private/x")


@respx.mock
async def test_refusals() -> None:
    respx.get("https://a.test/robots.txt").mock(return_value=httpx.Response(404))
    respx.get("https://a.test/big").mock(return_value=httpx.Response(200, content=b"x" * 50))
    respx.get("https://a.test/pdf").mock(
        return_value=httpx.Response(
            200, content=b"%PDF", headers={"content-type": "application/pdf"}
        )
    )
    respx.get("https://a.test/gone").mock(return_value=httpx.Response(404))
    f = fetcher(max_bytes=10)
    with pytest.raises(FetchRefused, match="larger"):
        await f.fetch("https://a.test/big")
    with pytest.raises(FetchRefused):
        await fetcher().fetch("https://a.test/pdf")
    with pytest.raises(FetchRefused, match="404"):
        await fetcher().fetch("https://a.test/gone")
    for url in ("ftp://a.test/", "https://user:pw@a.test/", "/relative"):
        with pytest.raises(FetchRefused):
            await fetcher().fetch(url)


@respx.mock
async def test_rate_limit_waits_between_requests() -> None:
    respx.get("https://a.test/robots.txt").mock(return_value=httpx.Response(404))
    respx.get(url__regex=r"https://a.test/p\d").mock(return_value=html("p"))
    f = PoliteFetcher(UA, min_interval=0.05, resolver=unpinned)
    import time

    start = time.monotonic()
    await f.fetch("https://a.test/p1")
    await f.fetch("https://a.test/p2")
    assert time.monotonic() - start >= 0.1  # robots + two pages, 0.05s apart


@pytest.mark.parametrize(
    "host", ["localhost", "127.0.0.1", "10.0.0.5", "169.254.169.254", "::1", "no-such-host.invalid"]
)
async def test_public_address_refuses_private_hosts(host: str) -> None:
    with pytest.raises(FetchRefused):
        await public_address(host)


async def test_public_address_returns_the_checked_address() -> None:
    assert await public_address("8.8.8.8") == "8.8.8.8"


@respx.mock
async def test_connection_is_pinned_to_the_checked_address() -> None:
    """DNS rebinding: the request goes to the address that was checked, not a fresh lookup."""
    robots = respx.get("https://203.0.113.7/robots.txt").mock(return_value=httpx.Response(404))
    page = respx.get("https://203.0.113.7/about").mock(return_value=html("about"))
    v6 = respx.get("http://[2001:db8::1]:8080/").mock(return_value=html("six"))

    async def checked(host: str) -> str | None:
        return {"shop.test": "203.0.113.7", "six.test": "2001:db8::1"}[host]

    f = PoliteFetcher(UA, min_interval=0, resolver=checked)
    fetched = await f.fetch("https://shop.test/about")
    assert fetched.url == "https://shop.test/about" and "about" in fetched.text
    sent = page.calls[0].request
    assert sent.headers["host"] == "shop.test" and robots.called
    assert sent.extensions["sni_hostname"] == "shop.test"
    respx.get("http://[2001:db8::1]:8080/robots.txt").mock(return_value=httpx.Response(404))
    await f.fetch("http://six.test:8080/")
    assert v6.calls[0].request.headers["host"] == "six.test:8080"
    assert "sni_hostname" not in v6.calls[0].request.extensions


async def test_static_fetcher() -> None:
    f = StaticFetcher({"https://a.test/": "<p>x</p>"})
    assert (await f.fetch("https://a.test/")).text == "x"
    with pytest.raises(FetchRefused):
        await f.fetch("https://a.test/nope")


@respx.mock
async def test_brave_search() -> None:
    route = respx.get(BraveSearch.URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "web": {
                    "results": [
                        {"title": "A", "url": "https://a.test", "description": "d"},
                        {"bad": 1},
                    ]
                }
            },
        )
    )
    results = await BraveSearch("key").search("q", count=50)
    assert results == [SearchResult("A", "https://a.test", "d")]
    assert route.calls[0].request.headers["x-subscription-token"] == "key"
    assert route.calls[0].request.url.params["count"] == "20"


async def test_static_search() -> None:
    s = StaticSearch({"q": [SearchResult("a", "u", "s")]})
    assert len(await s.search("q")) == 1 and await s.search("other") == []


def test_load_seeds(tmp_path: Path) -> None:
    text = tmp_path / "s.txt"
    text.write_text("# comment\nhttps://www.A.test/shop\n\nb.test\n")
    assert [c.domain for c in load_seeds(text)] == ["a.test", "b.test"]
    js = tmp_path / "s.json"
    js.write_text('[{"name": "Acme", "domain": "acme.test"}]')
    assert load_seeds(js)[0].name == "Acme"
