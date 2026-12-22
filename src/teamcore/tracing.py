"""Spans for every pipeline step and model call.

Each span is written to the configured exporters (JSON lines, memory) and, when OpenTelemetry is
configured (see ``teamcore.telemetry``), mirrored as a real OTel span with the same ids, so traces
reach any OTLP collector (Jaeger, Tempo, Honeycomb, Datadog). Attributes pass through a redactor
first, so emails, phone numbers and card-like numbers never leave the process.
"""

from __future__ import annotations

import contextvars
import json
import re
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Protocol

from opentelemetry import trace as otel_trace
from opentelemetry.trace import Status, StatusCode

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_PHONE = re.compile(r"(?<!\w)\+?\d[\d\s().-]{7,}\d(?!\w)")
_CARD = re.compile(r"(?<!\d)(?:\d[ -]?){13,19}(?!\d)")
# Digit runs the phone pattern would catch that are not phone numbers: an ISO date (in SQL, in an
# error) and a plain decimal (an amount, a duration).
_NOT_PHONE = re.compile(r"\d{4}-\d{2}-\d{2}|\d+\.\d+")


def _phone(match: re.Match[str]) -> str:
    return match.group(0) if _NOT_PHONE.fullmatch(match.group(0)) else "[phone]"


def redact(text: str) -> str:
    """Mask emails, phone numbers and card-like digit runs."""
    text = _EMAIL.sub("[email]", text)
    text = _CARD.sub("[number]", text)
    return _PHONE.sub(_phone, text)


def _redact_value(value: Any, redactor: Callable[[str], str]) -> Any:
    if isinstance(value, str):
        return redactor(value)
    if isinstance(value, dict):
        return {k: _redact_value(v, redactor) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_redact_value(v, redactor) for v in value]
    return value


@dataclass
class Span:
    name: str
    trace_id: str
    span_id: str
    parent_id: str | None
    start: float
    end: float | None = None
    status: str = "ok"
    error: str | None = None
    attributes: dict[str, Any] = field(default_factory=dict)

    @property
    def duration_ms(self) -> float | None:
        return None if self.end is None else round((self.end - self.start) * 1000, 2)

    def set(self, **attributes: Any) -> None:
        self.attributes.update(attributes)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["duration_ms"] = self.duration_ms
        return data


class Exporter(Protocol):
    def export(self, span: Span) -> None: ...


class MemoryExporter:
    def __init__(self) -> None:
        self.spans: list[Span] = []

    def export(self, span: Span) -> None:
        self.spans.append(span)

    def names(self) -> list[str]:
        return [s.name for s in self.spans]


class JSONLExporter:
    """Appends one JSON object per finished span. Safe across threads in one process."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def export(self, span: Span) -> None:
        line = json.dumps(span.to_dict(), default=str)
        with self._lock, self.path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")


_current: contextvars.ContextVar[Span | None] = contextvars.ContextVar("span", default=None)


def _otel_value(value: Any) -> Any:
    if isinstance(value, bool | int | float | str):
        return value
    if isinstance(value, list | tuple) and all(isinstance(v, str) for v in value):
        return list(value)
    return json.dumps(value, default=str)


class Tracer:
    def __init__(
        self,
        *exporters: Exporter,
        redactor: Callable[[str], str] | None = redact,
        service: str = "teamcore",
        otel: bool = True,
    ) -> None:
        self.exporters = list(exporters)
        self.redactor = redactor
        self.service = service
        self._otel = otel_trace.get_tracer(service) if otel else None

    @contextmanager
    def span(self, name: str, **attributes: Any) -> Iterator[Span]:
        parent = _current.get()
        with ExitStack() as stack:
            otel_span = None
            if self._otel is not None:
                otel_span = stack.enter_context(
                    self._otel.start_as_current_span(
                        name,
                        end_on_exit=False,
                        record_exception=False,
                        set_status_on_exception=False,
                    )
                )
            context = otel_span.get_span_context() if otel_span is not None else None
            if context is not None and context.is_valid:
                trace_id, span_id = f"{context.trace_id:032x}", f"{context.span_id:016x}"
            else:
                trace_id = parent.trace_id if parent else uuid.uuid4().hex
                span_id = uuid.uuid4().hex[:16]
            span = Span(
                name=name,
                trace_id=trace_id,
                span_id=span_id,
                parent_id=parent.span_id if parent else None,
                start=time.time(),
                attributes={"service": self.service, **attributes},
            )
            token = _current.set(span)
            try:
                yield span
            except BaseException as exc:
                span.status = "error"
                span.error = f"{type(exc).__name__}: {exc}"
                raise
            finally:
                _current.reset(token)
                span.end = time.time()
                if self.redactor is not None:
                    span.attributes = _redact_value(span.attributes, self.redactor)
                    if span.error:
                        span.error = self.redactor(span.error)
                if otel_span is not None:
                    otel_span.set_attributes(
                        {k: _otel_value(v) for k, v in span.attributes.items() if v is not None}
                    )
                    if span.status == "error":
                        otel_span.set_status(Status(StatusCode.ERROR, span.error))
                    otel_span.end()
                for exporter in self.exporters:
                    exporter.export(span)


def current_span() -> Span | None:
    return _current.get()
