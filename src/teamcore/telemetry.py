"""OpenTelemetry setup and the metrics every team records.

Nothing is exported unless ``OTEL_EXPORTER_OTLP_ENDPOINT`` is set (or ``configure`` is given
readers and processors, as the tests do). Without it the OpenTelemetry API is a no-op, so
instrumentation costs nothing in tests and on laptops. With it, spans and metrics go over OTLP/HTTP
to a collector, which can forward them to Prometheus, Grafana, Datadog or anything else.

Metric names (OTel style; a collector's Prometheus exporter turns dots into underscores):

* ``llm.calls`` counter, attributes ``agent``, ``model``, ``outcome`` (ok, invalid, error)
* ``llm.tokens`` counter, attributes ``agent``, ``direction`` (input, output)
* ``llm.duration`` histogram in seconds, attribute ``agent``
* ``events`` counter, attributes ``event`` plus whatever the team adds (escalated, sent, ...)
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from typing import Any

from opentelemetry import metrics, trace
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import MetricReader, PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import SpanProcessor, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

_configured = False


def configure(
    service: str,
    *,
    span_processors: Sequence[SpanProcessor] | None = None,
    metric_readers: Sequence[MetricReader] | None = None,
    force: bool = False,
) -> bool:
    """Install OTel providers once per process. Returns whether anything was configured."""
    global _configured
    if _configured and not force:
        return True
    endpoint = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip()
    if span_processors is None and metric_readers is None:
        if not endpoint:
            return False
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        span_processors = [BatchSpanProcessor(OTLPSpanExporter())]
        metric_readers = [PeriodicExportingMetricReader(OTLPMetricExporter())]
    resource = Resource.create({"service.name": os.environ.get("OTEL_SERVICE_NAME", service)})
    tracer_provider = TracerProvider(resource=resource)
    for processor in span_processors or []:
        tracer_provider.add_span_processor(processor)
    trace.set_tracer_provider(tracer_provider)
    metrics.set_meter_provider(
        MeterProvider(resource=resource, metric_readers=list(metric_readers or []))
    )
    _configured = True
    return True


class Metrics:
    """Instruments are created lazily from the global meter provider, so ``configure`` may run
    after modules are imported."""

    def __init__(self, scope: str = "teamcore") -> None:
        self.scope = scope
        self._instruments: dict[str, Any] = {}

    def _meter(self) -> metrics.Meter:
        return metrics.get_meter(self.scope)

    def _counter(self, name: str, unit: str = "1", description: str = "") -> Any:
        key = f"counter:{name}"
        if key not in self._instruments:
            self._instruments[key] = self._meter().create_counter(name, unit, description)
        return self._instruments[key]

    def _histogram(self, name: str, unit: str, description: str = "") -> Any:
        key = f"histogram:{name}"
        if key not in self._instruments:
            self._instruments[key] = self._meter().create_histogram(name, unit, description)
        return self._instruments[key]

    def llm_call(
        self,
        agent: str,
        model: str,
        outcome: str,
        seconds: float,
        input_tokens: int,
        output_tokens: int,
    ) -> None:
        self._counter("llm.calls", description="Model calls").add(
            1, {"agent": agent, "model": model or "unknown", "outcome": outcome}
        )
        tokens = self._counter("llm.tokens", "{token}", "Tokens used")
        tokens.add(input_tokens, {"agent": agent, "direction": "input"})
        tokens.add(output_tokens, {"agent": agent, "direction": "output"})
        self._histogram("llm.duration", "s", "Model call latency").record(seconds, {"agent": agent})

    def event(self, event: str, **attributes: str) -> None:
        self._counter("events", description="Domain events").add(1, {"event": event, **attributes})

    def reset(self) -> None:
        """Forget cached instruments (after the meter provider changes, as in tests)."""
        self._instruments.clear()


metrics_ = Metrics()
