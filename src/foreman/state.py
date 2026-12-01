"""Graph state and reducers.

Workers run in parallel inside the same LangGraph superstep, so any key they
write to needs a reducer. Without one, two workers finishing together would
overwrite each other and LangGraph raises InvalidUpdateError.
"""

from __future__ import annotations

import operator
import time
from typing import Annotated, Any, TypeAlias, TypedDict

from pydantic import BaseModel

from .models import Review, Subtask, Verdict, WorkerResult


def merge_dicts(left: dict[str, Any], right: dict[str, Any]) -> dict[str, Any]:
    """Merge parallel worker writes. A later write for the same key wins,
    which is exactly what we want when a subtask is redone."""
    return {**(left or {}), **(right or {})}


class Event(BaseModel):
    """One line of the execution trace. Cheap, serialisable, test friendly."""

    t: float  # wall clock start, so traces survive a checkpoint resume
    node: str
    kind: str
    subtask: str | None = None
    detail: str = ""
    dur: float = 0.0  # seconds; 0 for point events

    @classmethod
    def now(cls, node: str, kind: str, subtask: str | None = None, detail: str = "") -> Event:
        return cls(t=time.time(), node=node, kind=kind, subtask=subtask, detail=detail)

    @classmethod
    def span(cls, node: str, kind: str, start: float, subtask: str | None = None, detail: str = "") -> Event:
        """An event that covers [start, now]. Used for model calls and backoff waits."""
        return cls(t=start, dur=time.time() - start, node=node, kind=kind, subtask=subtask, detail=detail)


# What a node returns: a partial state update.
Update: TypeAlias = dict[str, Any]


class PipelineState(TypedDict, total=False):
    task: str
    plan: list[Subtask]
    # subtask ids the next dispatch should run
    pending: list[str]
    # judge feedback addressed to a specific subtask, consumed on redo
    feedback: dict[str, str]
    # aspects the judge says the plan forgot, consumed by the planner
    missing: list[str]
    results: Annotated[dict[str, WorkerResult], merge_dicts]
    reviews: dict[str, Review]
    round: int
    verdict: Verdict
    final: str
    gaps: list[str]
    # rounds granted by a human after the automatic budget ran out
    extra_rounds: int
    # why the run stopped early, when it did (e.g. a budget)
    stop_reason: str
    trace: Annotated[list[Event], operator.add]


class WorkerInput(TypedDict):
    """Private payload each worker receives through a Send."""

    task: str
    subtask: Subtask
    feedback: str | None
    round: int
