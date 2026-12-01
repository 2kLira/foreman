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

from .corpus import Corpus, check_grounding
from .graph import PipelineConfig
from .judging import judge_output
from .llm import LLM
from .models import Subtask, WorkerOutput
from .rules import check
from .scenarios import PLAN, TASK
from .style import Theme, caption, open_svg, picture, text, write_variants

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


def chart(rows_band: list[Row], rows_always: list[Row], current: float, t: Theme) -> str:
    """Two small multiples sharing an x axis: false accepts on top, false rejects below.
    Step lines, because the data is sampled at discrete thresholds."""
    W, L, R = 640, 52, 160
    PH, GAP, TOP = 150, 72, 40
    H = TOP + 2 * PH + GAP + 56
    pw = W - L - R
    lo, hi = THRESHOLDS[0], THRESHOLDS[-1]

    def X(v: float) -> float:
        return L + pw * (v - lo) / (hi - lo)

    out = open_svg(W, H, t)
    panels = [("false accepts", "false_accept", TOP), ("false rejects", "false_reject", TOP + PH + GAP)]
    for title, attr, top in panels:

        def Y(v: float, top: float = top) -> float:
            return top + PH * (1 - v)

        out.append(text(L, top - 12, title, t, size=12, color=t.ink2, caps=True))
        for v in (0.5, 1.0):
            out.append(
                f'<line x1="{L}" x2="{L + pw}" y1="{Y(v):.1f}" y2="{Y(v):.1f}" stroke="{t.rule}" stroke-width="0.75"/>'
            )
        for v in (0, 0.5, 1.0):
            out.append(text(L - 10, Y(v) + 5, f"{v:.0%}", t, size=14, color=t.ink2, anchor="end", num=True))
        out.append(f'<line x1="{L}" x2="{L + pw}" y1="{Y(0):.1f}" y2="{Y(0):.1f}" stroke="{t.ink}"/>')
        labels: list[tuple[float, str, str]] = []
        for name, rows, dash in (("always audit", rows_always, ""), ("band audit", rows_band, "5 3")):
            vals = [getattr(r, attr) for r in rows]
            d = f"M{X(rows[0].threshold):.1f},{Y(vals[0]):.1f}"
            for r, v in zip(rows[1:], vals[1:], strict=True):
                d += f" H{X(r.threshold):.1f} V{Y(v):.1f}"
            dash_attr = f' stroke-dasharray="{dash}"' if dash else ""
            out.append(
                f'<path d="{d}" fill="none" stroke="{t.ink}" stroke-width="1.75"{dash_attr}>'
                f"<title>{name}, {title}</title></path>"
            )
            labels.append((Y(vals[-1]), name, dash))
        last = -1e9
        for y, name, dash in sorted(labels):
            ly = max(y, last + 20)
            last = ly
            dash_attr = f' stroke-dasharray="{dash}"' if dash else ""
            out.append(
                f'<line x1="{L + pw + 10}" x2="{L + pw + 30}" y1="{ly:.1f}" y2="{ly:.1f}" stroke="{t.ink}" '
                f'stroke-width="1.75"{dash_attr}/>'
            )
            out.append(text(L + pw + 36, ly + 5, name, t, size=14, color=t.ink))
    # current threshold through both panels
    x = X(current)
    out.append(
        f'<line x1="{x:.1f}" x2="{x:.1f}" y1="{TOP - 4}" y2="{TOP + 2 * PH + GAP}" stroke="{t.accent}" stroke-width="1.5"/>'
    )
    out.append(text(x + 6, TOP + 2, f"current {current:.2f}", t, size=12, color=t.accent, caps=True))
    base = TOP + 2 * PH + GAP
    for v in THRESHOLDS[::2]:
        out.append(f'<line x1="{X(v):.1f}" x2="{X(v):.1f}" y1="{base}" y2="{base + 4}" stroke="{t.ink}"/>')
        out.append(text(X(v), base + 22, f"{v:.2f}", t, size=14, color=t.ink2, anchor="middle", num=True))
    out.append(text(L + pw, H - 8, "pass threshold", t, size=12, color=t.ink2, anchor="end", caps=True))
    out.append("</svg>")
    return "\n".join(out)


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
        write_variants(md.parent / "img", "calibration", lambda t: chart(rows, always, cfg.pass_score, t))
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

Generated by `foreman calibrate --out docs/calibration.md` with the {provider} reviewers. The labelled set
is [src/foreman/data/judge_eval.jsonl](../src/foreman/data/judge_eval.jsonl): {len(items)} answers to the demo
subtasks, {n_good} good and {len(items) - n_good} bad, written by hand rather than generated by the scripted
provider. Each bad answer belongs to one family of failure, so the results say not only how often the judge
is wrong but how.

{picture("img/calibration", "Judge error rates by pass threshold and audit policy")}
{caption(1, "Judge error rates on the labelled set by pass threshold. Solid audits every answer, dashed audits narrow passes only; red marks the default threshold.")}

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

The free layers are reliable. Rules and grounding caught {free_caught} of {len(free)} sloppy and
hallucinated answers, before any reviewer was asked. Their accuracy does not depend on how good the reviewer
is, which is why they run first.

The offline reviewers are keyword matchers, and hand written answers show what that costs. At the
default threshold they reject {band[at].false_reject:.0%} of good answers, the ones that answer the question
without repeating the subtask's words, and accept {band[at].false_accept:.0%} of bad ones. Lexical traps,
answers that parrot the title while talking about something else, score at least {trap_review:.2f} with the
first reviewer, so the band audit never fires for them. When the audit does run it scores them at most
{trap_audit:.2f}, which is why auditing every answer cuts false accepts to {always[at].false_accept:.0%} for one
extra call per answer. Nothing keyword based catches generic answers or answers that contradict their
own source.

What this means for the benchmark. Its 0% silent failure rate is real for the failure families it
injects, and this page is the evidence that it does not generalise to answers written by someone else. The
scripted reviewers exist to exercise the routing, not to be good judges. The harness is the part that
transfers: run `foreman calibrate --provider anthropic` with a key and the same tables describe the live
judge, which is how the threshold and the audit policy should be chosen.
"""
