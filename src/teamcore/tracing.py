"""Spans for every pipeline step and model call, exported as JSON lines.

The fields follow OpenTelemetry's span model (trace id, span id, parent, status, attributes), so
the JSONL can be shipped to any collector. Text attributes pass through a redactor before export,
so emails, phone numbers and card-like numbers never land in trace files.
"""

from __future__ import annotations

import contextvars
import json
import re
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Protocol

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_PHONE = re.compile(r"(?<!\w)\+?\d[\d\s().-]{7,}\d(?!\w)")
_CARD = re.compile(r"(?<!\d)(?:\d[ -]?){13,19}(?!\d)")


def redact(text: str) -> str:
    """Mask emails, phone numbers and card-like digit runs."""
    text = _EMAIL.sub("[email]", text)
    text = _CARD.sub("[number]", text)
    return _PHONE.sub("[phone]", text)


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


class Tracer:
    def __init__(
        self,
        *exporters: Exporter,
        redactor: Callable[[str], str] | None = redact,
        service: str = "teamcore",
    ) -> None:
        self.exporters = list(exporters)
        self.redactor = redactor
        self.service = service

    @contextmanager
    def span(self, name: str, **attributes: Any) -> Iterator[Span]:
        parent = _current.get()
        span = Span(
            name=name,
            trace_id=parent.trace_id if parent else uuid.uuid4().hex,
            span_id=uuid.uuid4().hex[:16],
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
            for exporter in self.exporters:
                exporter.export(span)


def current_span() -> Span | None:
    return _current.get()
