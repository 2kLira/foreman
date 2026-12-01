"""The pipeline: planner, parallel workers, judge, synthesizer.

    START -> planner -> (Send x N) worker -> judge -> synthesizer -> END
                ^                   ^            |
                |                   +- revise ---+   only rejected subtasks rerun
                +------------ replan ------------+   judge found a gap in the plan

Two different kinds of "retry" live here on purpose:

1. Transient failures (timeouts, rate limits) are retried inside the worker
   with exponential backoff. They say nothing about quality, so the judge
   never hears about them unless every attempt fails.
2. Quality failures are the judge's call. A rejected subtask is sent back to a
   fresh worker together with the judge's feedback, and only that subtask
   reruns. Accepted work is never redone.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from langgraph.graph import END, START, StateGraph
from langgraph.types import RetryPolicy, Send

from . import rules
from .llm import LLM, TransientLLMError
from .models import Review, Subtask, WorkerResult
from .state import Event, PipelineState, WorkerInput


@dataclass
class PipelineConfig:
    max_rounds: int = 3  # judge review cycles before giving up
    worker_max_attempts: int = 3  # transient retries per worker per round
    backoff_base: float = 0.05  # seconds; doubles each attempt
    pass_score: float = 0.7  # judge LLM score needed to accept
    max_subtasks: int = 6
    check_coverage: bool = True
    rule_config: rules.RuleConfig = field(default_factory=rules.RuleConfig)


def build_graph(llm: LLM, cfg: PipelineConfig | None = None):
    cfg = cfg or PipelineConfig()
    coordinator_retry = RetryPolicy(
        max_attempts=3, initial_interval=cfg.backoff_base, jitter=False, retry_on=TransientLLMError
    )

    # Planner
    def planner(state: PipelineState) -> dict:
        existing: list[Subtask] = state.get("plan", [])
        missing = state.get("missing", [])
        proposed = llm.plan(state["task"], existing, missing).subtasks

        taken = {s.id for s in existing}
        new: list[Subtask] = []
        for s in proposed:
            if len(existing) + len(new) >= cfg.max_subtasks:
                break
            if s.id in taken:  # models sometimes reuse ids; never let that clobber work
                s = s.model_copy(update={"id": f"s{len(existing) + len(new) + 1}"})
            taken.add(s.id)
            new.append(s)

        carried = state.get("pending", []) if existing else []
        pending = carried + [s.id for s in new]
        kind = "replan" if existing else "plan"
        detail = ", ".join(f"{s.id}:{s.title}" for s in new) or "no new subtasks"
        return {
            "plan": existing + new,
            "pending": pending,
            "missing": [],
            "round": state.get("round", 1),
            "trace": [Event.now("planner", kind, detail=detail)],
        }

    def dispatch(state: PipelineState) -> list[Send]:
        by_id = {s.id: s for s in state["plan"]}
        fb = state.get("feedback", {})
        return [
            Send(
                "worker",
                WorkerInput(task=state["task"], subtask=by_id[i], feedback=fb.get(i), round=state["round"]),
            )
            for i in state["pending"]
        ]

    # Worker
    def worker(inp: WorkerInput) -> dict:
        st, rnd = inp["subtask"], inp["round"]
        events = [
            Event.now(
                "worker",
                "start",
                st.id,
                f"round {rnd}" + (", with judge feedback" if inp["feedback"] else ""),
            )
        ]
        last_error = ""
        for attempt in range(1, cfg.worker_max_attempts + 1):
            try:
                out = llm.work(inp["task"], st, inp["feedback"])
            except TransientLLMError as e:
                last_error = str(e)
                if attempt < cfg.worker_max_attempts:
                    delay = cfg.backoff_base * 2 ** (attempt - 1)
                    events.append(
                        Event.now(
                            "worker",
                            "retry",
                            st.id,
                            f"attempt {attempt} failed ({e}); backoff {delay * 1000:.0f}ms",
                        )
                    )
                    time.sleep(delay)
                    continue
                events.append(Event.now("worker", "exhausted", st.id, f"{attempt} attempts, last error: {e}"))
                break
            except Exception as e:  # noqa: BLE001  malformed output, schema errors: don't retry blindly, let the judge decide
                last_error = f"{type(e).__name__}: {e}"
                events.append(Event.now("worker", "error", st.id, last_error))
                break
            else:
                events.append(
                    Event.now("worker", "done", st.id, f"attempt {attempt}, confidence {out.confidence:.2f}")
                )
                return {
                    "results": {
                        st.id: WorkerResult(
                            subtask_id=st.id, status="ok", output=out, attempts=attempt, round=rnd
                        )
                    },
                    "trace": events,
                }
        return {
            "results": {
                st.id: WorkerResult(
                    subtask_id=st.id, status="failed", error=last_error, attempts=attempt, round=rnd
                )
            },
            "trace": events,
        }

    # Judge
    def judge(state: PipelineState) -> dict:
        plan, results, rnd = state["plan"], state["results"], state["round"]
        reviews: dict[str, Review] = dict(state.get("reviews", {}))
        events: list[Event] = []

        for s in plan:
            if s.id in reviews and reviews[s.id].passed:
                continue  # accepted work is final
            r = results.get(s.id)
            if r is None:
                continue
            if r.status == "failed":
                rev = Review(subtask_id=s.id, passed=False, score=0.0, feedback=f"Worker failed: {r.error}")
            elif violations := rules.check(r.output, cfg.rule_config):
                rev = Review(
                    subtask_id=s.id,
                    passed=False,
                    score=0.0,
                    rule_violations=violations,
                    feedback="Fix before resubmitting: " + "; ".join(violations) + ".",
                )
            else:
                lr = llm.review(state["task"], s, r.output)
                rev = Review(
                    subtask_id=s.id, passed=lr.score >= cfg.pass_score, score=lr.score, feedback=lr.feedback
                )
            reviews[s.id] = rev
            how = "rules" if rev.rule_violations else ("llm" if r.status == "ok" else "worker")
            events.append(
                Event.now(
                    "judge",
                    "accept" if rev.passed else "reject",
                    s.id,
                    f"[{how}] score {rev.score:.2f}. {rev.feedback}",
                )
            )

        rejected = [
            s.id for s in plan if not reviews.get(s.id, Review(subtask_id=s.id, passed=False, score=0)).passed
        ]
        missing: list[str] = []
        if cfg.check_coverage and rnd < cfg.max_rounds and len(plan) < cfg.max_subtasks:
            missing = llm.coverage(state["task"], plan, results).missing_aspects
            if missing:
                events.append(Event.now("judge", "gap", detail="plan misses: " + ", ".join(missing)))

        update: dict = {
            "reviews": reviews,
            "pending": rejected,
            "missing": missing,
            "feedback": {i: reviews[i].feedback for i in rejected},
        }
        if not rejected and not missing:
            update["verdict"] = "accept"
            update["gaps"] = []
        elif rnd >= cfg.max_rounds:
            by_id = {s.id: s.title for s in plan}
            update["verdict"] = "give_up"
            update["gaps"] = [by_id[i] for i in rejected] + missing
        else:
            update["verdict"] = "replan" if missing else "revise"
            update["round"] = rnd + 1
        events.append(Event.now("judge", "verdict", detail=f"{update['verdict']} after round {rnd}"))
        return {**update, "trace": events}

    def route_after_judge(state: PipelineState):
        v = state["verdict"]
        if v in ("accept", "give_up"):
            return "synthesizer"
        if v == "replan":
            return "planner"
        return dispatch(state)  # revise: re-send only the rejected subtasks

    # Synthesizer
    def synthesizer(state: PipelineState) -> dict:
        gaps = state.get("gaps", [])
        final = llm.synthesize(state["task"], state["plan"], state["results"], gaps)
        kind = "partial" if gaps else "complete"
        return {"final": final, "trace": [Event.now("synthesizer", kind, detail=f"{len(gaps)} gap(s)")]}

    g = StateGraph(PipelineState)
    g.add_node("planner", planner, retry_policy=coordinator_retry)
    g.add_node(
        "worker", worker
    )  # retries handled inside, so a dead worker degrades instead of crashing the run
    g.add_node("judge", judge, retry_policy=coordinator_retry)
    g.add_node("synthesizer", synthesizer, retry_policy=coordinator_retry)

    g.add_edge(START, "planner")
    g.add_conditional_edges("planner", dispatch, ["worker"])
    g.add_edge("worker", "judge")  # fan in: judge runs once, after every worker in the superstep
    g.add_conditional_edges("judge", route_after_judge, ["worker", "planner", "synthesizer"])
    g.add_edge("synthesizer", END)
    return g.compile()


def run(task: str, llm: LLM, cfg: PipelineConfig | None = None) -> PipelineState:
    graph = build_graph(llm, cfg)
    return graph.invoke(
        {"task": task, "trace": [Event.now("pipeline", "start", detail=task)]}, {"recursion_limit": 50}
    )
