"""Property based tests: invariants that must hold for ANY combination of
faults and configuration, not just the hand written scenarios.

Hypothesis generates a fault script per subtask, a queue of plan gaps and a
configuration, runs the real graph, and checks the result. When something
breaks it shrinks the input to the smallest failing case.
"""

from __future__ import annotations

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from foreman import PipelineConfig, ScriptedLLM, run, worst_case_calls
from foreman.corpus import Corpus
from foreman.models import WorkerResult
from foreman.providers.scripted import is_bad
from foreman.scenarios import PLAN, TASK

MODES = st.sampled_from(["ok", "timeout", "sloppy", "off_topic", "hallucinate"])
CORPUS = Corpus.bundled()
GAPS = st.sampled_from(["compliance", "security review", "team training", "vendor lock in"])


class Spy(ScriptedLLM):
    """Records what the synthesizer was given."""

    synthesized: dict[str, WorkerResult] | None = None

    def synthesize(self, task, plan, results, gaps):  # type: ignore[no-untyped-def]
        self.synthesized = dict(results)
        return super().synthesize(task, plan, results, gaps)


@st.composite
def runs(draw: st.DrawFn, full_judge: bool = False) -> tuple[Spy, PipelineConfig]:
    behaviors = {s.id: draw(st.lists(MODES, min_size=1, max_size=8)) for s in PLAN}
    gaps = draw(st.lists(st.lists(GAPS, max_size=2, unique=True), max_size=3))
    cfg = PipelineConfig(
        max_rounds=draw(st.integers(1, 4)),
        worker_max_attempts=draw(st.integers(1, 3)),
        audit_margin=0.1 if full_judge else draw(st.sampled_from([0.0, 0.1])),
        judge_enabled=full_judge or draw(st.booleans()),
        max_model_calls=draw(st.none() | st.integers(4, 40)),
        corpus=CORPUS if full_judge else draw(st.sampled_from([None, CORPUS])),
        grounding=full_judge or draw(st.booleans()),
        backoff_base=0,
    )
    return Spy(PLAN, behaviors, gaps), cfg


SETTINGS = settings(max_examples=200, deadline=None, suppress_health_check=[HealthCheck.too_slow])


@SETTINGS
@given(runs())
def test_always_terminates_with_an_answer(case: tuple[Spy, PipelineConfig]) -> None:
    llm, cfg = case
    s = run(TASK, llm, cfg)
    assert s["verdict"] in ("accept", "give_up")
    assert s["final"]


@SETTINGS
@given(runs())
def test_model_calls_never_exceed_the_published_bound(case: tuple[Spy, PipelineConfig]) -> None:
    llm, cfg = case
    run(TASK, llm, cfg)
    assert llm.meter.total().calls <= worst_case_calls(cfg)


@SETTINGS
@given(runs())
def test_accepted_work_is_never_redone(case: tuple[Spy, PipelineConfig]) -> None:
    llm, cfg = case
    s = run(TASK, llm, cfg)
    accepted_at: dict[str, float] = {}
    for e in sorted(s["trace"], key=lambda e: e.t):
        if e.node == "judge" and e.kind == "accept" and e.subtask:
            accepted_at.setdefault(e.subtask, e.t + e.dur)
        if e.node == "worker" and e.kind == "start" and e.subtask in accepted_at:
            raise AssertionError(f"{e.subtask} was dispatched again after being accepted")


@SETTINGS
@given(runs())
def test_synthesizer_only_ever_sees_accepted_work(case: tuple[Spy, PipelineConfig]) -> None:
    llm, cfg = case
    s = run(TASK, llm, cfg)
    assert llm.synthesized is not None
    for sid in llm.synthesized:
        assert s["reviews"][sid].passed


@SETTINGS
@given(runs())
def test_verdict_and_gaps_agree(case: tuple[Spy, PipelineConfig]) -> None:
    llm, cfg = case
    s = run(TASK, llm, cfg)
    if s["verdict"] == "accept":
        assert s["gaps"] == []
        assert all(s["reviews"][t.id].passed for t in s["plan"])
    else:
        assert s["gaps"], "giving up must always say what is missing"
        for gap in s["gaps"]:
            assert gap in s["final"]


@SETTINGS
@given(runs(full_judge=True))
def test_with_every_judge_layer_on_no_bad_answer_ever_ships(case: tuple[Spy, PipelineConfig]) -> None:
    llm, cfg = case
    run(TASK, llm, cfg)
    assert llm.synthesized is not None
    assert not any(is_bad(r.output) for r in llm.synthesized.values())


@SETTINGS
@given(runs())
def test_no_round_starts_after_the_budget_is_spent(case: tuple[Spy, PipelineConfig]) -> None:
    llm, cfg = case
    s = run(TASK, llm, cfg)
    if not s.get("stop_reason"):
        return
    assert cfg.max_model_calls is not None
    stopped = max(e.t for e in s["trace"] if e.node == "judge" and e.kind == "verdict")
    assert not [e for e in s["trace"] if e.node == "worker" and e.kind == "start" and e.t > stopped]
