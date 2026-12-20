from pathlib import Path

import httpx
import pytest
import respx

from lead_research.discovery import BraveSearch, SearchResult, StaticSearch, load_seeds
from lead_research.web import FetchRefused, Page, PoliteFetcher, StaticFetcher, _public_host

UA = "TestBot/1.0 (+https://example.dev/bot)"


def fetcher(**kwargs: object) -> PoliteFetcher:
    return PoliteFetcher(UA, min_interval=0, host_check=lambda host: True, **kwargs)  # type: ignore[arg-type]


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
    hosts = {"a.test": True, "internal.test": False}
    f2 = PoliteFetcher(UA, min_interval=0, host_check=lambda h: hosts[h])
    respx.get("https://a.test/away").mock(
        return_value=httpx.Response(302, headers={"location": "http://internal.test/admin"})
    )
    with pytest.raises(FetchRefused, match="not a public host"):
        await f2.fetch("https://a.test/away")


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
    f = PoliteFetcher(UA, min_interval=0.05, host_check=lambda h: True)
    import time

    start = time.monotonic()
    await f.fetch("https://a.test/p1")
    await f.fetch("https://a.test/p2")
    assert time.monotonic() - start >= 0.1  # robots + two pages, 0.05s apart


def test_public_host_check() -> None:
    assert not _public_host("localhost")
    assert not _public_host("127.0.0.1")
    assert not _public_host("10.0.0.5")
    assert not _public_host("no-such-host.invalid")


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
