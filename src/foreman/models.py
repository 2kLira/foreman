"""Typed contracts that every node speaks.

All LLM calls return one of these Pydantic models, which means a malformed
response fails loudly at the boundary instead of leaking half-parsed text into
the graph state.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class Subtask(BaseModel):
    """One unit of work the planner hands to a worker."""

    id: str = Field(description="Stable short id, e.g. 's1'.")
    title: str
    instructions: str


class Plan(BaseModel):
    subtasks: list[Subtask]
    rationale: str = ""


class Citation(BaseModel):
    """A claim's anchor: a document id and a verbatim quote from it."""

    source: str
    quote: str


class WorkerOutput(BaseModel):
    """What a worker produces for a single subtask."""

    summary: str
    key_points: list[str] = Field(default_factory=list)
    sources: list[str] = Field(default_factory=list)
    citations: list[Citation] = Field(default_factory=list)
    confidence: float = Field(ge=0.0, le=1.0)


class WorkerResult(BaseModel):
    """Worker output plus execution metadata (attempts, failure reason)."""

    subtask_id: str
    status: Literal["ok", "failed"]
    output: WorkerOutput | None = None
    attempts: int = 1
    error: str | None = None
    round: int = 1


class Review(BaseModel):
    """The judge's opinion of one worker result."""

    subtask_id: str
    passed: bool
    score: float = Field(ge=0.0, le=1.0)
    feedback: str = ""
    rule_violations: list[str] = Field(default_factory=list)


class LLMReview(BaseModel):
    """Shape the judge LLM must return for a single result."""

    score: float = Field(ge=0.0, le=1.0)
    feedback: str


class Coverage(BaseModel):
    """Shape the judge LLM must return when checking the plan as a whole."""

    missing_aspects: list[str] = Field(default_factory=list)


Verdict = Literal["accept", "revise", "replan", "escalate", "give_up"]


class HumanDecision(BaseModel):
    """What a reviewer answers when the pipeline escalates instead of giving up."""

    action: Literal["retry", "accept_partial"]
    note: str = ""
