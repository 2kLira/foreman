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
        def work(self, task, subtask, feedback):
            if subtask.id == "s3":
                raise ValueError("model returned invalid JSON")
            return super().work(task, subtask, feedback)

    s = run(TASK, Broken(PLAN), PipelineConfig(max_rounds=2, backoff_base=0))
    assert s["verdict"] == "give_up"
    assert s["gaps"] == ["Operational risk"]
    assert "invalid JSON" in s["results"]["s3"].error
