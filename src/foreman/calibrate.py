"""Judge calibration against labelled answers.

    foreman calibrate                         offline reviewers
    foreman calibrate --provider anthropic    the live judge (costs a few cents)

A judge is a classifier, so treat it like one: run it over answers whose
correct verdict is known, look at false accepts and false rejects at each
threshold, and see which kinds of bad answer each layer catches. The dataset
(`data/judge_eval.jsonl`) has good answers and six kinds of bad ones,
including two that no offline check can catch: answers that are on topic but
say nothing, and answers that misquote a real source's numbers.
"""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .bench import _marker
from .corpus import Corpus, check_grounding
from .graph import PipelineConfig
from .judging import judge_output
from .llm import LLM
from .models import Subtask, WorkerOutput
from .rules import check
from .scenarios import PLAN, TASK

DATA = Path(__file__).parent / "data" / "judge_eval.jsonl"
THRESHOLDS = [round(0.4 + 0.05 * i, 2) for i in range(12)]  # 0.40 .. 0.95


@dataclass
class Item:
    id: str
    kind: str
    good: bool
    subtask: Subtask
    output: WorkerOutput
    note: str


@dataclass
class Scored:
    item: Item
    hard_fail: str | None  # "rules" / "grounding" when a free check already rejects it
    review: float
    audit: float

    def accepted(self, threshold: float, margin: float) -> bool:
        """Same decision as judging.judge_output, replayed at any threshold."""
        if self.hard_fail:
            return False
        if self.review < threshold:
            return False
        return self.review >= threshold + margin or self.audit >= threshold


def load(path: Path = DATA) -> list[Item]:
    items = []
    for line in path.read_text().splitlines():
        d: dict[str, Any] = json.loads(line)
        items.append(
            Item(
                d["id"],
                d["kind"],
                d["label"] == "accept",
                Subtask(**d["subtask"]),
                WorkerOutput(**d["output"]),
                d.get("note", ""),
            )
        )
    return items


def score(llm: LLM, cfg: PipelineConfig, items: list[Item]) -> list[Scored]:
    out = []
    for it in items:
        hard = None
        if check(it.output, cfg.rule_config):
            hard = "rules"
        elif cfg.corpus is not None and check_grounding(it.output, cfg.corpus):
            hard = "grounding"
        review = audit = 0.0
        if hard is None:
            # score with both reviewers so the decision can be replayed at every threshold
            review = llm.review(TASK, it.subtask, it.output).score
            audit = llm.audit(TASK, it.subtask, it.output).score
        out.append(Scored(it, hard, review, audit))
    return out


@dataclass
class Row:
    threshold: float
    false_accept: float  # share of bad answers accepted
    false_reject: float  # share of good answers rejected


def sweep(scored: list[Scored], margin: float) -> list[Row]:
    good = [s for s in scored if s.item.good]
    bad = [s for s in scored if not s.item.good]
    rows = []
    for t in THRESHOLDS:
        fa = sum(s.accepted(t, margin) for s in bad) / len(bad)
        fr = sum(not s.accepted(t, margin) for s in good) / len(good)
        rows.append(Row(t, fa, fr))
    return rows


def by_kind(llm: LLM, cfg: PipelineConfig, items: list[Item]) -> dict[str, Counter[str]]:
    """What the production judge does with each kind, and which layer decided."""
    out: dict[str, Counter[str]] = defaultdict(Counter)
    for it in items:
        review, layer = judge_output(llm, cfg, TASK, it.subtask, it.output)
        out[it.kind]["accepted" if review.passed else f"rejected by {layer}"] += 1
    return out


def chart(rows_band: list[Row], rows_always: list[Row], current: float) -> str:
    W, H, L, R, T, B = 760, 380, 56, 230, 74, 48
    pw, ph = W - L - R, H - T - B
    lo, hi = THRESHOLDS[0], THRESHOLDS[-1]

    def X(t: float) -> float:
        return L + pw * (t - lo) / (hi - lo)

    def Y(v: float) -> float:
        return T + ph * (1 - v)

    font = 'font-family="ui-sans-serif, -apple-system, Segoe UI, Helvetica, Arial, sans-serif"'
    p = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" width="{W}" height="{H}" {font}>',
        f'<rect width="{W}" height="{H}" fill="#ffffff"/>',
        f'<text x="{L}" y="30" font-size="16" font-weight="600" fill="#1a1a1a">Judge calibration</text>',
        f'<text x="{L}" y="50" font-size="12" fill="#6b6b6b">error rates on the labelled set by pass threshold, '
        "lower is better</text>",
    ]
    for v in (0, 0.25, 0.5, 0.75, 1.0):
        p.append(f'<line x1="{L}" x2="{L + pw}" y1="{Y(v):.1f}" y2="{Y(v):.1f}" stroke="#ececec"/>')
        p.append(f'<text x="{L - 8}" y="{Y(v) + 4:.1f}" font-size="11" fill="#6b6b6b" text-anchor="end">{v:.0%}</text>')
    for t in THRESHOLDS[::2]:
        p.append(
            f'<text x="{X(t):.1f}" y="{T + ph + 18}" font-size="11" fill="#6b6b6b" text-anchor="middle">{t:.2f}</text>'
        )
    p.append(
        f'<text x="{L + pw / 2}" y="{H - 8}" font-size="11" fill="#6b6b6b" text-anchor="middle">pass threshold</text>'
    )
    p.append(
        f'<line x1="{X(current):.1f}" x2="{X(current):.1f}" y1="{T - 6}" y2="{T + ph}" stroke="#1a1a1a" '
        'stroke-dasharray="3 3"/>'
    )
    p.append(f'<text x="{X(current) + 4:.1f}" y="{T - 8}" font-size="11" fill="#1a1a1a">current {current}</text>')
    series = [
        ("false accepts, band audit", rows_band, "false_accept", "#257de0", "circle"),
        ("false accepts, always audit", rows_always, "false_accept", "#f47230", "square"),
        ("false rejects, band audit", rows_band, "false_reject", "#00b894", "diamond"),
        ("false rejects, always audit", rows_always, "false_reject", "#f2a600", "triangle"),
    ]
    ends = []
    for name, rows, attr, color, mk in series:
        pts = [(X(r.threshold), Y(getattr(r, attr))) for r in rows]
        d = " ".join(f"{'M' if i == 0 else 'L'}{x:.1f},{y:.1f}" for i, (x, y) in enumerate(pts))
        p.append(f'<path d="{d}" fill="none" stroke="{color}" stroke-width="2"/>')
        for r, (x, y) in zip(rows, pts, strict=True):
            p.append(_marker(mk, x, y, color, f"{name}: {getattr(r, attr):.0%} at {r.threshold}"))
        ends.append((pts[-1][1], name, color, mk))
    last = -1e9
    for y, name, color, mk in sorted(ends):
        y = max(y, last + 16)
        last = y
        p.append(_marker(mk, L + pw + 26, y, color, name))
        p.append(f'<text x="{L + pw + 38}" y="{y + 4:.1f}" font-size="11.5" fill="#1a1a1a">{name}</text>')
    p.append("</svg>")
    return "\n".join(p)


def run(provider: str = "scripted", out: str | None = None) -> None:
    from rich.console import Console
    from rich.table import Table

    from .providers.scripted import ScriptedLLM

    console = Console()
    llm: LLM
    if provider == "anthropic":
        from .providers.anthropic import AnthropicLLM

        llm = AnthropicLLM()
    else:
        llm = ScriptedLLM(PLAN)
    cfg = PipelineConfig(corpus=Corpus.bundled())
    items = load()
    scored = score(llm, cfg, items)
    rows = sweep(scored, cfg.audit_margin)
    plain = sweep(scored, 0.0)
    always = sweep(scored, 1.0)  # audit every answer that reaches the reviewer
    kinds = by_kind(llm, cfg, items)

    t = Table(title=f"what the judge does with each kind of answer ({provider})")
    for c in ("kind", "n", "should be", "outcome"):
        t.add_column(c)
    for kind, outcomes in kinds.items():
        n = sum(outcomes.values())
        good = next(i.good for i in items if i.kind == kind)
        t.add_row(kind, str(n), "accepted" if good else "rejected", ", ".join(f"{v} {k}" for k, v in outcomes.items()))
    console.print(t)
    s = Table(title="error rates by threshold")
    for c in ("threshold", "FA no audit", "FA band audit", "FA always audit", "FR band audit", "FR always audit"):
        s.add_column(c, justify="right")
    for q, r, a in zip(plain, rows, always, strict=True):
        s.add_row(
            f"{r.threshold:.2f}",
            f"{q.false_accept:.0%}",
            f"{r.false_accept:.0%}",
            f"{a.false_accept:.0%}",
            f"{r.false_reject:.0%}",
            f"{a.false_reject:.0%}",
        )
    console.print(s)
    console.print(f"usage: {llm.meter.total().calls} calls, ${llm.meter.cost():.4f}")

    if out:
        md = Path(out)
        (md.parent / "img").mkdir(parents=True, exist_ok=True)
        (md.parent / "img" / "calibration.svg").write_text(chart(rows, always, cfg.pass_score))
        md.write_text(report(provider, items, scored, kinds, plain, rows, always, cfg))
        console.print(f"wrote {md}")


def report(
    provider: str,
    items: list[Item],
    scored: list[Scored],
    kinds: dict[str, Counter[str]],
    plain: list[Row],
    band: list[Row],
    always: list[Row],
    cfg: PipelineConfig,
) -> str:
    kind_rows = "\n".join(
        f"| {k} | {sum(v.values())} | {'accept' if next(i.good for i in items if i.kind == k) else 'reject'} | "
        + ", ".join(f"{n} {o}" for o, n in v.items())
        + " |"
        for k, v in kinds.items()
    )
    sweep_rows = "\n".join(
        f"| {b.threshold:.2f} | {p.false_accept:.0%} | {b.false_accept:.0%} | {a.false_accept:.0%} | "
        f"{b.false_reject:.0%} | {a.false_reject:.0%} |"
        for p, b, a in zip(plain, band, always, strict=True)
    )
    n_good = sum(i.good for i in items)
    at = next(i for i, r in enumerate(band) if r.threshold == cfg.pass_score)
    free = [s for s in scored if s.item.kind in ("sloppy", "hallucinated")]
    free_caught = sum(s.hard_fail is not None for s in free)
    traps = [s for s in scored if s.item.kind == "lexical_trap"]
    trap_review = min(s.review for s in traps)
    trap_audit = max(s.audit for s in traps)
    return f"""# Judge calibration

Generated by `foreman calibrate --out docs/calibration.md` with the **{provider}** reviewers. The labelled set
is [src/foreman/data/judge_eval.jsonl](../src/foreman/data/judge_eval.jsonl): {len(items)} answers to the demo
subtasks, {n_good} good and {len(items) - n_good} bad, written by hand rather than generated by the scripted
provider. Each bad answer belongs to one family of failure, so the results say not only how often the judge
is wrong but how.

![calibration](img/calibration.svg)

## What the production judge does with each kind (threshold {cfg.pass_score}, audit margin {cfg.audit_margin})

| kind | n | should | outcome |
|---|---|---|---|
{kind_rows}

## Error rates by threshold and audit policy

FA is the share of bad answers accepted, FR the share of good answers rejected. "Band" is the default policy
(audit only narrow passes), "always" audits every answer that reaches the reviewer.

| threshold | FA no audit | FA band | FA always | FR band | FR always |
|---|---|---|---|---|---|
{sweep_rows}

## Reading it

**The free layers are reliable.** Rules and grounding caught {free_caught} of {len(free)} sloppy and
hallucinated answers, before any reviewer was asked. Their accuracy does not depend on how good the reviewer
is, which is why they run first.

**The offline reviewers are keyword matchers, and hand written answers show what that costs.** At the
default threshold they reject {band[at].false_reject:.0%} of good answers, the ones that answer the question
without repeating the subtask's words, and accept {band[at].false_accept:.0%} of bad ones. Lexical traps,
answers that parrot the title while talking about something else, score at least {trap_review:.2f} with the
first reviewer, so the band audit never fires for them. When the audit does run it scores them at most
{trap_audit:.2f}, which is why auditing every answer cuts false accepts to {always[at].false_accept:.0%} for one
extra call per answer. Nothing keyword based catches **generic** answers or answers that **contradict their
own source**.

**What this means for the benchmark.** Its 0% silent failure rate is real for the failure families it
injects, and this page is the evidence that it does not generalise to answers written by someone else. The
scripted reviewers exist to exercise the routing, not to be good judges. The harness is the part that
transfers: run `foreman calibrate --provider anthropic` with a key and the same tables describe the live
judge, which is how the threshold and the audit policy should be chosen.
"""
