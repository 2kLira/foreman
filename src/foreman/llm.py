"""Model providers.

The graph never talks to a vendor SDK directly. It talks to the `LLM` protocol
below, which has one method per role. That keeps prompts next to the role that
owns them and lets the whole pipeline run offline with `ScriptedLLM`, a
deterministic stand in that can be told to misbehave on purpose.
"""

from __future__ import annotations

import os
import re
import threading
from collections import defaultdict
from typing import Protocol

from .models import Coverage, LLMReview, Plan, Subtask, WorkerOutput, WorkerResult


class TransientLLMError(RuntimeError):
    """Timeouts, rate limits, 5xx. Worth retrying."""


class LLM(Protocol):
    def plan(self, task: str, existing: list[Subtask], missing: list[str]) -> Plan: ...

    def work(self, task: str, subtask: Subtask, feedback: str | None) -> WorkerOutput: ...

    def review(self, task: str, subtask: Subtask, output: WorkerOutput) -> LLMReview: ...

    def coverage(self, task: str, plan: list[Subtask], results: dict[str, WorkerResult]) -> Coverage: ...

    def synthesize(
        self, task: str, plan: list[Subtask], results: dict[str, WorkerResult], gaps: list[str]
    ) -> str: ...


# Offline provider

_WORD = re.compile(r"[a-záéíóúñ]{4,}", re.IGNORECASE)
_STOP = {"with", "from", "that", "this", "your", "what", "into", "about", "should", "their", "which"}


def keywords(text: str) -> set[str]:
    return {w.lower() for w in _WORD.findall(text)} - _STOP


class ScriptedLLM:
    """Deterministic provider used by the demo, the tests and CI.

    `behaviors` maps a subtask id to the sequence of things its worker does on
    each successive call. The last entry repeats forever. Possible values:

    ok         a solid answer
    timeout    raise TransientLLMError (exercises the worker retry loop)
    sloppy     an answer that breaks the judge's hard rules
    off_topic  an answer that passes the rules but is about something else,
               so only the judge's relevance check can catch it

    `coverage_gaps` is a list of lists. Each coverage check pops the next one,
    so `[["compliance"], []]` means "the first review finds a gap, the second
    is satisfied".
    """

    def __init__(
        self,
        initial_plan: list[Subtask],
        behaviors: dict[str, list[str]] | None = None,
        coverage_gaps: list[list[str]] | None = None,
    ) -> None:
        self._initial_plan = initial_plan
        self._behaviors = behaviors or {}
        self._gaps = list(coverage_gaps or [])
        self._calls: dict[str, int] = defaultdict(int)
        self._lock = threading.Lock()  # workers run on a thread pool

    # Planner
    def plan(self, task: str, existing: list[Subtask], missing: list[str]) -> Plan:
        if not existing:
            return Plan(subtasks=list(self._initial_plan), rationale="Split by decision criterion.")
        start = len(existing) + 1
        new = [
            Subtask(
                id=f"s{start + i}",
                title=aspect.capitalize(),
                instructions=f"Cover {aspect} for the original question. The judge flagged it as missing.",
            )
            for i, aspect in enumerate(missing)
        ]
        return Plan(subtasks=new, rationale=f"Judge reported gaps: {', '.join(missing)}.")

    # Worker
    def work(self, task: str, subtask: Subtask, feedback: str | None) -> WorkerOutput:
        with self._lock:
            n = self._calls[subtask.id]
            self._calls[subtask.id] += 1
        script = self._behaviors.get(subtask.id, ["ok"])
        mode = script[min(n, len(script) - 1)]

        if mode == "timeout":
            raise TransientLLMError(f"upstream timeout after 30s (call #{n + 1})")
        if mode == "sloppy":
            return WorkerOutput(summary="TODO: finish this", key_points=[], sources=[], confidence=0.3)
        if mode == "off_topic":
            return WorkerOutput(
                summary=(
                    "Office coffee machines vary a lot in maintenance cost and team satisfaction. "
                    "Bean to cup models are popular with mid sized offices and reduce waste over pods."
                ),
                key_points=["Bean to cup beats pods on waste", "Descale monthly"],
                sources=["internal survey 2025"],
                confidence=0.9,
            )

        topic = subtask.title.lower()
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
            confidence=0.82,
        )

    # Judge
    def review(self, task: str, subtask: Subtask, output: WorkerOutput) -> LLMReview:
        # A real but simple relevance signal: does the answer talk about the
        # thing it was asked about?
        wanted = keywords(subtask.title)
        overlap = len(wanted & keywords(output.summary)) / max(len(wanted), 1)
        score = round(0.55 + 0.4 * overlap, 2)
        if overlap == 0:
            return LLMReview(
                score=0.35, feedback=f"Answer does not address '{subtask.title}'. Stay on the subtask."
            )
        return LLMReview(score=score, feedback="On topic and specific." if score >= 0.7 else "Too generic.")

    def coverage(self, task: str, plan: list[Subtask], results: dict[str, WorkerResult]) -> Coverage:
        with self._lock:
            gaps = self._gaps.pop(0) if self._gaps else []
        already = {s.title.lower() for s in plan}
        return Coverage(missing_aspects=[g for g in gaps if g.lower() not in already])

    # Synthesizer
    def synthesize(
        self, task: str, plan: list[Subtask], results: dict[str, WorkerResult], gaps: list[str]
    ) -> str:
        lines = [f"Answer to: {task}", ""]
        for s in plan:
            r = results.get(s.id)
            if r and r.status == "ok" and r.output and s.title not in gaps:
                lines.append(f"[{s.title}] {r.output.key_points[0]}.")
        if gaps:
            lines += [
                "",
                "Not covered with enough confidence: "
                + ", ".join(gaps)
                + ". Treat the recommendation as partial.",
            ]
        else:
            lines += [
                "",
                "Recommendation: proceed with a phased migration, revalidating costs before committing.",
            ]
        return "\n".join(lines)


# Live provider (Anthropic via LangChain)

PLANNER_PROMPT = """You are the planner in a planner/workers/judge pipeline.
Break the task into 2 to 5 independent subtasks that can be researched in parallel.
Each subtask needs a short id (s1, s2, ...), a title and concrete instructions.
Task: {task}
{extra}"""

WORKER_PROMPT = """You are a worker. Solve only your subtask, be concrete, list sources you relied on,
and give an honest confidence between 0 and 1.
Overall task: {task}
Your subtask: {title}
Instructions: {instructions}
{feedback}"""

JUDGE_PROMPT = """You are a strict reviewer. Score from 0 to 1 how well this answer solves the subtask
(relevance, specificity, correctness). Give one or two sentences of actionable feedback.
Overall task: {task}
Subtask: {title} :: {instructions}
Answer: {answer}"""

COVERAGE_PROMPT = """You review a plan for completeness. List decision relevant aspects of the task that
no subtask covers. Return an empty list if the plan is complete. Be conservative.
Task: {task}
Subtasks: {titles}"""

SYNTH_PROMPT = """Write the final answer to the task using only the accepted worker results below.
If gaps are listed, say clearly which parts are not covered.
Task: {task}
Results:
{results}
Gaps: {gaps}"""


class AnthropicLLM:
    """Live provider. Requires `pip install -e .[anthropic]` and ANTHROPIC_API_KEY."""

    def __init__(self, model: str | None = None) -> None:
        try:
            from langchain_anthropic import ChatAnthropic
        except ImportError as e:  # pragma: no cover
            raise SystemExit("Live mode needs the extra: pip install -e '.[anthropic]'") from e
        self._chat = ChatAnthropic(
            model=model or os.getenv("FOREMAN_MODEL", "claude-sonnet-5-5"),
            max_retries=0,  # retries are the pipeline's job, not the SDK's
            timeout=60,
        )

    def _structured(self, schema, prompt: str):
        try:
            return self._chat.with_structured_output(schema, method="json_schema").invoke(prompt)
        except Exception as e:  # pragma: no cover - network dependent
            if _is_transient(e):
                raise TransientLLMError(str(e)) from e
            raise

    def plan(self, task, existing, missing):
        extra = ""
        if existing:
            extra = (
                "Existing subtasks: "
                + ", ".join(f"{s.id} {s.title}" for s in existing)
                + f"\nAdd subtasks ONLY for these missing aspects: {', '.join(missing)}."
                + f"\nNumber new ids starting at s{len(existing) + 1}."
            )
        return self._structured(Plan, PLANNER_PROMPT.format(task=task, extra=extra))

    def work(self, task, subtask, feedback):
        fb = f"A reviewer rejected your previous attempt: {feedback}" if feedback else ""
        return self._structured(
            WorkerOutput,
            WORKER_PROMPT.format(
                task=task, title=subtask.title, instructions=subtask.instructions, feedback=fb
            ),
        )

    def review(self, task, subtask, output):
        return self._structured(
            LLMReview,
            JUDGE_PROMPT.format(
                task=task,
                title=subtask.title,
                instructions=subtask.instructions,
                answer=output.model_dump_json(),
            ),
        )

    def coverage(self, task, plan, results):
        return self._structured(
            Coverage, COVERAGE_PROMPT.format(task=task, titles=", ".join(s.title for s in plan))
        )

    def synthesize(self, task, plan, results, gaps):  # pragma: no cover - network dependent
        body = "\n".join(
            f"- {s.title}: {results[s.id].output.model_dump_json()}"
            for s in plan
            if s.id in results and results[s.id].status == "ok" and s.title not in gaps
        )
        msg = self._chat.invoke(SYNTH_PROMPT.format(task=task, results=body, gaps=", ".join(gaps) or "none"))
        return msg.content if isinstance(msg.content, str) else str(msg.content)


def _is_transient(e: Exception) -> bool:  # pragma: no cover
    try:
        import anthropic

        return isinstance(
            e,
            (
                anthropic.RateLimitError,
                anthropic.APITimeoutError,
                anthropic.APIConnectionError,
                anthropic.InternalServerError,
            ),
        )
    except ImportError:
        return False
