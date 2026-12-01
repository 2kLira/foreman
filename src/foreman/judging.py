"""The judge's decision for one answer, as a pure function of its inputs.

Shared by the graph and by `foreman calibrate`, so the thing being calibrated
is exactly the thing that runs in production.

Layers, cheapest first; the first one that fails decides:

    rules       deterministic shape checks, free
    grounding   every citation must exist in the corpus, verbatim, free
    llm         relevance and specificity score from the reviewer model
    audit       stricter second review, only for narrow passes
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from . import rules
from .corpus import check_grounding
from .llm import LLM
from .models import LLMReview, Review, Subtask, WorkerOutput

if TYPE_CHECKING:
    from .graph import PipelineConfig


def judge_output(
    llm: LLM, cfg: PipelineConfig, task: str, subtask: Subtask, output: WorkerOutput
) -> tuple[Review, str]:
    """Return the review and the name of the layer that decided it."""
    if violations := rules.check(output, cfg.rule_config):
        return (
            Review(
                subtask_id=subtask.id,
                passed=False,
                score=0.0,
                rule_violations=violations,
                feedback="Fix before resubmitting: " + "; ".join(violations) + ".",
            ),
            "rules",
        )
    if cfg.corpus is not None and cfg.grounding and (bad := check_grounding(output, cfg.corpus)):
        return (
            Review(
                subtask_id=subtask.id,
                passed=False,
                score=0.0,
                rule_violations=bad,
                feedback="Citations do not check out: " + "; ".join(bad) + ". Quote the sources verbatim.",
            ),
            "grounding",
        )
    lr: LLMReview = llm.review(task, subtask, output)
    layer = "llm"
    if cfg.pass_score <= lr.score < cfg.pass_score + cfg.audit_margin:
        # a narrow pass is where a lenient reviewer is most often wrong: ask a stricter one
        audit = llm.audit(task, subtask, output)
        layer = "audit"
        if audit.score < lr.score:
            lr = audit
    passed = lr.score >= cfg.pass_score
    return Review(subtask_id=subtask.id, passed=passed, score=lr.score, feedback=lr.feedback), layer
