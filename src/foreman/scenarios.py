"""Reproducible scenarios. Each one forces the pipeline down a specific path.

Every scenario uses the same task and the same initial plan; only the
misbehaviour injected into the offline model changes. That makes the traces
easy to compare side by side.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .graph import PipelineConfig
from .llm import ScriptedLLM
from .models import Subtask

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

    def llm(self) -> ScriptedLLM:
        return ScriptedLLM(PLAN, self.behaviors, self.coverage_gaps)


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
