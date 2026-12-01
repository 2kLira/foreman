"""Fault injection benchmark.

Runs the pipeline thousands of times against `RandomFaultLLM`, where every
worker call independently fails with probability p (timeouts 40%, sloppy
answers 20%, off topic answers 20%, fabricated citations 20%). Each run ends in exactly one outcome:

    correct     verdict accept and no bad answer reached the final output
    partial     the pipeline gave up and said what was missing
    wrong       a bad answer reached the final output (silent failure)

Five configurations add one mechanism at a time.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .corpus import Corpus
from .graph import PipelineConfig, run
from .providers.scripted import RandomFaultLLM, is_bad
from .scenarios import PLAN, TASK
from .state import PipelineState

_C = Corpus.bundled()
CONFIGS: dict[str, PipelineConfig] = {
    "naive": PipelineConfig(worker_max_attempts=1, max_rounds=1, judge_enabled=False, corpus=_C, backoff_base=0),
    "retry only": PipelineConfig(max_rounds=1, judge_enabled=False, corpus=_C, backoff_base=0),
    "judge loop": PipelineConfig(audit_margin=0, grounding=False, corpus=_C, backoff_base=0),
    "+ audit": PipelineConfig(grounding=False, corpus=_C, backoff_base=0),
    "+ audit + grounding (default)": PipelineConfig(corpus=_C, backoff_base=0),
}
FAULT_RATES = [0.0, 0.1, 0.2, 0.3, 0.4, 0.5]

SURFACE = "#ffffff"

# validated categorical slots 1-4 (see docs/benchmark.md); markers are the secondary encoding
COLORS = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac"]
MARKERS = ["circle", "square", "diamond", "triangle", "ring"]


@dataclass
class Cell:
    correct: float
    partial: float
    wrong: float
    calls: float


def outcome(state: PipelineState) -> str:
    shipped = [
        state["results"][sid]
        for sid, rev in state["reviews"].items()
        if rev.passed and state["results"][sid].status == "ok"
    ]
    if any(is_bad(r.output) for r in shipped):
        return "wrong"
    return "correct" if state["verdict"] == "accept" else "partial"


def measure(cfg: PipelineConfig, p: float, runs: int) -> Cell:
    counts = {"correct": 0, "partial": 0, "wrong": 0}
    calls = 0
    for seed in range(runs):
        llm = RandomFaultLLM(PLAN, p=p, seed=seed)
        counts[outcome(run(TASK, llm, cfg))] += 1
        calls += llm.meter.total().calls
    return Cell(counts["correct"] / runs, counts["partial"] / runs, counts["wrong"] / runs, calls / runs)


def benchmark(runs: int = 200, progress: Callable[[str, float], None] | None = None) -> dict[str, dict[float, Cell]]:
    out: dict[str, dict[float, Cell]] = {}
    for name, cfg in CONFIGS.items():
        out[name] = {}
        for p in FAULT_RATES:
            out[name][p] = measure(cfg, p, runs)
            if progress:
                progress(name, p)
    return out


# Charts: hand written SVG so there is no plotting dependency


def _marker(kind: str, x: float, y: float, color: str, tip: str) -> str:
    ring = 'stroke="#ffffff" stroke-width="2"'
    t = f"<title>{tip}</title>"
    if kind == "circle":
        return f'<circle cx="{x:.1f}" cy="{y:.1f}" r="4.5" fill="{color}" {ring}>{t}</circle>'
    if kind == "square":
        return f'<rect x="{x - 4.5:.1f}" y="{y - 4.5:.1f}" width="9" height="9" rx="1" fill="{color}" {ring}>{t}</rect>'
    if kind == "ring":
        return (
            f'<circle cx="{x:.1f}" cy="{y:.1f}" r="4" fill="{SURFACE}" stroke="{color}" stroke-width="2.5">{t}</circle>'
        )
    if kind == "diamond":
        pts = f"{x:.1f},{y - 6:.1f} {x + 6:.1f},{y:.1f} {x:.1f},{y + 6:.1f} {x - 6:.1f},{y:.1f}"
        return f'<polygon points="{pts}" fill="{color}" {ring}>{t}</polygon>'
    pts = f"{x:.1f},{y - 6:.1f} {x + 5.5:.1f},{y + 4.5:.1f} {x - 5.5:.1f},{y + 4.5:.1f}"
    return f'<polygon points="{pts}" fill="{color}" {ring}>{t}</polygon>'


def line_chart(data: dict[str, dict[float, Cell]], metric: str, title: str, subtitle: str) -> str:
    W, H = 760, 400
    L, R, T, B = 56, 220, 84, 48
    pw, ph = W - L - R, H - T - B
    font = 'font-family="ui-sans-serif, -apple-system, Segoe UI, Helvetica, Arial, sans-serif"'

    def X(p: float) -> float:
        return L + pw * p / FAULT_RATES[-1]

    def Y(v: float) -> float:
        return T + ph * (1 - v)

    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" width="{W}" height="{H}" {font}>',
        f'<rect width="{W}" height="{H}" fill="#ffffff"/>',
        f'<text x="{L}" y="30" font-size="16" font-weight="600" fill="#1a1a1a">{title}</text>',
        f'<text x="{L}" y="50" font-size="12" fill="#6b6b6b">{subtitle}</text>',
    ]
    for v in (0, 0.25, 0.5, 0.75, 1.0):
        parts.append(f'<line x1="{L}" x2="{L + pw}" y1="{Y(v):.1f}" y2="{Y(v):.1f}" stroke="#ececec"/>')
        parts.append(
            f'<text x="{L - 8}" y="{Y(v) + 4:.1f}" font-size="11" fill="#6b6b6b" text-anchor="end">{v:.0%}</text>'
        )
    for p in FAULT_RATES:
        parts.append(
            f'<text x="{X(p):.1f}" y="{T + ph + 18}" font-size="11" fill="#6b6b6b" text-anchor="middle">{p:.0%}</text>'
        )
    parts.append(
        f'<text x="{L + pw / 2}" y="{H - 8}" font-size="11" fill="#6b6b6b" text-anchor="middle">'
        "probability that any single worker call misbehaves</text>"
    )

    names = list(data)
    same = [
        (a, b)
        for i, a in enumerate(names)
        for b in names[i + 1 :]
        if all(abs(getattr(data[a][p], metric) - getattr(data[b][p], metric)) < 1e-9 for p in FAULT_RATES)
    ]
    if same:
        note = "; ".join(f"'{a}' and '{b}' coincide exactly" for a, b in same)
        parts.append(f'<text x="{L}" y="66" font-size="12" fill="#6b6b6b">{note}</text>')
    label_y: list[float] = []
    ends = []
    for i, (name, row) in enumerate(data.items()):
        c, mk = COLORS[i], MARKERS[i]
        pts = [(X(p), Y(getattr(row[p], metric))) for p in FAULT_RATES]
        d = " ".join(f"{'M' if j == 0 else 'L'}{x:.1f},{y:.1f}" for j, (x, y) in enumerate(pts))
        parts.append(f'<path d="{d}" fill="none" stroke="{c}" stroke-width="2" stroke-linejoin="round"/>')
        for p, (x, y) in zip(FAULT_RATES, pts, strict=True):
            parts.append(_marker(mk, x, y, c, f"{name}: {getattr(row[p], metric):.1%} at p={p:.0%}"))
        ends.append((pts[-1][1], name, c, mk, getattr(row[FAULT_RATES[-1]], metric)))

    # direct labels at the line ends, nudged apart so they never collide
    for y, name, c, mk, v in sorted(ends):
        ly = max(y, label_y[-1] + 16) if label_y else y
        label_y.append(ly)
        parts.append(_marker(mk, L + pw + 26, ly, c, name))
        parts.append(
            f'<text x="{L + pw + 38}" y="{ly + 4:.1f}" font-size="11.5" fill="#1a1a1a">{name} '
            f'<tspan fill="#6b6b6b">{v:.0%}</tspan></text>'
        )
    parts.append("</svg>")
    return "\n".join(parts)


def report(data: dict[str, dict[float, Cell]], runs: int) -> str:
    names = list(data)
    head = "| configuration | " + " | ".join(f"p={p:.0%}" for p in FAULT_RATES) + " |"
    sep = "|---|" + "---|" * len(FAULT_RATES)

    def table(metric: str, fmt: str) -> str:
        rows = [head, sep]
        for n in names:
            rows.append(f"| {n} | " + " | ".join(format(getattr(data[n][p], metric), fmt) for p in FAULT_RATES) + " |")
        return "\n".join(rows)

    total = runs * len(FAULT_RATES) * len(names)
    return f"""# Benchmark: what each mechanism buys

Generated by `foreman bench --runs {runs} --out docs/benchmark.md` ({total:,} pipeline runs, a couple of minutes
on a laptop). Every worker call independently misbehaves with probability p. Of those failures, 40% are
timeouts, 20% are sloppy answers that break the rules, 20% are confident answers to the wrong question, and
20% are good looking answers backed by a fabricated quote from a real document. Runs are seeded, so the
numbers are reproducible. Workers research against the bundled corpus in every configuration.

Each run ends in exactly one of three outcomes. **Correct**: every subtask accepted and no bad answer in the
output. **Partial**: the pipeline gave up and said which parts are missing. **Wrong**: a bad answer made it into
the final output without anyone noticing, which is the outcome that actually hurts in production.

| configuration | worker attempts | judge | rounds |
|---|---|---|---|
| naive | 1 | off | 1 |
| retry only | 3 | off | 1 |
| judge loop | 3 | rules + reviewer | 3 |
| + audit | 3 | rules + reviewer + audit for narrow passes | 3 |
| + audit + grounding (default) | 3 | rules + citation check + reviewer + audit | 3 |

![correct rate](img/bench-correct.svg)

![wrong rate](img/bench-wrong.svg)

## Correct and complete

{table("correct", ".0%")}

## Silently wrong

{table("wrong", ".0%")}

## Honest partial answers

{table("partial", ".0%")}

## Mean model calls per run (cost proxy)

{table("calls", ".1f")}

## Reading it

Retries fix timeouts and nothing else; without a judge every bad answer that arrives ships. The judge loop
turns most sloppy and off topic answers into either a repaired answer or an honest gap. The audit removes
the narrow passes where an off topic answer shares a keyword with the subtask title.

The big step is grounding. Fabricated citations sail through every reviewer layer, because the prose is
on topic and confident, and they are the largest remaining source of silent failures in the plain and audited
loops. Checking each quote against the cited document is free, deterministic and catches every one of them;
the rejected worker is sent back with the exact quote that did not check out, and the repaired answer usually
passes in the next round. That is why the default configuration is both the safest and the most often
correct, for about one extra call per run at a 30% fault rate.

These numbers hold for the failure families the benchmark injects. [docs/calibration.md](calibration.md)
measures the same judge against answers written by hand, including kinds no offline check can catch, and is
the honest counterweight to this page.

Colors are the validated categorical slots 1 to 5 with a distinct marker per series, and every line is
labeled directly, so the charts do not rely on color alone. The tables above carry the same numbers.
"""


def main(runs: int = 200, out: str | None = None) -> None:
    from rich.console import Console
    from rich.table import Table

    console = Console()
    with console.status("running benchmark") as status:
        data = benchmark(runs, progress=lambda n, p: status.update(f"{n}  p={p:.0%}"))
    for metric, title in (
        ("correct", "correct and complete"),
        ("wrong", "silently wrong"),
        ("calls", "mean calls"),
    ):
        t = Table(title=title)
        t.add_column("configuration")
        for p in FAULT_RATES:
            t.add_column(f"p={p:.0%}", justify="right")
        for n, row in data.items():
            fmt = ".1f" if metric == "calls" else ".0%"
            t.add_row(n, *(format(getattr(row[p], metric), fmt) for p in FAULT_RATES))
        console.print(t)
    if out:
        md = Path(out)
        img = md.parent / "img"
        img.mkdir(parents=True, exist_ok=True)
        (img / "bench-correct.svg").write_text(
            line_chart(
                data,
                "correct",
                "Correct and complete answers",
                f"share of {runs} seeded runs per point, higher is better",
            )
        )
        (img / "bench-wrong.svg").write_text(
            line_chart(
                data,
                "wrong",
                "Silently wrong answers",
                f"bad content reached the final output, share of {runs} runs, lower is better",
            )
        )
        md.write_text(report(data, runs))
        console.print(f"wrote {md} and {img}/bench-*.svg")
