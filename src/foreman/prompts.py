"""Prompts, one per role. Shared by the live provider and by the offline
provider's token estimates, so simulated usage tracks real prompt sizes."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .models import Subtask

PLANNER = """You are the planner in a planner/workers/judge pipeline.
Break the task into 2 to 5 independent subtasks that can be researched in parallel.
Each subtask needs a short id (s1, s2, ...), a title and concrete instructions.
Task: {task}
{extra}"""

WORKER = """You are a worker. Solve only your subtask, be concrete, list sources you relied on,
and give an honest confidence between 0 and 1.
Overall task: {task}
Your subtask: {title}
Instructions: {instructions}
{context}{feedback}"""

JUDGE = """You are a strict reviewer. Score from 0 to 1 how well this answer solves the subtask
(relevance, specificity, correctness). Give one or two sentences of actionable feedback.
Overall task: {task}
Subtask: {title} :: {instructions}
Answer: {answer}"""

AUDIT = """You are the second reviewer. A first reviewer gave this answer a narrow pass. Be skeptical:
check that the answer actually carries out the subtask's instructions, not just that it mentions the topic.
Answers that are fluent but about something else must score below 0.5. Score from 0 to 1 and say what is
missing in one or two sentences.
Overall task: {task}
Subtask: {title} :: {instructions}
Answer: {answer}"""

COVERAGE = """You review a plan for completeness. List decision relevant aspects of the task that
no subtask covers. Return an empty list if the plan is complete. Be conservative.
Task: {task}
Subtasks: {titles}"""

SYNTH = """Write the final answer to the task using only the accepted worker results below.
If gaps are listed, say clearly which parts are not covered.
Task: {task}
Results:
{results}
Gaps: {gaps}"""


def worker_context(context: str | None) -> str:
    if not context:
        return ""
    return (
        "Sources you may use. Every claim must be backed by an entry in `citations` with the document id in\n"
        "brackets as `source` and an exact, verbatim sentence from that document as `quote`. Never cite\n"
        "anything that is not below.\n" + context + "\n"
    )


def worker_feedback(feedback: str | None) -> str:
    return f"A reviewer rejected your previous attempt: {feedback}" if feedback else ""


def replan_extra(existing: Sequence[Subtask], missing: Sequence[str]) -> str:
    if not existing:
        return ""
    return (
        "Existing subtasks: "
        + ", ".join(f"{s.id} {s.title}" for s in existing)
        + f"\nAdd subtasks ONLY for these missing aspects: {', '.join(missing)}."
        + f"\nNumber new ids starting at s{len(existing) + 1}."
    )
