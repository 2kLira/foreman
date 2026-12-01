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

import json
import re
from collections.abc import Callable
from dataclasses import asdict, dataclass
from html import escape
from pathlib import Path

from .corpus import Corpus
from .graph import PipelineConfig, run
from .providers.scripted import RandomFaultLLM, is_bad
from .scenarios import PLAN, TASK
from .state import PipelineState
from .style import Theme, caption, open_svg, picture, text, write_variants

_C = Corpus.bundled()
CONFIGS: dict[str, PipelineConfig] = {
    "naive": PipelineConfig(worker_max_attempts=1, max_rounds=1, judge_enabled=False, corpus=_C, backoff_base=0),
    "retry only": PipelineConfig(max_rounds=1, judge_enabled=False, corpus=_C, backoff_base=0),
    "judge loop": PipelineConfig(audit_margin=0, grounding=False, corpus=_C, backoff_base=0),
    "+ audit": PipelineConfig(grounding=False, corpus=_C, backoff_base=0),
    "+ audit + grounding (default)": PipelineConfig(corpus=_C, backoff_base=0),
}
FAULT_RATES = [0.0, 0.1, 0.2, 0.3, 0.4, 0.5]

# Series styles: identity is carried by ink, weight and dash, then by a direct label; never by hue.
# Only the default configuration gets the accent, because it is the subject of the figure.
SERIES_STYLE: dict[str, tuple[str, float, str]] = {
    "naive": ("ink", 1.5, ""),
    "retry only": ("ink", 1.5, "6 3"),
    "judge loop": ("gray1", 1.5, ""),
    "+ audit": ("gray1", 1.5, "2 3"),
    "+ audit + grounding (default)": ("accent", 2.75, ""),
}
SHORT = {"+ audit + grounding (default)": "default"}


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


# Charts: hand written SVG in the shared style, no plotting dependency


def line_chart(data: dict[str, dict[float, Cell]], metric: str, y_title: str, t: Theme) -> str:
    W, H = 640, 400
    L, R, T, B = 52, 196, 40, 58
    pw, ph = W - L - R, H - T - B

    def X(p: float) -> float:
        return L + pw * p / FAULT_RATES[-1]

    def Y(v: float) -> float:
        return T + ph * (1 - v)

    out = open_svg(W, H, t)
    for v in (0.25, 0.5, 0.75, 1.0):
        out.append(
            f'<line x1="{L}" x2="{L + pw}" y1="{Y(v):.1f}" y2="{Y(v):.1f}" stroke="{t.rule}" stroke-width="0.75"/>'
        )
    for v in (0, 0.25, 0.5, 0.75, 1.0):
        out.append(text(L - 10, Y(v) + 5, f"{v:.0%}", t, size=14, color=t.ink2, anchor="end", num=True))
    out.append(f'<line x1="{L}" x2="{L + pw}" y1="{Y(0):.1f}" y2="{Y(0):.1f}" stroke="{t.ink}" stroke-width="1"/>')
    for p in FAULT_RATES:
        out.append(f'<line x1="{X(p):.1f}" x2="{X(p):.1f}" y1="{Y(0):.1f}" y2="{Y(0) + 4:.1f}" stroke="{t.ink}"/>')
        out.append(text(X(p), Y(0) + 22, f"{p:.0%}", t, size=14, color=t.ink2, anchor="middle", num=True))
    out.append(text(L + pw, H - 8, "fault rate per model call", t, size=12, color=t.ink2, anchor="end", caps=True))
    out.append(text(L, T - 22, y_title, t, size=12, color=t.ink2, caps=True))

    ends: list[tuple[float, str, str, float]] = []
    # draw the default last so it sits on top
    for name in sorted(data, key=lambda n: SERIES_STYLE[n][0] == "accent"):
        ink, width, dash = SERIES_STYLE[name]
        color = getattr(t, ink)
        row = data[name]
        pts = [(X(p), Y(getattr(row[p], metric))) for p in FAULT_RATES]
        d = " ".join(f"{'M' if k == 0 else 'L'}{x:.1f},{y:.1f}" for k, (x, y) in enumerate(pts))
        dash_attr = f' stroke-dasharray="{dash}"' if dash else ""
        out.append(
            f'<path d="{d}" fill="none" stroke="{color}" stroke-width="{width}" stroke-linejoin="miter"{dash_attr}>'
            f"<title>{escape(name)}</title></path>"
        )
        x_end, y_end = pts[-1]
        out.append(f'<rect x="{x_end - 3:.1f}" y="{y_end - 3:.1f}" width="6" height="6" fill="{color}"/>')
        ends.append((y_end, name, color, getattr(row[FAULT_RATES[-1]], metric)))

    last = -1e9
    for y, name, color, v in sorted(ends):
        ly = max(y, last + 20)
        last = ly
        lx = L + pw + 14
        if abs(ly - y) > 1:
            out.append(
                f'<path d="M{L + pw + 4},{y:.1f} L{lx - 3},{ly:.1f}" stroke="{t.gray2}" stroke-width="0.75" fill="none"/>'
            )
        weight = 500 if SERIES_STYLE[name][0] == "accent" else 400
        label = SHORT.get(name, name)
        out.append(text(lx, ly + 5, f"{label}  {v:.0%}", t, size=14, color=color, weight=weight, num=True))
    out.append("</svg>")
    return "\n".join(out)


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

Each run ends in exactly one of three outcomes. Correct: every subtask accepted and no bad answer in the
output. Partial: the pipeline gave up and said which parts are missing. Wrong: a bad answer made it into
the final output without anyone noticing, which is the outcome that actually hurts in production.

| configuration | worker attempts | judge | rounds |
|---|---|---|---|
| naive | 1 | off | 1 |
| retry only | 3 | off | 1 |
| judge loop | 3 | rules + reviewer | 3 |
| + audit | 3 | rules + reviewer + audit for narrow passes | 3 |
| + audit + grounding (default) | 3 | rules + citation check + reviewer + audit | 3 |

{picture("img/bench-wrong", "Silently wrong answers by fault rate and configuration")}
{caption(1, f"Silently wrong answers by fault rate. Each point is {runs} seeded runs; red is the default configuration.")}

{picture("img/bench-correct", "Correct and complete answers by fault rate and configuration")}
{caption(2, "Correct and complete answers by fault rate.")}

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

Series are told apart by weight, dash pattern and a direct label, never by hue; the only color marks the
default configuration. The tables above carry the same numbers. The raw results are in `benchmark.json`, and
`foreman bench --redraw --out docs/benchmark.md` redraws the figures without rerunning.
"""


def save(data: dict[str, dict[float, Cell]], path: Path) -> None:
    path.write_text(json.dumps({n: {str(p): asdict(c) for p, c in row.items()} for n, row in data.items()}, indent=1))


def load(path: Path) -> dict[str, dict[float, Cell]]:
    raw = json.loads(path.read_text())
    return {n: {float(p): Cell(**c) for p, c in row.items()} for n, row in raw.items()}


def write_figures(data: dict[str, dict[float, Cell]], img: Path) -> None:
    write_variants(img, "bench-wrong", lambda t: line_chart(data, "wrong", "silently wrong, lower is better", t))
    write_variants(img, "bench-correct", lambda t: line_chart(data, "correct", "correct and complete", t))


def main(runs: int = 200, out: str | None = None, redraw: bool = False) -> None:
    """Run the benchmark (or with `redraw`, reuse the saved results) and write report and figures."""
    from rich.console import Console
    from rich.table import Table

    console = Console()
    md = Path(out) if out else None
    cache = md.with_suffix(".json") if md else None
    if redraw and cache and cache.exists():
        data = load(cache)
        runs = int(re.search(r"--runs (\d+)", md.read_text()).group(1)) if md and md.exists() else runs  # type: ignore[union-attr]
    else:
        with console.status("running benchmark") as status:
            data = benchmark(runs, progress=lambda n, p: status.update(f"{n}  p={p:.0%}"))
    for metric, title in (
        ("correct", "correct and complete"),
        ("wrong", "silently wrong"),
        ("calls", "mean calls"),
    ):
        tb = Table(title=title)
        tb.add_column("configuration")
        for p in FAULT_RATES:
            tb.add_column(f"p={p:.0%}", justify="right")
        for n, row in data.items():
            fmt = ".1f" if metric == "calls" else ".0%"
            tb.add_row(n, *(format(getattr(row[p], metric), fmt) for p in FAULT_RATES))
        console.print(tb)
    if md and cache:
        save(data, cache)
        write_figures(data, md.parent / "img")
        md.write_text(report(data, runs))
        console.print(f"wrote {md}, {cache} and figures")
