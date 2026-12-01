"""Offline providers. No network, fully deterministic, faults on demand.

Everything outside the model call is the real production path: concurrency,
reducers, routing, retries, checkpoints. Only the text generation is faked.
"""

from __future__ import annotations

import random
import re
import threading
import time
from collections import defaultdict
from typing import Any

from .. import prompts
from ..corpus import parse_context
from ..llm import Meter, TransientLLMError
from ..models import Citation, Coverage, LLMReview, Plan, Subtask, WorkerOutput, WorkerResult


class ProcessCrash(BaseException):  # noqa: N818
    """Simulates the process dying (OOM kill, deploy, laptop lid). It derives
    from BaseException on purpose: application code must not be able to catch
    it, exactly like a real crash."""


_WORD = re.compile(r"[a-záéíóúñ]{4,}", re.IGNORECASE)
_STOP = {"with", "from", "that", "this", "your", "what", "into", "about", "should", "their", "which"}


def keywords(text: str) -> set[str]:
    return {w.lower() for w in _WORD.findall(text)} - _STOP


def est_tokens(text: str) -> int:
    """Roughly 4 characters per token for English. Good enough for budgeting."""
    return max(1, len(text) // 4)


OFF_TOPIC = WorkerOutput(
    summary=(
        "Office coffee machines vary a lot in maintenance cost and team satisfaction. "
        "Bean to cup models are popular with mid sized offices and reduce waste over pods."
    ),
    key_points=["Bean to cup beats pods on waste", "Descale monthly"],
    sources=["internal survey 2025"],
    # a real quote from a real document, attached to the wrong argument: grounding passes, relevance must not
    citations=[
        Citation(source="team-interviews", quote="Engineers asked for preview environments for every pull request.")
    ],
    confidence=0.9,
)
RATE_LIMIT_RETRY_AFTER = 0.15  # seconds the fake provider asks callers to wait
FABRICATED_QUOTE = "Fly.io is 90 percent cheaper than Heroku in every scenario we tested."
SLOPPY = WorkerOutput(summary="TODO: finish this", key_points=[], sources=[], confidence=0.3)


def is_bad(output: WorkerOutput | None) -> bool:
    """True if this is one of the injected bad answers. Used by the benchmark
    to detect bad content that leaked into a final answer."""
    if output is None:
        return False
    fabricated = any(c.quote == FABRICATED_QUOTE for c in output.citations)
    return fabricated or output.summary in (OFF_TOPIC.summary, SLOPPY.summary)


# Simulated latency in seconds at latency_scale=1.0
LATENCY = {"planner": 0.35, "judge": 0.18, "coverage": 0.2, "synthesizer": 0.4, "timeout": 0.5}


def worker_latency(subtask_id: str) -> float:
    idx = int(re.sub(r"\D", "", subtask_id) or 1)
    return 0.45 + (idx * 0.13) % 0.4


class ScriptedLLM:
    """Deterministic provider used by the demo, the tests and CI.

    `behaviors` maps a subtask id to what its worker does on each successive
    call. The last entry repeats forever. Values:

    ok         a solid answer
    timeout    raise TransientLLMError (exercises the worker retry loop)
    rate_limited  a 429 with a Retry-After hint the backoff must respect
    sloppy     an answer that breaks the judge's hard rules
    off_topic  passes the rules but is about something else; only the judge's
               relevance check can catch it
    hallucinate  a good looking answer with one fabricated citation; only the
               grounding check can catch it
    crash      kill the process mid call (exercises checkpoint resume)

    `coverage_gaps` is a queue: each coverage check pops the next list, so
    `[["compliance"], []]` means the first check finds a gap and the second
    does not.

    `latency_scale` multiplies simulated call latency. 0 for tests, 1 for
    demos and timelines.
    """

    def __init__(
        self,
        initial_plan: list[Subtask],
        behaviors: dict[str, list[str]] | None = None,
        coverage_gaps: list[list[str]] | None = None,
        latency_scale: float = 0.0,
        meter: Meter | None = None,
    ) -> None:
        self._initial_plan = initial_plan
        self._behaviors = behaviors or {}
        self._gaps = list(coverage_gaps or [])
        self._calls: dict[str, int] = defaultdict(int)
        self._lock = threading.Lock()  # workers run on a thread pool
        self._active = 0
        self.max_active = 0  # peak simultaneous worker calls, for concurrency tests
        self.latency_scale = latency_scale
        self.meter = meter or Meter()

    def _sleep(self, seconds: float) -> None:
        if self.latency_scale:
            time.sleep(seconds * self.latency_scale)

    def calls(self, subtask_id: str) -> int:
        return self._calls[subtask_id]

    def _mode(self, subtask_id: str, n: int) -> str:
        script = self._behaviors.get(subtask_id, ["ok"])
        return script[min(n, len(script) - 1)]

    # Planner
    def plan(self, task: str, existing: list[Subtask], missing: list[str]) -> Plan:
        with self.meter.measure("planner") as m:
            self._sleep(LATENCY["planner"])
            if not existing:
                out = Plan(subtasks=list(self._initial_plan), rationale="Split by decision criterion.")
            else:
                start = len(existing) + 1
                new = [
                    Subtask(
                        id=f"s{start + i}",
                        title=aspect.capitalize(),
                        instructions=f"Cover {aspect} for the original question. The judge flagged it as missing.",
                    )
                    for i, aspect in enumerate(missing)
                ]
                out = Plan(subtasks=new, rationale=f"Judge reported gaps: {', '.join(missing)}.")
            prompt = prompts.PLANNER.format(task=task, extra=prompts.replan_extra(existing, missing))
            m.tokens(est_tokens(prompt), est_tokens(out.model_dump_json()))
            return out

    # Worker
    def work(self, task: str, subtask: Subtask, feedback: str | None, context: str | None = None) -> WorkerOutput:
        with self._lock:
            n = self._calls[subtask.id]
            self._calls[subtask.id] += 1
        mode = self._mode(subtask.id, n)
        with self._lock:
            self._active += 1
            self.max_active = max(self.max_active, self._active)
        try:
            return self._work(task, subtask, feedback, context, mode, n)
        finally:
            with self._lock:
                self._active -= 1

    def _work(
        self, task: str, subtask: Subtask, feedback: str | None, context: str | None, mode: str, n: int
    ) -> WorkerOutput:
        with self.meter.measure("worker") as m:
            if mode == "crash":
                time.sleep(max(0.05, worker_latency(subtask.id) * self.latency_scale))
                raise ProcessCrash(f"process killed while {subtask.id} was running")
            if mode == "rate_limited":
                raise TransientLLMError("429 rate limited", retry_after=RATE_LIMIT_RETRY_AFTER)
            if mode == "timeout":
                self._sleep(LATENCY["timeout"])
                raise TransientLLMError(f"upstream timeout (call #{n + 1})")
            self._sleep(worker_latency(subtask.id))
            if mode == "sloppy":
                out = SLOPPY
            elif mode == "off_topic":
                out = OFF_TOPIC
            elif mode == "hallucinate":
                out = self._good_answer(task, subtask, feedback, context, fabricate=True)
            else:
                out = self._good_answer(task, subtask, feedback, context)
            prompt = prompts.WORKER.format(
                task=task,
                title=subtask.title,
                instructions=subtask.instructions,
                context=prompts.worker_context(context),
                feedback=prompts.worker_feedback(feedback),
            )
            m.tokens(est_tokens(prompt), est_tokens(out.model_dump_json()))
            return out

    @staticmethod
    def _good_answer(
        task: str, subtask: Subtask, feedback: str | None, context: str | None = None, fabricate: bool = False
    ) -> WorkerOutput:
        topic = subtask.title.lower()
        citations: list[Citation] = []
        docs = parse_context(context or "")
        if docs:
            # cite the retrieved sentence that best matches the subtask, verbatim
            want = keywords(subtask.title + " " + subtask.instructions)
            doc, lines = next(iter(docs.items()))
            best = max(lines, key=lambda ln: len(want & keywords(ln)))
            citations.append(Citation(source=doc, quote=best))
            if fabricate:
                # plausible, on topic, cites a real document, and the sentence is not in it
                citations.append(Citation(source=doc, quote=FABRICATED_QUOTE))
        elif fabricate:
            citations.append(Citation(source="aws-migration-whitepaper-2027", quote=FABRICATED_QUOTE))
        fix_note = " Revised after review: addressed the reviewer's notes." if feedback else ""
        return WorkerOutput(
            summary=(
                f"{subtask.title}: analysed for the question '{task}'. "
                f"{subtask.instructions} The {topic} picture favours a phased approach, "
                f"with the main risk concentrated in the first two weeks.{fix_note}"
            ),
            key_points=[
                f"{subtask.title} does not block the move if it is handled in phase one",
                f"Phasing reduces {topic} exposure without delaying the decision",
                "Numbers should be revalidated with live quotes before signing",
            ],
            sources=[f"vendor docs ({topic})", "public pricing pages", "team interview notes"],
            citations=citations,
            confidence=0.82,
        )

    # Judge
    def review(self, task: str, subtask: Subtask, output: WorkerOutput) -> LLMReview:
        with self.meter.measure("judge") as m:
            self._sleep(LATENCY["judge"])
            # A real but simple relevance signal: does the answer talk about
            # the thing it was asked about? The live judge uses a model.
            wanted = keywords(subtask.title)
            overlap = len(wanted & keywords(output.summary)) / max(len(wanted), 1)
            if overlap == 0:
                out = LLMReview(score=0.35, feedback=f"Answer does not address '{subtask.title}'. Stay on the subtask.")
            else:
                score = round(0.55 + 0.4 * overlap, 2)
                out = LLMReview(score=score, feedback="On topic and specific." if score >= 0.7 else "Too generic.")
            prompt = prompts.JUDGE.format(
                task=task,
                title=subtask.title,
                instructions=subtask.instructions,
                answer=output.model_dump_json(),
            )
            m.tokens(est_tokens(prompt), est_tokens(out.model_dump_json()))
            return out

    def audit(self, task: str, subtask: Subtask, output: WorkerOutput) -> LLMReview:
        with self.meter.measure("audit") as m:
            self._sleep(LATENCY["judge"])
            # Stricter signal: does the answer engage with the instructions,
            # not just the title? This is what catches "mentions cost, is about coffee".
            wanted = keywords(subtask.instructions)
            overlap = len(wanted & keywords(output.summary)) / max(len(wanted), 1)
            score = round(0.4 + 0.6 * overlap, 2)
            feedback = (
                "Carries out the instructions."
                if score >= 0.7
                else f"Mentions the topic but does not do what was asked: {subtask.instructions}"
            )
            out = LLMReview(score=score, feedback=feedback)
            prompt = prompts.AUDIT.format(
                task=task, title=subtask.title, instructions=subtask.instructions, answer=output.model_dump_json()
            )
            m.tokens(est_tokens(prompt), est_tokens(out.model_dump_json()))
            return out

    def coverage(self, task: str, plan: list[Subtask], results: dict[str, WorkerResult]) -> Coverage:
        with self.meter.measure("coverage") as m:
            self._sleep(LATENCY["coverage"])
            with self._lock:
                gaps = self._gaps.pop(0) if self._gaps else []
            already = {s.title.lower() for s in plan}
            out = Coverage(missing_aspects=[g for g in gaps if g.lower() not in already])
            prompt = prompts.COVERAGE.format(task=task, titles=", ".join(s.title for s in plan))
            m.tokens(est_tokens(prompt), est_tokens(out.model_dump_json()))
            return out

    # Synthesizer
    def synthesize(self, task: str, plan: list[Subtask], results: dict[str, WorkerResult], gaps: list[str]) -> str:
        with self.meter.measure("synthesizer") as m:
            self._sleep(LATENCY["synthesizer"])
            lines = [f"Answer to: {task}", ""]
            body = []
            for s in plan:
                r = results.get(s.id)
                if r and r.status == "ok" and r.output and s.title not in gaps:
                    lines.append(f"[{s.title}] {(r.output.key_points or [r.output.summary])[0]}.")
                    body.append(r.output.model_dump_json())
            if gaps:
                lines += [
                    "",
                    f"Not covered with enough confidence: {', '.join(gaps)}. Treat the answer as partial.",
                ]
            else:
                lines += [
                    "",
                    "Recommendation: proceed with a phased migration, revalidating costs before committing.",
                ]
            text = "\n".join(lines)
            prompt = prompts.SYNTH.format(task=task, results="\n".join(body), gaps=", ".join(gaps) or "none")
            m.tokens(est_tokens(prompt), est_tokens(text))
            return text


class RandomFaultLLM(ScriptedLLM):
    """Each worker call fails with probability `p`, split between timeouts,
    sloppy answers and off topic answers. Seeded per (subtask, call) so a run
    is reproducible no matter how threads interleave."""

    MIX = (("timeout", 0.4), ("sloppy", 0.2), ("off_topic", 0.2), ("hallucinate", 0.2))

    def __init__(self, initial_plan: list[Subtask], p: float, seed: int = 0, **kw: Any) -> None:
        super().__init__(initial_plan, **kw)
        self.p, self.seed = p, seed

    def _mode(self, subtask_id: str, n: int) -> str:
        rng = random.Random(f"{self.seed}:{subtask_id}:{n}")
        if rng.random() >= self.p:
            return "ok"
        r, acc = rng.random(), 0.0
        for mode, w in self.MIX:
            acc += w
            if r < acc:
                return mode
        return "ok"
