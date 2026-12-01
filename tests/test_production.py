"""Production concerns: concurrency caps, provider rate limit hints,
cancellation, and the judge calibration harness."""

from __future__ import annotations

import threading
import time

from fastapi.testclient import TestClient

from foreman import Execution, PipelineConfig, ScriptedLLM, run
from foreman.calibrate import load, score, sweep
from foreman.corpus import Corpus
from foreman.scenarios import PLAN, TASK
from foreman.server import create_app, wait_until


def test_concurrency_cap_is_respected():
    llm = ScriptedLLM(PLAN, latency_scale=0.1)
    run(TASK, llm, PipelineConfig(max_concurrency=1, backoff_base=0))
    assert llm.max_active == 1

    llm = ScriptedLLM(PLAN, latency_scale=0.1)
    run(TASK, llm, PipelineConfig(backoff_base=0))
    assert llm.max_active == 3  # uncapped, the three workers overlap


def test_retry_after_hint_overrides_a_shorter_backoff():
    from foreman.providers.scripted import RATE_LIMIT_RETRY_AFTER

    llm = ScriptedLLM(PLAN, behaviors={"s1": ["rate_limited", "ok"]})
    s = run(TASK, llm, PipelineConfig(backoff_base=0.001))
    wait = next(e for e in s["trace"] if e.kind == "backoff")
    assert wait.dur >= RATE_LIMIT_RETRY_AFTER * 0.9
    assert s["verdict"] == "accept"


def test_cancel_stops_quickly_and_ships_what_is_verified():
    llm = ScriptedLLM(PLAN, behaviors={"s2": ["timeout"]}, latency_scale=0.3)
    ex = Execution(llm, PipelineConfig(backoff_base=5.0))  # a long backoff that cancel must cut short
    threading.Timer(0.4, ex.cancel).start()
    t = time.time()
    s = ex.start(TASK)
    assert time.time() - t < 3, "cancel must interrupt the backoff wait"
    assert s["stop_reason"] == "cancelled" and s["verdict"] == "give_up"
    assert "Migration effort" in s["gaps"]
    assert "Cost comparison" in s["final"]


def test_cancel_over_http_resolves_a_paused_run():
    app = create_app()
    client = TestClient(app)
    rid = client.post("/runs", json={"scenario": "degraded", "human_review": True, "latency_scale": 0}).json()["id"]
    wait_until(app, rid, {"paused"})
    assert client.post(f"/runs/{rid}/cancel").status_code == 200
    wait_until(app, rid, {"done"})
    v = client.get(f"/runs/{rid}").json()
    assert v["verdict"] == "give_up"
    assert client.post(f"/runs/{rid}/cancel").status_code == 409


def test_calibration_harness_free_layers_catch_every_fabrication():
    from foreman.providers.scripted import ScriptedLLM as Offline

    cfg = PipelineConfig(corpus=Corpus.bundled())
    items = load()
    assert {i.kind for i in items} >= {"good", "hallucinated", "lexical_trap", "generic", "contradicts_source"}
    scored = score(Offline(PLAN), cfg, items)
    for s in scored:
        if s.item.kind == "hallucinated":
            assert s.hard_fail == "grounding"
        if s.item.kind == "sloppy":
            assert s.hard_fail == "rules"
        if s.item.good:
            assert s.hard_fail is None, f"{s.item.id} is labelled good but fails a free check"
    rows = sweep(scored, cfg.audit_margin)
    assert all(0 <= r.false_accept <= 1 and 0 <= r.false_reject <= 1 for r in rows)
    # stricter thresholds never accept more bad answers
    fas = [r.false_accept for r in rows]
    assert fas == sorted(fas, reverse=True)


def test_opentelemetry_spans_mirror_the_trace():
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from foreman.scenarios import SCENARIOS, play
    from foreman.telemetry import OTelSink

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    sink = OTelSink(provider.get_tracer("test"))

    p = play(SCENARIOS["transient_retry"], sink)
    sink.close(p.state)
    spans = exporter.get_finished_spans()
    root = next(s for s in spans if s.name == "foreman.run")
    children = [s for s in spans if s is not root]
    assert root.attributes["foreman.verdict"] == "accept"
    assert all(s.parent is not None and s.parent.span_id == root.context.span_id for s in children)
    retries = [s for s in children if s.name == "worker.retry"]
    assert len(retries) == 2 and all(s.status.status_code.name == "ERROR" for s in retries)
    assert all(s.end_time >= s.start_time for s in children)
