"""The pipeline: planner, parallel workers, judge, optional human, synthesizer.

    START -> planner -> (Send x N) worker -> judge -> synthesizer -> END
                ^                   ^          |  \\
                |                   +- revise -+   +-> human_review (interrupt)
                +----------- replan -----------+         | retry: one more round
                                                         | accept_partial: synthesize

Two different kinds of "retry" live here on purpose:

1. Transient failures (timeouts, rate limits) are retried inside the worker
   with exponential backoff. They say nothing about quality, so the judge
   never hears about them unless every attempt fails.
2. Quality failures are the judge's call. A rejected subtask is sent back to a
   fresh worker together with the judge's feedback, and only that subtask
   reruns. Accepted work is never redone.

With a checkpointer every superstep is persisted, so a crashed run resumes
where it died: workers that already finished are not called again.
"""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field
from typing import Any, cast

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import RetryPolicy, Send, interrupt

from . import rules
from .corpus import Corpus
from .judging import judge_output
from .llm import LLM, TransientLLMError
from .models import HumanDecision, Review, Subtask, WorkerResult
from .state import Event, PipelineState, Update, WorkerInput


@dataclass
class PipelineConfig:
    max_rounds: int = 3  # automatic judge cycles before giving up or escalating
    worker_max_attempts: int = 3  # transient retries per worker per round
    backoff_base: float = 0.05  # seconds; doubles each attempt
    pass_score: float = 0.7  # judge LLM score needed to accept
    audit_margin: float = 0.1  # scores in [pass, pass + margin) get a stricter second review; 0 disables
    max_subtasks: int = 6
    check_coverage: bool = True
    judge_enabled: bool = True  # False accepts any answer that arrives (benchmark baseline)
    human_review: bool = False  # interrupt for a human decision instead of giving up
    max_concurrency: int | None = None  # cap on simultaneous model calls across workers and reviews
    max_model_calls: int | None = None  # hard budgets, checked between rounds
    max_cost_usd: float | None = None
    rule_config: rules.RuleConfig = field(default_factory=rules.RuleConfig)
    corpus: Corpus | None = None  # with a corpus, workers get retrieved context and citations are verified
    grounding: bool = True  # check citations against the corpus (no effect without one)
    retrieval_k: int = 2


def worst_case_calls(cfg: PipelineConfig) -> int:
    """Upper bound on model calls for one run without human granted rounds.
    Property tests check every generated run against it."""
    r, k, a = cfg.max_rounds, cfg.max_subtasks, cfg.worker_max_attempts
    workers = r * k * a
    reviews = r * k  # first reviewer, at most once per subtask per round
    audits = r * k if cfg.audit_margin > 0 else 0
    coverage = max(r - 1, 0)
    planner = r  # initial plan plus at most one replan per remaining round
    return workers + reviews + audits + coverage + planner + 1  # + synthesizer


# Types that live in checkpoints. LangGraph's serializer wants them allowlisted.
_CHECKPOINT_TYPES = [
    ("foreman.models", n) for n in ("Subtask", "Citation", "WorkerOutput", "WorkerResult", "Review", "HumanDecision")
] + [("foreman.state", "Event")]


def serializer() -> JsonPlusSerializer:
    return JsonPlusSerializer(allowed_msgpack_modules=_CHECKPOINT_TYPES)


def make_checkpointer(path: str | None = None) -> BaseCheckpointSaver[str]:
    """In memory by default. With a path, a SQLite file that survives restarts
    (needs `pip install -e '.[durable]'`)."""
    if path is None:
        return InMemorySaver(serde=serializer())
    import sqlite3

    from langgraph.checkpoint.sqlite import SqliteSaver

    saver: BaseCheckpointSaver[str] = SqliteSaver(sqlite3.connect(path, check_same_thread=False), serde=serializer())
    return saver


def initial_state(task: str) -> PipelineState:
    return {"task": task, "trace": [Event.now("pipeline", "start", detail=task)]}


def build_graph(
    llm: LLM,
    cfg: PipelineConfig | None = None,
    checkpointer: BaseCheckpointSaver[str] | None = None,
    stop: threading.Event | None = None,
) -> CompiledStateGraph[PipelineState, None, PipelineState, PipelineState]:
    """`stop`, when set, cancels cooperatively: workers skip remaining attempts and the
    judge ends the run with what is already verified."""
    cfg = cfg or PipelineConfig()
    stop = stop or threading.Event()
    # one semaphore for every concurrent model call, so a fan out of 6 workers cannot exceed a provider limit
    slot: AbstractContextManager[Any] = (
        threading.BoundedSemaphore(cfg.max_concurrency) if cfg.max_concurrency else nullcontext()
    )
    if cfg.human_review and checkpointer is None:
        checkpointer = make_checkpointer()  # interrupts need somewhere to park the run
    coordinator_retry = RetryPolicy(
        max_attempts=3,
        initial_interval=max(cfg.backoff_base, 0.001),
        jitter=False,
        retry_on=TransientLLMError,
    )

    def round_limit(state: PipelineState) -> int:
        return cfg.max_rounds + state.get("extra_rounds", 0)

    # Planner
    def planner(state: PipelineState) -> Update:
        t0 = time.time()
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
        kind = "replan" if existing else "plan"
        detail = ", ".join(f"{s.id}:{s.title}" for s in new) or "no new subtasks"
        return {
            "plan": existing + new,
            "pending": carried + [s.id for s in new],
            "missing": [],
            "round": state.get("round", 1),
            "trace": [Event.span("planner", kind, t0, detail=detail)],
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
    def worker(state: WorkerInput) -> Update:
        st, rnd = state["subtask"], state["round"]
        events = [
            Event.now(
                "worker",
                "start",
                st.id,
                f"round {rnd}" + (", with judge feedback" if state["feedback"] else ""),
            )
        ]
        last_error, attempt = "", 0
        context = cfg.corpus.context(f"{st.title} {st.instructions}", cfg.retrieval_k) if cfg.corpus else None
        for attempt in range(1, cfg.worker_max_attempts + 1):
            if stop.is_set():
                last_error = "cancelled"
                events.append(Event.now("worker", "cancelled", st.id, f"before attempt {attempt}"))
                break
            t0 = time.time()
            try:
                with slot:
                    out = llm.work(state["task"], st, state["feedback"], context)
            except TransientLLMError as e:
                last_error = str(e)
                if attempt < cfg.worker_max_attempts:
                    delay = max(cfg.backoff_base * 2 ** (attempt - 1), e.retry_after or 0.0)
                    events.append(Event.span("worker", "retry", t0, st.id, f"attempt {attempt} failed ({e})"))
                    t1 = time.time()
                    stop.wait(delay)  # sleeps, but wakes immediately on cancel
                    events.append(Event.span("worker", "backoff", t1, st.id, f"before attempt {attempt + 1}"))
                    continue
                events.append(Event.span("worker", "exhausted", t0, st.id, f"{attempt} attempts, last error: {e}"))
                break
            except Exception as e:  # noqa: BLE001  malformed output etc: don't retry blindly, let the judge decide
                last_error = f"{type(e).__name__}: {e}"
                events.append(Event.span("worker", "error", t0, st.id, last_error))
                break
            else:
                events.append(
                    Event.span("worker", "done", t0, st.id, f"attempt {attempt}, confidence {out.confidence:.2f}")
                )
                result = WorkerResult(subtask_id=st.id, status="ok", output=out, attempts=attempt, round=rnd)
                return {"results": {st.id: result}, "trace": events}
        result = WorkerResult(subtask_id=st.id, status="failed", error=last_error, attempts=attempt, round=rnd)
        return {"results": {st.id: result}, "trace": events}

    def over_budget() -> str | None:
        if stop.is_set():
            return "cancelled"
        used = llm.meter.total()
        if cfg.max_model_calls is not None and used.calls >= cfg.max_model_calls:
            return f"budget: {used.calls} of {cfg.max_model_calls} model calls used"
        if cfg.max_cost_usd is not None and (cost := llm.meter.cost(used)) >= cfg.max_cost_usd:
            return f"budget: ${cost:.4f} of ${cfg.max_cost_usd:.4f} spent"
        return None

    # Judge
    def review_one(task: str, s: Subtask, r: WorkerResult) -> tuple[Review, Event]:
        t0 = time.time()
        if r.status == "failed":
            rev = Review(subtask_id=s.id, passed=False, score=0.0, feedback=f"Worker failed: {r.error}")
            layer = "worker"
        elif r.output is None:  # unreachable: ok results always carry output; keeps the type checker honest
            raise AssertionError(f"result {s.id} is ok but has no output")
        elif not cfg.judge_enabled:
            rev = Review(subtask_id=s.id, passed=True, score=1.0, feedback="Judge disabled.")
            layer = "off"
        else:
            with slot:
                rev, layer = judge_output(llm, cfg, task, s, r.output)
        kind = "accept" if rev.passed else "reject"
        return rev, Event.span("judge", kind, t0, s.id, f"[{layer}] score {rev.score:.2f}. {rev.feedback}")

    def judge(state: PipelineState) -> Update:
        plan, results, rnd = state["plan"], state["results"], state["round"]
        reviews: dict[str, Review] = dict(state.get("reviews", {}))
        todo = [
            (s, results[s.id])
            for s in plan
            if s.id in results and not (s.id in reviews and reviews[s.id].passed)  # accepted work is final
        ]
        # reviews are independent, so they run concurrently like the workers did
        with ThreadPoolExecutor(max_workers=max(1, len(todo))) as pool:
            reviewed = list(pool.map(lambda sr: review_one(state["task"], *sr), todo))
        events = [e for _, e in reviewed]
        for rev, _ in reviewed:
            reviews[rev.subtask_id] = rev

        rejected = [s.id for s in plan if not (s.id in reviews and reviews[s.id].passed)]
        missing: list[str] = []
        if cfg.check_coverage and cfg.judge_enabled and rnd < round_limit(state) and len(plan) < cfg.max_subtasks:
            t0 = time.time()
            missing = llm.coverage(state["task"], plan, results).missing_aspects
            if missing:
                events.append(Event.span("judge", "gap", t0, detail="plan misses: " + ", ".join(missing)))

        by_id = {s.id: s.title for s in plan}
        update: Update = {
            "reviews": reviews,
            "pending": rejected,
            "missing": missing,
            "feedback": {i: reviews[i].feedback for i in rejected},
        }
        over = over_budget()
        if not rejected and not missing:
            update.update(verdict="accept", gaps=[])
        elif over:
            # a budget is a hard limit: no more rounds and no escalation, ship what is verified
            update.update(verdict="give_up", gaps=[by_id[i] for i in rejected] + missing, stop_reason=over)
        elif rnd >= round_limit(state):
            update["verdict"] = "escalate" if cfg.human_review else "give_up"
            update["gaps"] = [by_id[i] for i in rejected] + missing
        else:
            update.update(verdict="replan" if missing else "revise", round=rnd + 1)
        why = f" ({update['stop_reason']})" if update.get("stop_reason") else ""
        events.append(Event.now("judge", "verdict", detail=f"{update['verdict']} after round {rnd}{why}"))
        return {**update, "trace": events}

    def route_after_judge(state: PipelineState) -> str | list[Send]:
        v = state["verdict"]
        if v in ("accept", "give_up"):
            return "synthesizer"
        if v == "escalate":
            return "human_review"
        if v == "replan":
            return "planner"
        return dispatch(state)  # revise: re-send only the rejected subtasks

    # Human in the loop
    def human_review(state: PipelineState) -> Update:
        # interrupt() parks the run in the checkpointer and surfaces this payload.
        # The node re-executes from the top on resume, so nothing before it may
        # have side effects. It only reads state.
        raw = interrupt(
            {
                "question": "Automatic rounds are exhausted. Retry once more, or ship a partial answer?",
                "round": state["round"],
                "gaps": state["gaps"],
                "reasons": {i: state["feedback"][i] for i in state["pending"]},
            }
        )
        decision = HumanDecision.model_validate(raw)
        detail = decision.note or decision.action
        if decision.action == "retry":
            note = f" Reviewer note: {decision.note}" if decision.note else ""
            return {
                "verdict": "revise",
                "round": state["round"] + 1,
                "extra_rounds": state.get("extra_rounds", 0) + 1,
                "feedback": {i: f + note for i, f in state["feedback"].items()},
                "trace": [Event.now("human", "retry", detail=detail)],
            }
        return {"verdict": "give_up", "trace": [Event.now("human", "accept_partial", detail=detail)]}

    def route_after_human(state: PipelineState) -> str | list[Send]:
        return "synthesizer" if state["verdict"] == "give_up" else dispatch(state)

    # Synthesizer
    def synthesizer(state: PipelineState) -> Update:
        t0 = time.time()
        gaps = state.get("gaps", [])
        reviews = state.get("reviews", {})
        # only reviewed and accepted work may reach the answer
        accepted = {i: r for i, r in state["results"].items() if i in reviews and reviews[i].passed}
        final = llm.synthesize(state["task"], state["plan"], accepted, gaps)
        kind = "partial" if gaps else "complete"
        return {"final": final, "trace": [Event.span("synthesizer", kind, t0, detail=f"{len(gaps)} gap(s)")]}

    g = StateGraph(PipelineState)
    g.add_node("planner", planner, retry_policy=coordinator_retry)
    # no RetryPolicy on purpose: the worker owns its retries so a dead worker degrades instead of crashing
    g.add_node("worker", worker, input_schema=WorkerInput)
    g.add_node("judge", judge, retry_policy=coordinator_retry)
    g.add_node("human_review", human_review)
    g.add_node("synthesizer", synthesizer, retry_policy=coordinator_retry)

    g.add_edge(START, "planner")
    g.add_conditional_edges("planner", dispatch, ["worker"])
    g.add_edge("worker", "judge")  # fan in: judge runs once, after every worker in the superstep
    g.add_conditional_edges("judge", route_after_judge, ["worker", "planner", "human_review", "synthesizer"])
    g.add_conditional_edges("human_review", route_after_human, ["worker", "synthesizer"])
    g.add_edge("synthesizer", END)
    return g.compile(checkpointer=checkpointer)


def run(
    task: str,
    llm: LLM,
    cfg: PipelineConfig | None = None,
    *,
    checkpointer: BaseCheckpointSaver[str] | None = None,
    thread_id: str = "run",
) -> PipelineState:
    """One shot, blocking run. For streaming, resume and human review use `foreman.runner.Execution`."""
    graph = build_graph(llm, cfg, checkpointer)
    out = graph.invoke(initial_state(task), {"recursion_limit": 100, "configurable": {"thread_id": thread_id}})
    return cast(PipelineState, out)
