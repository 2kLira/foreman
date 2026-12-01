"""Prompts, one per role. Shared by the live provider and by the offline
provider's token estimates, so simulated usage tracks real prompt sizes."""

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
{feedback}"""

JUDGE = """You are a strict reviewer. Score from 0 to 1 how well this answer solves the subtask
(relevance, specificity, correctness). Give one or two sentences of actionable feedback.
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


def worker_feedback(feedback: str | None) -> str:
    return f"A reviewer rejected your previous attempt: {feedback}" if feedback else ""


def replan_extra(existing, missing) -> str:
    if not existing:
        return ""
    return (
        "Existing subtasks: "
        + ", ".join(f"{s.id} {s.title}" for s in existing)
        + f"\nAdd subtasks ONLY for these missing aspects: {', '.join(missing)}."
        + f"\nNumber new ids starting at s{len(existing) + 1}."
    )
