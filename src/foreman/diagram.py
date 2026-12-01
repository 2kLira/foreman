"""The pipeline as a figure, drawn in the shared style instead of Mermaid.

Square boxes, orthogonal connectors, one weight of line. Control flow that
returns (revise, replan) runs above the spine; inputs and the human run
below it. Nothing is accented, because nothing here is a failure or a result.
"""

from __future__ import annotations

from .style import Theme, open_svg, text

BOX_H = 40
SPINE = 112


def render(t: Theme) -> str:
    W, H = 640, 300
    out = open_svg(W, H, t)
    out.append(
        f'<defs><marker id="arrow-{t.name}" viewBox="0 0 8 8" refX="8" refY="4" markerWidth="7" markerHeight="7" '
        f'orient="auto-start-reverse"><path d="M0,0 L8,4 L0,8 z" fill="{t.ink}"/></marker></defs>'
    )
    arrow = f'marker-end="url(#arrow-{t.name})"'

    def box(x: float, y: float, w: float, label: str, dashed: bool = False, sub: str = "") -> None:
        dash = ' stroke-dasharray="4 3"' if dashed else ""
        out.append(f'<rect x="{x}" y="{y}" width="{w}" height="{BOX_H}" fill="{t.paper}" stroke="{t.ink}"{dash}/>')
        out.append(text(x + w / 2, y + 25 - (6 if sub else 0), label, t, size=14, anchor="middle"))
        if sub:
            out.append(text(x + w / 2, y + 32, sub, t, size=11, color=t.ink2, anchor="middle", caps=True))

    def path(d: str, label: str = "", lx: float = 0, ly: float = 0, anchor: str = "start") -> None:
        out.append(f'<path d="{d}" fill="none" stroke="{t.ink}" stroke-width="1" {arrow}/>')
        if label:
            out.append(text(lx, ly, label, t, size=11, color=t.ink2, caps=True, anchor=anchor))

    # spine
    planner, workers, judge, synth = (28, 100), (168, 124), (332, 108), (512, 100)
    box(planner[0], SPINE, planner[1], "Planner")
    box(workers[0], SPINE, workers[1], "Workers", sub="parallel")
    box(judge[0], SPINE, judge[1], "Judge", sub="4 layers")
    box(synth[0], SPINE, synth[1], "Synthesizer")
    mid = SPINE + BOX_H / 2
    path(f"M{planner[0] + planner[1]},{mid} H{workers[0] - 2}")
    path(f"M{workers[0] + workers[1]},{mid} H{judge[0] - 2}")
    path(f"M{judge[0] + judge[1]},{mid} H{synth[0] - 2}", "accept", judge[0] + judge[1] + 8, mid - 8)

    # returns, above the spine
    jx = judge[0] + judge[1] / 2
    path(
        f"M{jx - 16},{SPINE} V{SPINE - 30} H{workers[0] + workers[1] / 2} V{SPINE - 2}",
        "revise, rejected only",
        workers[0] + workers[1] / 2 + 8,
        SPINE - 36,
    )
    path(
        f"M{jx + 16},{SPINE} V{SPINE - 66} H{planner[0] + planner[1] / 2} V{SPINE - 2}",
        "replan, plan has a gap",
        planner[0] + planner[1] / 2 + 8,
        SPINE - 72,
    )

    # inputs and the human, below the spine
    low = SPINE + BOX_H + 72
    corpus = (workers[0], 96)
    box(corpus[0], low, corpus[1], "Corpus")
    cx = corpus[0] + 40
    path(f"M{cx},{low} V{SPINE + BOX_H + 2}", "retrieve", cx - 8, low - 30, anchor="end")
    human = (judge[0] - 4, 116)
    box(human[0], low, human[1], "Human review", dashed=True)
    path(f"M{jx},{SPINE + BOX_H} V{low - 2}", "escalate", jx + 8, low - 30)
    rx = workers[0] + workers[1] - 20
    path(f"M{human[0]},{low + BOX_H / 2} H{rx} V{SPINE + BOX_H + 2}", "retry", rx + 8, low + BOX_H / 2 - 8)
    sx = synth[0] + synth[1] / 2
    path(
        f"M{human[0] + human[1]},{low + BOX_H / 2} H{sx} V{SPINE + BOX_H + 2}",
        "partial",
        human[0] + human[1] + 8,
        low + BOX_H / 2 - 8,
    )
    out.append(
        text(28, H - 16, "retries on timeouts and rate limits happen inside each worker", t, size=12, color=t.ink2)
    )
    out.append("</svg>")
    return "\n".join(out)
