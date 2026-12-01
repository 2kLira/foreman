"""OpenTelemetry export: every trace event becomes a span under one run span.

Spans keep their real start and end times, so parallel workers, retries and
backoff show up correctly in Jaeger, Honeycomb, Grafana Tempo or anything
else that speaks OTLP. Needs the `otel` extra.

    sink = OTelSink(tracer)
    state = Execution(llm, cfg).start(task, on_event=sink)
    sink.close(state)
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from opentelemetry import trace
from opentelemetry.trace import Span, Status, StatusCode

from .state import Event, PipelineState

if TYPE_CHECKING:
    from opentelemetry.trace import Tracer

FAILURE_KINDS = {"retry", "exhausted", "error", "reject", "crash", "cancelled"}


def _ns(seconds: float) -> int:
    return int(seconds * 1_000_000_000)


class OTelSink:
    """An `on_event` callback for `Execution` that emits spans as events arrive."""

    def __init__(self, tracer: Tracer | None = None, name: str = "foreman.run") -> None:
        self.tracer = tracer or trace.get_tracer("foreman")
        self.name = name
        self.root: Span | None = None

    def __call__(self, e: Event) -> None:
        if self.root is None:
            self.root = self.tracer.start_span(self.name, start_time=_ns(e.t))
        ctx = trace.set_span_in_context(self.root)
        attrs: dict[str, Any] = {"foreman.node": e.node, "foreman.kind": e.kind, "foreman.detail": e.detail}
        if e.subtask:
            attrs["foreman.subtask"] = e.subtask
        span = self.tracer.start_span(f"{e.node}.{e.kind}", context=ctx, start_time=_ns(e.t), attributes=attrs)
        if e.kind in FAILURE_KINDS:
            span.set_status(Status(StatusCode.ERROR, e.detail[:200]))
        span.end(end_time=_ns(e.t + e.dur))

    def close(self, state: PipelineState | None = None) -> None:
        if self.root is None:
            return
        if state:
            self.root.set_attribute("foreman.verdict", state.get("verdict", ""))
            self.root.set_attribute("foreman.gaps", list(state.get("gaps", [])))
            if state.get("stop_reason"):
                self.root.set_attribute("foreman.stop_reason", state["stop_reason"])
        self.root.end()


def export_state(state: PipelineState, tracer: Tracer | None = None) -> None:
    """Export a finished run after the fact, from its checkpointed trace."""
    sink = OTelSink(tracer)
    for e in sorted(state["trace"], key=lambda e: e.t):
        sink(e)
    sink.close(state)
