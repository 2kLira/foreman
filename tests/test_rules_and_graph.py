from foreman import PipelineConfig, ScriptedLLM, build_graph, run
from foreman.models import Subtask, WorkerOutput
from foreman.rules import RuleConfig, check
from foreman.scenarios import PLAN, TASK

GOOD = WorkerOutput(
    summary="x" * 150,
    key_points=["a", "b"],
    sources=["doc"],
    confidence=0.8,
)


def test_good_output_passes_rules():
    assert check(GOOD) == []


def test_each_rule_fires_independently():
    assert any("too short" in v for v in check(GOOD.model_copy(update={"summary": "short"})))
    assert any("placeholder" in v for v in check(GOOD.model_copy(update={"summary": "TODO " + "x" * 150})))
    assert any("key points" in v for v in check(GOOD.model_copy(update={"key_points": ["a"]})))
    assert any("sources" in v for v in check(GOOD.model_copy(update={"sources": []})))
    assert any("confidence" in v for v in check(GOOD.model_copy(update={"confidence": 0.2})))


def test_rules_are_configurable():
    assert check(GOOD.model_copy(update={"sources": []}), RuleConfig(min_sources=0)) == []


def test_graph_has_expected_topology():
    g = build_graph(ScriptedLLM(PLAN)).get_graph()
    edges = {(e.source, e.target) for e in g.edges}
    assert {
        ("__start__", "planner"),
        ("planner", "worker"),
        ("worker", "judge"),
        ("judge", "worker"),
        ("judge", "planner"),
        ("judge", "synthesizer"),
        ("synthesizer", "__end__"),
        ("judge", "human_review"),
        ("human_review", "worker"),
        ("human_review", "synthesizer"),
    } <= edges


def test_max_rounds_is_respected():
    llm = ScriptedLLM(PLAN, behaviors={"s1": ["sloppy"]})
    s = run(TASK, llm, PipelineConfig(max_rounds=2, backoff_base=0))
    assert s["verdict"] == "give_up"
    assert max(r.round for r in s["results"].values()) == 2


def test_planner_cannot_clobber_existing_ids():
    class DupPlanner(ScriptedLLM):
        def plan(self, task, existing, missing):
            p = super().plan(task, existing, missing)
            if existing:  # misbehave: reuse an id that already exists
                p.subtasks = [Subtask(id="s1", title=m, instructions="x") for m in missing]
            return p

    llm = DupPlanner(PLAN, coverage_gaps=[["security"], []])
    s = run(TASK, llm, PipelineConfig(backoff_base=0))
    ids = [t.id for t in s["plan"]]
    assert len(ids) == len(set(ids)) == 4
    assert s["results"]["s1"].round == 1  # original s1 untouched


def test_unexpected_worker_exception_degrades_instead_of_crashing():
    class Broken(ScriptedLLM):
        def work(self, task, subtask, feedback, context=None):
            if subtask.id == "s3":
                raise ValueError("model returned invalid JSON")
            return super().work(task, subtask, feedback, context)

    s = run(TASK, Broken(PLAN), PipelineConfig(max_rounds=2, backoff_base=0))
    assert s["verdict"] == "give_up"
    assert s["gaps"] == ["Operational risk"]
    assert "invalid JSON" in s["results"]["s3"].error


def test_human_can_accept_a_partial_answer():
    from foreman import Execution, HumanDecision

    llm = ScriptedLLM(PLAN, behaviors={"s2": ["timeout"]})
    ex = Execution(llm, PipelineConfig(human_review=True, backoff_base=0))
    state = ex.start(TASK)  # no decide callback: the run parks on the interrupt
    assert ex.paused and state.get("final") is None
    assert ex.interrupt["gaps"] == ["Migration effort"]
    calls_before = llm.calls("s2")

    state = ex.answer(HumanDecision(action="accept_partial", note="ship it"))
    assert state["verdict"] == "give_up"
    assert "Migration effort" in state["final"]
    assert llm.calls("s2") == calls_before  # resuming did not redo any work


def test_checkpoints_survive_on_disk(tmp_path):
    from foreman import Execution, ProcessCrash, make_checkpointer

    db = str(tmp_path / "runs.sqlite")
    llm = ScriptedLLM(PLAN, behaviors={"s3": ["crash", "ok"]})
    ex = Execution(llm, PipelineConfig(backoff_base=0), checkpointer=make_checkpointer(db), thread_id="t1")
    try:
        ex.start(TASK)
    except ProcessCrash:
        pass
    # brand new checkpointer object on the same file, as a fresh process would have
    revived = Execution(llm, PipelineConfig(backoff_base=0), checkpointer=make_checkpointer(db), thread_id="t1")
    state = revived.resume()
    assert state["verdict"] == "accept"
    assert (llm.calls("s1"), llm.calls("s3")) == (1, 2)


def test_meter_counts_every_call_by_role():
    llm = ScriptedLLM(PLAN, behaviors={"s2": ["timeout", "ok"]})
    run(TASK, llm, PipelineConfig(backoff_base=0))
    u = llm.meter.by_role()
    assert u["planner"].calls == 1
    assert u["worker"].calls == 4 and u["worker"].failed == 1
    assert u["judge"].calls == 3
    assert u["synthesizer"].calls == 1
    assert llm.meter.total().input_tokens > 0 and llm.meter.cost() > 0


def test_synthesizer_only_sees_accepted_work():
    seen = {}

    class Spy(ScriptedLLM):
        def synthesize(self, task, plan, results, gaps):
            seen.update(results)
            return super().synthesize(task, plan, results, gaps)

    run(TASK, Spy(PLAN, behaviors={"s3": ["off_topic"]}), PipelineConfig(max_rounds=1, backoff_base=0))
    assert set(seen) == {"s1", "s2"}


def test_spans_have_durations_and_backoff_is_recorded():
    llm = ScriptedLLM(PLAN, behaviors={"s1": ["timeout", "ok"]})
    s = run(TASK, llm, PipelineConfig(backoff_base=0.01))
    backoff = [e for e in s["trace"] if e.kind == "backoff"]
    assert len(backoff) == 1 and backoff[0].dur >= 0.01


def test_random_faults_are_reproducible():
    from foreman import RandomFaultLLM

    a = run(TASK, RandomFaultLLM(PLAN, p=0.4, seed=7), PipelineConfig(backoff_base=0))
    b = run(TASK, RandomFaultLLM(PLAN, p=0.4, seed=7), PipelineConfig(backoff_base=0))
    assert a["verdict"] == b["verdict"] and a["final"] == b["final"]


def test_each_judge_layer_removes_its_share_of_silent_failures():
    from foreman.bench import CONFIGS, measure

    no_judge = measure(CONFIGS["retry only"], 0.3, runs=40)
    loop = measure(CONFIGS["judge loop"], 0.3, runs=40)
    audited = measure(CONFIGS["+ audit"], 0.3, runs=40)
    grounded = measure(CONFIGS["+ audit + grounding (default)"], 0.3, runs=40)
    assert no_judge.wrong > loop.wrong > audited.wrong > grounded.wrong == 0
    assert grounded.correct >= audited.correct


def test_timeline_renders_valid_svg():
    import xml.etree.ElementTree as ET

    from foreman.timeline import collect, render

    events, titles = collect("chaos", latency_scale=0.0)
    from foreman.style import THEMES

    for theme in THEMES:
        root = ET.fromstring(render(events, titles, theme))
        assert root.tag.endswith("svg")


def test_every_figure_uses_only_the_shared_palette():
    """No color sneaks in outside the visual system: ink, grays, paper and the one accent."""
    import re
    from pathlib import Path

    from foreman.style import THEMES

    allowed = {
        getattr(t, f).lower() for t in THEMES for f in ("paper", "ink", "ink2", "gray1", "gray2", "rule", "accent")
    }
    figures = sorted(Path("docs/img").glob("*.svg"))
    assert figures, "figures missing; run the generators"
    for path in figures:
        used = {c.lower() for c in re.findall(r"#[0-9A-Fa-f]{6}", path.read_text())}
        assert used <= allowed, f"{path.name} uses {used - allowed}"
