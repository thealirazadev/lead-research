import asyncio
import time
from pathlib import Path

import httpx
import pytest
import respx
from opentelemetry import metrics, trace
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic import BaseModel
from sqlalchemy import Engine

from teamcore import (
    Agent,
    FixedLLM,
    IntegrationError,
    LLMError,
    LLMSettings,
    MemoryExporter,
    MemoryRateLimiter,
    OpenAICompatible,
    RunContext,
    ScriptedLLM,
    SecretError,
    SQLRateLimiter,
    Tracer,
    coerce_engine,
    configure,
    database_url,
    is_postgres,
    make_engine,
    metrics_,
    ping,
    require,
    secret,
)
from teamcore import http as team_http
from teamcore.db import env_int, normalise_url


def test_secret_files_win(tmp_path: Path) -> None:
    file = tmp_path / "key"
    file.write_text("from-file\n")
    env = {"API_KEY": "from-env", "API_KEY_FILE": str(file)}
    assert secret("API_KEY", env) == "from-file"
    assert secret("API_KEY", {"API_KEY": " x "}) == "x"
    assert secret("API_KEY", {}) is None
    with pytest.raises(SecretError, match="cannot be read"):
        secret("API_KEY", {"API_KEY_FILE": str(tmp_path / "missing")})
    with pytest.raises(SecretError, match="not set"):
        require("API_KEY", {})
    assert require("API_KEY", env) == "from-file"


def test_llm_settings_read_key_files(tmp_path: Path) -> None:
    file = tmp_path / "k"
    file.write_text("sk-file")
    settings = LLMSettings.from_env({"LLM_API_KEY_FILE": str(file), "LLM_MAX_CONCURRENCY": "3"})
    assert settings.api_key is not None and settings.api_key.get_secret_value() == "sk-file"
    assert settings.max_concurrency == 3


def test_urls_and_engines(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert normalise_url("postgres://u:p@h/db") == "postgresql+psycopg://u:p@h/db"
    assert normalise_url("postgresql://h/db") == "postgresql+psycopg://h/db"
    assert normalise_url(":memory:") == "sqlite://"
    assert normalise_url("var/a.db").startswith("sqlite:////")
    monkeypatch.setenv("DATABASE_URL", "postgres://h/db")
    assert database_url("sqlite://") == "postgresql+psycopg://h/db"
    monkeypatch.delenv("DATABASE_URL")
    assert database_url("sqlite://") == "sqlite://"
    engine = make_engine(str(tmp_path / "nested" / "x.db"))
    assert ping(engine) and not is_postgres(engine)
    engine.dispose()
    owned, created = coerce_engine(None)
    same, created_again = coerce_engine(owned)
    assert created and not created_again and same is owned
    assert not ping(make_engine("postgresql://nobody@127.0.0.1:1/none"))
    monkeypatch.setenv("POOL", "7")
    assert env_int("POOL", 1) == 7 and env_int("MISSING", 2) == 2


def test_memory_rate_limiter() -> None:
    limiter = MemoryRateLimiter(rate=2, per=60)
    assert limiter.hit("a").allowed and limiter.hit("a").allowed
    blocked = limiter.hit("a")
    assert not blocked.allowed and blocked.retry_after >= 1
    assert limiter.hit("b").allowed


def test_sql_rate_limiter(engine: Engine) -> None:
    limiter = SQLRateLimiter(engine, limit=2, window=60)
    now = 1_000_040.0  # 20s into a 60s window
    assert limiter.hit("k", now).remaining == 1
    assert limiter.hit("k", now).allowed
    third = limiter.hit("k", now)
    assert not third.allowed and third.retry_after == 40
    assert limiter.hit("k", now + 60).allowed  # next window
    assert limiter.hit("other", now).allowed
    with pytest.raises(ValueError):
        SQLRateLimiter(engine, limit=0)
    SQLRateLimiter(None, limit=1).close()


@respx.mock
async def test_http_retries_and_errors() -> None:
    route = respx.get("https://api.test/x").mock(
        side_effect=[
            httpx.Response(429, headers={"retry-after": "0"}),
            httpx.ConnectError("x"),
            httpx.Response(200, json={"ok": True}),
        ]
    )
    async with httpx.AsyncClient() as client:
        response = await team_http.request(
            client, "GET", "https://api.test/x", service="t", backoff=0
        )
        assert response.json() == {"ok": True} and route.call_count == 3
        respx.get("https://api.test/bad").mock(return_value=httpx.Response(401, text="no"))
        with pytest.raises(IntegrationError, match="HTTP 401") as info:
            await team_http.request(client, "GET", "https://api.test/bad", service="t", backoff=0)
        assert info.value.status == 401 and info.value.service == "t"
        respx.get("https://api.test/slow").mock(side_effect=httpx.ReadTimeout("slow"))
        with pytest.raises(IntegrationError, match="gave up"):
            await team_http.request(
                client, "GET", "https://api.test/slow", service="t", backoff=0, max_retries=1
            )


async def test_concurrency_cap() -> None:
    active = peak = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.02)
        active -= 1
        return httpx.Response(200, json={"choices": [{"message": {"content": "x"}}]})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    llm = OpenAICompatible("m", base_url="https://llm.test/v1", max_concurrency=2, client=client)
    await asyncio.gather(*(llm.complete([], agent="a") for _ in range(6)))
    assert peak == 2
    with pytest.raises(ValueError):
        OpenAICompatible("m", max_concurrency=0)
    await llm.aclose()


async def test_fixed_llm() -> None:
    class Out(BaseModel):
        x: int

    llm = FixedLLM({"a": {"x": 1}}, delay=0.001)
    for _ in range(3):
        assert (await llm.complete([], agent="a")).text == '{"x": 1}'
    with pytest.raises(LLMError):
        await llm.complete([], agent="b")


def test_configure_without_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    import teamcore.telemetry as telemetry

    monkeypatch.setattr(telemetry, "_configured", False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    assert configure("svc") is False


async def test_otel_spans_and_metrics(monkeypatch: pytest.MonkeyPatch) -> None:
    import teamcore.telemetry as telemetry

    spans = InMemorySpanExporter()
    reader = InMemoryMetricReader()
    monkeypatch.setattr(telemetry, "_configured", False)
    monkeypatch.setattr(trace, "_TRACER_PROVIDER_SET_ONCE", trace.Once())
    monkeypatch.setattr(metrics._internal, "_METER_PROVIDER_SET_ONCE", metrics._internal.Once())
    assert configure("svc", span_processors=[SimpleSpanProcessor(spans)], metric_readers=[reader])
    assert configure("svc")  # second call is a no-op
    metrics_.reset()

    class Out(BaseModel):
        x: int

    memory = MemoryExporter()
    tracer = Tracer(memory, service="svc")
    llm = ScriptedLLM({"a": ["bad", {"x": 1}], "b": [LLMError("down")]})
    ctx = RunContext(llm, tracer)
    with tracer.span("run", who="jane@example.com", data={"k": 1}):
        await Agent("a", "do", Out).run(ctx, "x")
        with pytest.raises(LLMError):
            await Agent("b", "do", Out).run(ctx, "x")
    metrics_.event("escalated", topic="billing")

    finished = {s.name: s for s in spans.get_finished_spans()}
    assert set(finished) == {"run", "agent.a", "agent.b"}
    assert finished["run"].attributes["who"] == "[email]"
    assert finished["run"].attributes["data"] == '{"k": 1}'
    assert finished["agent.b"].status.status_code.name == "ERROR"
    ours = {s.name: s for s in memory.spans}
    assert ours["agent.a"].trace_id == f"{finished['agent.a'].context.trace_id:032x}"
    assert ours["agent.a"].parent_id == ours["run"].span_id

    data = reader.get_metrics_data()
    points: dict[str, list[tuple[dict[str, object], float]]] = {}
    for resource in data.resource_metrics:
        for scope in resource.scope_metrics:
            for metric in scope.metrics:
                for point in metric.data.data_points:
                    value = getattr(point, "value", None)
                    if value is None:
                        value = point.count
                    points.setdefault(metric.name, []).append((dict(point.attributes), value))
    outcomes = {(a["agent"], a["outcome"]): v for a, v in points["llm.calls"]}
    assert outcomes == {("a", "invalid"): 1, ("a", "ok"): 1, ("b", "error"): 1}
    assert ({"event": "escalated", "topic": "billing"}, 1) in points["events"]
    assert any(a == {"agent": "a"} and v == 2 for a, v in points["llm.duration"])
    tokens = {(a["agent"], a["direction"]): v for a, v in points["llm.tokens"]}
    assert tokens[("a", "input")] == 10
    metrics_.reset()


def test_tracer_without_otel() -> None:
    memory = MemoryExporter()
    with Tracer(memory, otel=False).span("x"):
        time.sleep(0)
    assert len(memory.spans[0].trace_id) == 32


def test_configure_with_otlp_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    import teamcore.telemetry as telemetry

    monkeypatch.setattr(telemetry, "_configured", False)
    monkeypatch.setattr(trace, "_TRACER_PROVIDER_SET_ONCE", trace.Once())
    monkeypatch.setattr(metrics._internal, "_METER_PROVIDER_SET_ONCE", metrics._internal.Once())
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:9")
    monkeypatch.setenv("OTEL_SERVICE_NAME", "custom")
    assert configure("svc")
    provider = trace.get_tracer_provider()
    assert provider.resource.attributes["service.name"] == "custom"  # type: ignore[attr-defined]
    provider.shutdown()  # type: ignore[attr-defined]
    meter_provider = metrics.get_meter_provider()
    meter_provider.shutdown(timeout_millis=1000)  # type: ignore[attr-defined]
    metrics_.reset()


@respx.mock
async def test_posts_are_not_retried_once_they_may_have_applied() -> None:
    created = respx.post("https://api.test/notes").mock(
        side_effect=[httpx.ReadTimeout("slow"), httpx.Response(201, json={"id": 1})]
    )
    async with httpx.AsyncClient() as client:
        with pytest.raises(IntegrationError, match="may have been applied"):
            await team_http.request(
                client, "POST", "https://api.test/notes", service="t", backoff=0
            )
        assert created.call_count == 1
        server = respx.post("https://api.test/five").mock(return_value=httpx.Response(502))
        with pytest.raises(IntegrationError, match="may have been applied") as info:
            await team_http.request(client, "POST", "https://api.test/five", service="t", backoff=0)
        assert server.call_count == 1 and info.value.status == 502


@respx.mock
async def test_posts_retry_when_nothing_happened_or_when_idempotent() -> None:
    refused = respx.post("https://api.test/a").mock(
        side_effect=[
            httpx.ConnectError("refused"),
            httpx.Response(429, headers={"retry-after": "0"}),
            httpx.Response(201, json={"id": 1}),
        ]
    )
    search = respx.post("https://api.test/search").mock(
        side_effect=[httpx.ReadTimeout("slow"), httpx.Response(200, json={"results": []})]
    )
    async with httpx.AsyncClient() as client:
        await team_http.request(client, "POST", "https://api.test/a", service="t", backoff=0)
        await team_http.request(
            client, "POST", "https://api.test/search", service="t", backoff=0, idempotent=True
        )
        with pytest.raises(ValueError):
            await team_http.request(client, "GET", "https://x", service="t", max_retries=-1)
    assert refused.call_count == 3 and search.call_count == 2


def test_backoff_delay() -> None:
    assert team_http.backoff_delay(0, 0, httpx.Response(429, headers={"retry-after": "500"})) == 60
    assert team_http.backoff_delay(0, 0, httpx.Response(429, headers={"retry-after": "-3"})) == 0
    assert 0.5 <= team_http.backoff_delay(1, 0.5, httpx.Response(503)) <= 1.5


def test_memory_limiter_is_bounded_and_peek_does_not_count() -> None:
    limiter = MemoryRateLimiter(rate=1, per=60, max_keys=3)
    assert limiter.peek("a").allowed and limiter.peek("a").allowed
    assert limiter.hit("a").allowed and not limiter.peek("a").allowed
    for key in "bcde":
        limiter.hit(key)
    assert len(limiter._buckets) == 3 and "a" not in limiter._buckets
    with pytest.raises(ValueError):
        MemoryRateLimiter(rate=0)


def test_sql_limiter_peek(engine: Engine) -> None:
    limiter = SQLRateLimiter(engine, limit=1, window=60)
    now = 1_000_000.0
    assert limiter.peek("k", now).allowed
    assert limiter.hit("k", now).allowed
    assert not limiter.peek("k", now).allowed
    limiter.hit("k", now + 700)  # a sweep drops the old window
    assert limiter.peek("k", now).allowed


def test_create_tables_from_many_threads(engine: Engine) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from sqlalchemy import Column, Integer, MetaData, Table, inspect

    from teamcore import create_tables

    metadata = MetaData()
    Table("race_check", metadata, Column("id", Integer, primary_key=True))
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda _: create_tables(metadata, engine), range(8)))
    assert "race_check" in inspect(engine).get_table_names()


def test_local_database(tmp_path: Path) -> None:
    from teamcore import local_database

    path = tmp_path / "sub" / "x.db"
    assert local_database("X_DB", "unused.db", {"X_DB": str(path)}) == str(path)
    assert path.parent.is_dir()
    assert local_database("X_DB", "y.db", {"DATABASE_URL": "postgresql://h/db"}) == (
        "postgresql://h/db"
    )


def test_create_tables_tolerates_another_process(monkeypatch: pytest.MonkeyPatch) -> None:
    from sqlalchemy import MetaData
    from sqlalchemy.exc import OperationalError

    from teamcore import create_tables

    calls: list[int] = []

    def flaky(self: MetaData, bind: object) -> None:
        calls.append(1)
        if len(calls) == 1:
            raise OperationalError("CREATE", {}, Exception("table x already exists"))

    monkeypatch.setattr(MetaData, "create_all", flaky)
    engine = make_engine("sqlite://")
    create_tables(MetaData(), engine)
    assert len(calls) == 2

    def broken(self: MetaData, bind: object) -> None:
        raise OperationalError("CREATE", {}, Exception("disk I/O error"))

    monkeypatch.setattr(MetaData, "create_all", broken)
    with pytest.raises(OperationalError):
        create_tables(MetaData(), engine)
    engine.dispose()


def test_in_memory_database_is_safe_from_many_threads() -> None:
    from concurrent.futures import ThreadPoolExecutor

    from teamcore import ApprovalStore

    with ApprovalStore() as store:
        with ThreadPoolExecutor(8) as pool:
            ids = list(pool.map(lambda i: store.request("k", f"s{i}", {"i": i}).id, range(64)))
        assert len(store.list_requests("k")) == 64 == len(set(ids))
