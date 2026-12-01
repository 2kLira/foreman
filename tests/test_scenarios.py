"""End to end: each scenario must take the path it claims to take.

These tests assert on behaviour (who ran, how many times, what the judge
decided), not on wording, so they stay valid if prompts change.
"""

from collections import Counter

import pytest

from foreman.scenarios import SCENARIOS, play


def go(name):
    return play(SCENARIOS[name]).state


def worker_runs(state):
    return Counter(e.subtask for e in state["trace"] if e.node == "worker" and e.kind == "start")


def events(state, node, kind):
    return [e for e in state["trace"] if e.node == node and e.kind == kind]


def test_happy_path_is_one_parallel_round():
    s = go("happy_path")
    assert s["verdict"] == "accept"
    assert worker_runs(s) == {"s1": 1, "s2": 1, "s3": 1}
    assert not events(s, "worker", "retry")
    assert all(r.round == 1 for r in s["results"].values())


def test_transient_errors_are_retried_inside_the_worker():
    s = go("transient_retry")
    assert s["verdict"] == "accept"
    assert worker_runs(s)["s2"] == 1, "a timeout must not cost a judge round"
    assert s["results"]["s2"].attempts == 3
    assert len(events(s, "worker", "retry")) == 2
    assert not events(s, "judge", "reject")


def test_judge_rejection_only_reruns_the_rejected_worker():
    s = go("judge_rejects")
    assert s["verdict"] == "accept"
    assert worker_runs(s) == {"s1": 1, "s2": 2, "s3": 1}
    rejection = events(s, "judge", "reject")[0]
    assert rejection.subtask == "s2" and rejection.detail.startswith("[rules]")
    assert s["reviews"]["s2"].passed
    # accepted work from round 1 is kept, not recomputed
    assert s["results"]["s1"].round == 1 and s["results"]["s2"].round == 2


def test_rule_violations_become_feedback():
    s = go("judge_rejects")
    first_reject = events(s, "judge", "reject")[0]
    assert "no sources cited" in first_reject.detail
    redo = [e for e in events(s, "worker", "start") if e.subtask == "s2"][1]
    assert "feedback" in redo.detail


def test_off_topic_answer_is_caught_by_the_llm_layer_not_the_rules():
    s = go("off_topic")
    rejection = events(s, "judge", "reject")[0]
    assert rejection.subtask == "s3"
    assert rejection.detail.startswith("[llm]")
    assert worker_runs(s) == {"s1": 1, "s2": 1, "s3": 2}
    assert s["verdict"] == "accept"


def test_replan_adds_a_subtask_and_runs_only_that_one():
    s = go("replan")
    assert [t.id for t in s["plan"]] == ["s1", "s2", "s3", "s4"]
    assert worker_runs(s) == {"s1": 1, "s2": 1, "s3": 1, "s4": 1}
    assert len(events(s, "planner", "replan")) == 1
    assert s["verdict"] == "accept"


def test_degraded_gives_up_honestly():
    s = go("degraded")
    cfg = SCENARIOS["degraded"].config
    assert s["verdict"] == "give_up"
    assert s["gaps"] == ["Migration effort"]
    assert worker_runs(s)["s2"] == cfg.max_rounds
    assert s["results"]["s2"].status == "failed"
    assert "Migration effort" in s["final"] and "partial" in s["final"]
    # the parts that worked are still delivered
    assert "Cost comparison" in s["final"]


def test_chaos_converges():
    s = go("chaos")
    assert s["verdict"] == "accept"
    assert len(s["plan"]) == 4
    assert worker_runs(s) == {"s1": 1, "s2": 2, "s3": 2, "s4": 1}
    assert all(r.passed for r in s["reviews"].values())


def test_crash_resume_only_reruns_the_unfinished_worker():
    p = play(SCENARIOS["crash_resume"])
    assert p.crashed
    assert p.state["verdict"] == "accept"
    # siblings that finished before the crash were restored from the checkpoint, not called again
    assert (p.llm.calls("s1"), p.llm.calls("s2"), p.llm.calls("s3")) == (1, 1, 2)
    assert set(p.state["results"]) == {"s1", "s2", "s3"}


def test_human_review_pauses_and_a_retry_recovers():
    p = play(SCENARIOS["human_review"])
    assert len(p.asked) == 1
    payload = p.asked[0]
    assert payload["round"] == 3 and payload["gaps"] == ["Migration effort"]
    assert p.state["verdict"] == "accept"
    assert p.state["extra_rounds"] == 1
    assert p.state["results"]["s2"].round == 4
    assert any(e.node == "human" and e.kind == "retry" for e in p.state["trace"])


@pytest.mark.parametrize("name", list(SCENARIOS))
def test_every_scenario_terminates_with_a_final_answer(name):
    s = go(name)
    assert s["final"]
    assert s["verdict"] in ("accept", "give_up")
