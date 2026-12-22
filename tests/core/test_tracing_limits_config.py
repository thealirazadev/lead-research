import json
from pathlib import Path

import pytest

from teamcore import (
    Budget,
    JSONLExporter,
    LLMSettings,
    MemoryExporter,
    OpenAICompatible,
    Tracer,
    Usage,
    attempts,
    current_span,
    redact,
)


def test_nested_spans_share_trace_and_redact(tmp_path: Path) -> None:
    memory = MemoryExporter()
    path = tmp_path / "t" / "trace.jsonl"
    tracer = Tracer(memory, JSONLExporter(path))
    with tracer.span("outer", who="jane@example.com") as outer:
        assert current_span() is outer
        with tracer.span("inner", note="call +1 (555) 010-2030") as inner:
            inner.set(card="4111 1111 1111 1111")
    assert current_span() is None
    inner_span, outer_span = memory.spans
    assert inner_span.trace_id == outer_span.trace_id
    assert inner_span.parent_id == outer_span.span_id
    assert outer_span.attributes["who"] == "[email]"
    assert inner_span.attributes["note"] == "call [phone]"
    assert inner_span.attributes["card"] == "[number]"
    lines = [json.loads(line) for line in path.read_text().splitlines()]
    assert [line["name"] for line in lines] == ["inner", "outer"]
    assert lines[0]["duration_ms"] >= 0


def test_error_span_is_recorded_and_redacted() -> None:
    memory = MemoryExporter()
    with pytest.raises(ValueError), Tracer(memory).span("x", items=["a@b.io", 3]):
        raise ValueError("bad a@b.io")
    span = memory.spans[0]
    assert span.status == "error" and span.error == "ValueError: bad [email]"
    assert span.attributes["items"] == ["[email]", 3]


def test_redaction_can_be_off() -> None:
    memory = MemoryExporter()
    with Tracer(memory, redactor=None).span("x", who="a@b.io"):
        pass
    assert memory.spans[0].attributes["who"] == "a@b.io"


def test_redact_leaves_plain_text() -> None:
    assert redact("order A1001 total 42") == "order A1001 total 42"
    # Dates and decimals are not phone numbers: SQL and amounts stay readable in traces.
    sql = "SELECT SUM(total) FROM orders WHERE day >= '2026-01-01' AND total > 1234567.89"
    assert redact(sql) == sql
    assert redact("call +1 (555) 123-4567 or 555.123.4567") == "call [phone] or [phone]"


def test_budget_counts() -> None:
    budget = Budget(max_calls=2)
    budget.check("a")
    budget.charge(Usage(3, 4))
    assert (budget.calls, budget.tokens) == (1, 7)


def test_attempts() -> None:
    assert list(attempts(3)) == [1, 2, 3]
    with pytest.raises(ValueError):
        attempts(0)


def test_settings_from_env() -> None:
    settings = LLMSettings.from_env(
        {
            "LLM_MODEL": "local",
            "LLM_BASE_URL": "http://x/v1",
            "OPENAI_API_KEY": "sk",
            "LLM_MAX_RETRIES": "1",
            "LLM_TIMEOUT": "",
        }
    )
    assert settings.model == "local" and settings.max_retries == 1 and settings.timeout == 60
    assert settings.api_key is not None and settings.api_key.get_secret_value() == "sk"
    assert "sk" not in repr(settings)
    llm = settings.build()
    assert isinstance(llm, OpenAICompatible) and llm.model == "local"
    assert isinstance(LLMSettings.from_env({}).build(), OpenAICompatible)
