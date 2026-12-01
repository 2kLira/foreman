"""Deterministic checks the judge runs before it spends a model call.

Cheap, explainable, unit testable. If a result fails here the judge rejects it
without asking the LLM, and the violation text becomes the worker's feedback.
"""

from __future__ import annotations

from dataclasses import dataclass

from .models import WorkerOutput

PLACEHOLDERS = ("todo", "lorem ipsum", "as an ai", "tbd", "[insert")


@dataclass(frozen=True)
class RuleConfig:
    min_summary_chars: int = 120
    min_key_points: int = 2
    min_sources: int = 1
    min_confidence: float = 0.6


def check(output: WorkerOutput, cfg: RuleConfig | None = None) -> list[str]:
    """Return a list of human readable violations. Empty list means pass."""
    cfg = cfg or RuleConfig()
    v: list[str] = []
    text = output.summary.strip()
    if len(text) < cfg.min_summary_chars:
        v.append(f"summary too short ({len(text)} chars, need {cfg.min_summary_chars})")
    if any(p in text.lower() for p in PLACEHOLDERS):
        v.append("summary contains placeholder text")
    if len(output.key_points) < cfg.min_key_points:
        v.append(f"needs at least {cfg.min_key_points} key points, got {len(output.key_points)}")
    if len(output.sources) < cfg.min_sources:
        v.append("no sources cited")
    if output.confidence < cfg.min_confidence:
        v.append(f"confidence {output.confidence:.2f} below {cfg.min_confidence}")
    return v
