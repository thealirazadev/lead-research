import httpx
import pytest
import respx
from pydantic import BaseModel

from teamcore import LLMError, OpenAICompatible, ScriptedLLM

URL = "https://llm.test/v1/chat/completions"


def ok(content: object, **extra: object) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "model": "m",
            "choices": [{"message": {"content": content}}],
            "usage": {"prompt_tokens": 7, "completion_tokens": 3},
            **extra,
        },
    )


def client(**kwargs: object) -> OpenAICompatible:
    return OpenAICompatible("m", base_url="https://llm.test/v1", api_key="k", backoff=0, **kwargs)


@respx.mock
async def test_sends_schema_and_parses_usage() -> None:
    route = respx.post(URL).mock(return_value=ok('{"a": 1}'))
    completion = await client().complete(
        [{"role": "user", "content": "hi"}], agent="t", schema={"type": "object"}
    )
    assert completion.text == '{"a": 1}'
    assert completion.usage.total == 10
    body = route.calls[0].request.read().decode()
    assert '"response_format"' in body and '"json_schema"' in body
    assert route.calls[0].request.headers["authorization"] == "Bearer k"


@respx.mock
async def test_no_schema_when_structured_output_off() -> None:
    route = respx.post(URL).mock(return_value=ok("x"))
    await client(structured_output=False, temperature=None).complete(
        [], agent="t", schema={"type": "object"}
    )
    body = route.calls[0].request.read().decode()
    assert "response_format" not in body and "temperature" not in body


@respx.mock
async def test_retries_rate_limits_then_succeeds() -> None:
    route = respx.post(URL).mock(
        side_effect=[
            httpx.Response(429, headers={"retry-after": "0"}),
            httpx.Response(503),
            ok("fine"),
        ]
    )
    completion = await client().complete([], agent="t")
    assert completion.text == "fine"
    assert route.call_count == 3


@respx.mock
async def test_retries_timeouts_and_gives_up() -> None:
    respx.post(URL).mock(side_effect=httpx.ReadTimeout("slow"))
    with pytest.raises(LLMError, match="gave up after 3 attempts"):
        await client(max_retries=2).complete([], agent="t")


@respx.mock
async def test_transport_errors_are_retried() -> None:
    respx.post(URL).mock(side_effect=[httpx.ConnectError("down"), ok("up")])
    assert (await client().complete([], agent="t")).text == "up"


@respx.mock
async def test_client_errors_fail_fast() -> None:
    route = respx.post(URL).mock(return_value=httpx.Response(401, text="bad key"))
    with pytest.raises(LLMError, match="HTTP 401"):
        await client().complete([], agent="t")
    assert route.call_count == 1


@respx.mock
async def test_content_parts_are_joined() -> None:
    respx.post(URL).mock(
        return_value=ok([{"type": "text", "text": "a"}, {"type": "text", "text": "b"}])
    )
    assert (await client().complete([], agent="t")).text == "ab"


@respx.mock
@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, json={"choices": []}),
        httpx.Response(200, text="not json"),
        ok(
            None,
        ),
        httpx.Response(200, json={"choices": [{"message": {"content": "", "refusal": "no"}}]}),
    ],
)
async def test_bad_shapes_raise(response: httpx.Response) -> None:
    respx.post(URL).mock(return_value=response)
    with pytest.raises(LLMError):
        await client().complete([], agent="t")


@respx.mock
async def test_bad_usage_counts_become_zero() -> None:
    respx.post(URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "x"}}],
                "usage": {"prompt_tokens": "7", "completion_tokens": -1},
            },
        )
    )
    assert (await client().complete([], agent="t")).usage.total == 0


def test_negative_retries_rejected() -> None:
    with pytest.raises(ValueError):
        OpenAICompatible("m", max_retries=-1)


async def test_aclose() -> None:
    await client().aclose()


class Out(BaseModel):
    x: int


async def test_scripted_replays_in_order() -> None:
    llm = ScriptedLLM(
        {"a": [Out(x=1), {"x": 2}, "three", lambda m: {"x": len(m)}, RuntimeError("boom")]}
    )
    assert (await llm.complete([], agent="a")).text == '{"x":1}'
    assert (await llm.complete([], agent="a")).text == '{"x": 2}'
    assert (await llm.complete([], agent="a")).text == "three"
    assert (await llm.complete([{"role": "user", "content": "q"}], agent="a")).text == '{"x": 1}'
    with pytest.raises(RuntimeError):
        await llm.complete([], agent="a")
    with pytest.raises(LLMError, match="no reply left"):
        await llm.complete([], agent="a")
    assert len(llm.calls_for("a")) == 6
