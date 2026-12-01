"""Reproducible scenarios. Each one forces the pipeline down a specific path.

Every scenario uses the same task and the same initial plan; only the
misbehaviour injected into the offline model changes. That makes the traces
easy to compare side by side.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any

from .corpus import Corpus
from .graph import PipelineConfig
from .llm import Usage
from .models import HumanDecision, Subtask
from .providers.scripted import ProcessCrash, ScriptedLLM
from .runner import Execution, OnEvent
from .state import Event, PipelineState

DEMO_CORPUS = Corpus.bundled()

TASK = "Should a 12 person startup move its backend from Heroku to AWS, Fly.io or Render this quarter?"

PLAN = [
    Subtask(
        id="s1",
        title="Cost comparison",
        instructions="Estimate monthly cost at current load and at 3x load for each option.",
    ),
    Subtask(
        id="s2",
        title="Migration effort",
        instructions="Estimate engineering weeks and the riskiest steps of the move.",
    ),
    Subtask(
        id="s3",
        title="Operational risk",
        instructions="Compare on call burden, observability and failure modes.",
    ),
]


@dataclass
class Scenario:
    name: str
    title: str
    story: str
    expect: str
    behaviors: dict[str, list[str]] = field(default_factory=dict)
    coverage_gaps: list[list[str]] = field(default_factory=list)
    config: PipelineConfig = field(default_factory=PipelineConfig)
    decisions: list[HumanDecision] = field(default_factory=list)

    def __post_init__(self) -> None:
        # every scenario researches against the same bundled notes, so citations are checked everywhere
        if self.config.corpus is None:
            self.config = replace(self.config, corpus=DEMO_CORPUS)

    def llm(self, latency_scale: float = 0.0) -> ScriptedLLM:
        return ScriptedLLM(PLAN, self.behaviors, self.coverage_gaps, latency_scale=latency_scale)


@dataclass
class Played:
    state: PipelineState
    llm: ScriptedLLM
    crashed: bool = False
    asked: list[dict[str, Any]] = field(default_factory=list)

    @property
    def usage(self) -> dict[str, Usage]:
        return self.llm.meter.by_role()


def play(sc: Scenario, on_event: OnEvent | None = None, latency_scale: float = 0.0) -> Played:
    """Run a scenario end to end, including crash recovery and scripted human answers."""
    llm = sc.llm(latency_scale)
    cfg = sc.config
    if latency_scale:  # make backoff visible next to simulated latency
        cfg = PipelineConfig(**{**cfg.__dict__, "backoff_base": 0.1 * latency_scale})
    answers = iter(sc.decisions)
    asked: list[dict[str, Any]] = []

    def decide(payload: dict[str, Any]) -> HumanDecision:
        asked.append(payload)
        return next(answers, HumanDecision(action="accept_partial", note="no more retries"))

    ex = Execution(llm, cfg)
    try:
        return Played(ex.start(TASK, on_event, decide), llm, asked=asked)
    except ProcessCrash as e:
        if on_event:
            on_event(Event.now("pipeline", "crash", detail=str(e)))
        # A new process would build a new graph against the same durable checkpointer.
        revived = Execution(llm, cfg, checkpointer=ex.checkpointer, thread_id=ex.thread_id)
        if on_event:
            on_event(Event.now("pipeline", "resume", detail=f"thread {ex.thread_id} from last checkpoint"))
        state = revived.resume(on_event, decide)
        return Played(state, llm, crashed=True, asked=asked)


SCENARIOS: dict[str, Scenario] = {
    s.name: s
    for s in [
        Scenario(
            name="happy_path",
            title="Everything works first time",
            story="Three workers run in parallel, the judge accepts all three in one round.",
            expect="1 round, 3 worker calls, verdict accept, complete answer.",
        ),
        Scenario(
            name="transient_retry",
            title="Worker 2 hits a timeout",
            story="The migration worker times out twice, then succeeds. The retry happens inside the worker "
            "with exponential backoff, so the judge only ever sees the good result.",
            expect="1 round, s2 needs 3 attempts, verdict accept. Judge is never involved in the retry.",
            behaviors={"s2": ["timeout", "timeout", "ok"]},
        ),
        Scenario(
            name="judge_rejects",
            title="Worker 2 hands in sloppy work",
            story="s2 returns a placeholder answer with no sources. The judge's hard rules reject it without "
            "spending a model call, and the violations become feedback. Only s2 reruns; s1 and s3 are kept.",
            expect="2 rounds, s2 runs twice, s1/s3 once, verdict accept.",
            behaviors={"s2": ["sloppy", "ok"]},
        ),
        Scenario(
            name="off_topic",
            title="Worker 3 answers the wrong question",
            story="s3 returns a well formed, confident answer about something unrelated. "
            "It passes every hard rule, so only the judge's semantic review catches it.",
            expect="2 rounds, s3 rejected by the LLM layer (not the rules), then accepted.",
            behaviors={"s3": ["off_topic", "ok"]},
        ),
        Scenario(
            name="hallucinated_citation",
            title="Worker 2 invents a source",
            story="s2 writes a strong, on topic answer and backs it with a quote from a real document in the "
            "corpus. The quote is not in that document. Rules pass, the LLM review passes, the audit is never "
            "triggered. The grounding check compares the quote against the source text and rejects it.",
            expect="2 rounds, s2 rejected by [grounding], redone with verbatim quotes, verdict accept.",
            behaviors={"s2": ["hallucinate", "ok"]},
        ),
        Scenario(
            name="replan",
            title="The plan itself was incomplete",
            story="All three workers succeed, but the judge notices nobody looked at "
            "compliance and data residency. "
            "Control goes back to the planner, which adds one subtask. Only the new subtask runs.",
            expect="2 rounds, plan grows from 3 to 4 subtasks, s4 is the only new worker call.",
            coverage_gaps=[["compliance and data residency"], []],
        ),
        Scenario(
            name="degraded",
            title="A dependency is down for good",
            story="s2 times out on every attempt in every round. After max_rounds the pipeline stops trying, "
            "ships the parts it trusts and states exactly what is missing instead of inventing it.",
            expect="3 rounds x 3 attempts on s2, verdict give_up, partial answer naming the gap.",
            behaviors={"s2": ["timeout"]},
        ),
        Scenario(
            name="crash_resume",
            title="The process dies mid round",
            story="s1 and s2 finish, then the process is killed while s3 is still running. A new process "
            "resumes the same thread from the checkpointer. LangGraph kept the finished siblings' writes, "
            "so only s3 runs again.",
            expect="1 crash, s1 and s2 called once in total, s3 called twice, verdict accept.",
            behaviors={"s3": ["crash", "ok"]},
        ),
        Scenario(
            name="human_review",
            title="A human decides instead of giving up",
            story="Same outage as `degraded`, but with human_review on. When the automatic rounds run out "
            "the graph pauses on an interrupt and asks. The reviewer knows the provider just recovered "
            "and grants one more round, with a note that is passed to the worker.",
            expect="Pauses after round 3, human answers retry, round 4 succeeds, verdict accept.",
            behaviors={"s2": ["timeout"] * 9 + ["ok"]},
            config=PipelineConfig(human_review=True),
            decisions=[HumanDecision(action="retry", note="Provider status page says the outage is resolved.")],
        ),
        Scenario(
            name="over_budget",
            title="The same chaos, on a hard budget",
            story="The chaos scenario again, but the run may use at most 8 model calls. Round 1 spends exactly "
            "that. The judge sees the budget is gone, skips the repair round it would normally start, and the "
            "synthesizer (always allowed, so the caller gets an answer) ships the one verified part with every gap "
            "named.",
            expect="1 round, 8 calls plus the final synthesis, verdict give_up with the budget as the stated reason.",
            behaviors={"s1": ["timeout", "ok"], "s2": ["sloppy", "ok"], "s3": ["off_topic", "ok"]},
            coverage_gaps=[["compliance and data residency"], []],
            config=PipelineConfig(max_model_calls=8),
        ),
        Scenario(
            name="chaos",
            title="Several things go wrong at once",
            story="s1 times out once, s2 is sloppy, s3 is off topic, and the plan is missing a subtask. "
            "Each failure is routed to the mechanism built for it.",
            expect="Converges in 2 rounds with all 4 subtasks accepted.",
            behaviors={"s1": ["timeout", "ok"], "s2": ["sloppy", "ok"], "s3": ["off_topic", "ok"]},
            coverage_gaps=[["compliance and data residency"], []],
        ),
    ]
}
