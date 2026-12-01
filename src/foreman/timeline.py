"""Render a run as an SVG timeline: one lane per subtask, real timings.

Bars are spans from the trace (model calls, backoff waits, reviews), so what
you see is what the graph actually did: parallel workers, retries, review
verdicts, crashes and human decisions. Drawn in the shared style: ink for
work that succeeded, hatching for work that failed, gray for coordination,
and the accent only for a crash.
"""

from __future__ import annotations

import re
from html import escape
from pathlib import Path

from .scenarios import SCENARIOS, play
from .state import Event
from .style import THEMES, Theme, hatch_def, open_svg, text

W = 640
PAD = 28
LANE = 46  # label line 18, bar 12, gap 16
BAR = 12
CHAR = 7.9  # width of one 11 px uppercase character with tracking, for collision checks


def collect(name: str, latency_scale: float = 1.0) -> tuple[list[Event], dict[str, str]]:
    events: list[Event] = []
    played = play(SCENARIOS[name], events.append, latency_scale=latency_scale)
    seen, unique = set(), []
    for e in played.state["trace"][:1] + events:  # first event is the pipeline start
        key = (round(e.t, 6), e.node, e.kind, e.subtask)
        if key not in seen and "(restored from checkpoint)" not in e.detail:
            seen.add(key)
            unique.append(e)
    titles = {s.id: s.title for s in played.state["plan"]}
    return sorted(unique, key=lambda e: e.t), titles


def _legend(t: Theme, y: float) -> list[str]:
    out: list[str] = []
    x = float(PAD)

    def item(sample: str, label: str, width: float) -> None:
        nonlocal x
        out.append(sample)
        out.append(text(x + width + 6, y + 10, label, t, size=12, color=t.ink2, caps=True))
        x += width + 6 + 8.4 * len(label) + 16

    item(f'<rect x="{x}" y="{y + 1}" width="22" height="{BAR}" fill="{t.ink}"/>', "call", 22)
    item(
        f'<rect x="{x}" y="{y + 1}" width="22" height="{BAR}" fill="url(#hatch-{t.name})" stroke="{t.ink}"/>',
        "failed",
        22,
    )
    item(
        f'<line x1="{x}" x2="{x + 22}" y1="{y + 7}" y2="{y + 7}" stroke="{t.gray1}" stroke-dasharray="1 2"/>',
        "wait",
        22,
    )
    item(f'<rect x="{x}" y="{y + 1}" width="22" height="{BAR}" fill="{t.gray1}"/>', "coordinator", 22)
    item(f'<rect x="{x}" y="{y + 3}" width="8" height="8" fill="{t.ink}"/>', "accept", 8)
    item(
        f'<rect x="{x + 0.75}" y="{y + 3.75}" width="6.5" height="6.5" fill="none" stroke="{t.ink}" stroke-width="1.5"/>'
        f'<line x1="{x}" y1="{y + 11}" x2="{x + 8}" y2="{y + 3}" stroke="{t.ink}" stroke-width="1.5"/>',
        "reject",
        8,
    )
    return out


def render(events: list[Event], titles: dict[str, str], t: Theme) -> str:
    t0 = events[0].t
    t_end = max(e.t + e.dur for e in events)
    span = max(t_end - t0, 0.001)

    lanes = ["planner", *titles, "judge"]
    if any(e.node == "human" for e in events):
        lanes.append("human")
    lanes.append("synthesizer")
    top = 64
    H = top + LANE * len(lanes) + 44
    pw = W - 2 * PAD

    def X(at: float) -> float:
        return PAD + pw * (at - t0) / span

    def bar_y(lane: str) -> float:
        return top + LANE * lanes.index(lane) + 22

    out = open_svg(W, H, t)
    out.append(hatch_def(t, f"hatch-{t.name}"))
    out += _legend(t, 18)

    # time grid: 5 to 7 major ticks
    step = next(s for s in (0.25, 0.5, 1.0, 2.0, 5.0) if span / s <= 7)
    k = 0.0
    axis_y = top + LANE * len(lanes) + 2
    while k <= span + 1e-9:
        x = X(t0 + k)
        out.append(f'<line x1="{x:.1f}" x2="{x:.1f}" y1="{top}" y2="{axis_y}" stroke="{t.rule}" stroke-width="0.75"/>')
        out.append(f'<line x1="{x:.1f}" x2="{x:.1f}" y1="{axis_y}" y2="{axis_y + 4}" stroke="{t.ink}"/>')
        out.append(text(x, axis_y + 20, f"{k:g}s", t, size=13, color=t.ink2, anchor="middle", num=True))
        k += step
    out.append(f'<line x1="{PAD}" x2="{PAD + pw}" y1="{axis_y}" y2="{axis_y}" stroke="{t.ink}"/>')

    for lane in lanes:
        if lane in titles:
            out.append(text(PAD, bar_y(lane) - 7, lane, t, size=14, color=t.ink2, num=True))
            out.append(text(PAD + 26, bar_y(lane) - 7, titles[lane], t, size=14, color=t.ink))
        else:
            out.append(text(PAD, bar_y(lane) - 7, lane, t, size=14, color=t.ink2))

    def bar(lane: str, start: float, dur: float, kind: str, tip: str, label: str = "") -> None:
        x, y = X(start), bar_y(lane)
        w = max(pw * dur / span - 2, 2)  # a real 2 px gap between consecutive bars
        if kind == "call":
            fill, stroke = t.ink, ""
        elif kind == "failed":
            fill, stroke = f"url(#hatch-{t.name})", f' stroke="{t.ink}" stroke-width="1"'
        else:
            fill, stroke = t.gray1, ""
        out.append(
            f'<rect x="{x:.1f}" y="{y}" width="{w:.1f}" height="{BAR}" fill="{fill}"{stroke}>'
            f"<title>{escape(tip)}</title></rect>"
        )
        if label:
            need = CHAR * len(label)
            if w >= need + 12:
                out.append(text(x + 6, y + 10, label, t, size=11, color=t.paper, caps=True))
            elif x + w + 6 + need <= W - 4:
                out.append(text(x + w + 6, y + 10, label, t, size=11, color=t.ink2, caps=True))
            else:
                out.append(text(x - 6, y + 10, label, t, size=11, color=t.ink2, caps=True, anchor="end"))

    def wait(lane: str, start: float, dur: float, tip: str) -> None:
        y = bar_y(lane) + BAR / 2
        out.append(
            f'<line x1="{X(start):.1f}" x2="{X(start + dur):.1f}" y1="{y}" y2="{y}" stroke="{t.gray1}" '
            f'stroke-width="1" stroke-dasharray="1 2"><title>{escape(tip)}</title></line>'
        )

    def verdict_mark(lane: str, at: float, accept: bool, layer: str, tip: str, room: float) -> None:
        x, y = X(at), bar_y(lane) + 2
        if accept:
            out.append(
                f'<rect x="{x:.1f}" y="{y}" width="8" height="8" fill="{t.ink}"><title>{escape(tip)}</title></rect>'
            )
        else:
            out.append(
                f'<g><title>{escape(tip)}</title><rect x="{x + 0.75:.1f}" y="{y + 0.75}" width="6.5" height="6.5" '
                f'fill="{t.paper}" stroke="{t.ink}" stroke-width="1.5"/><line x1="{x:.1f}" y1="{y + 8}" '
                f'x2="{x + 8:.1f}" y2="{y}" stroke="{t.ink}" stroke-width="1.5"/></g>'
            )
        if layer and room > CHAR * len(layer) + 16:
            out.append(text(x + 13, y + 8, layer, t, size=11, color=t.ink2, caps=True))

    rules: dict[str, list[tuple[float, str, str]]] = {}

    def rule(lane: str, at: float, label: str, tip: str) -> None:
        rules.setdefault(lane, []).append((X(at), label, tip))

    def draw_rules() -> None:
        # labels go right of their rule, or left when the next rule is too close, or are dropped (tooltip stays)
        for lane, items in rules.items():
            y = bar_y(lane) - 2
            last_end = -1e9
            for k, (x, label, tip) in enumerate(items):
                out.append(
                    f'<line x1="{x:.1f}" x2="{x:.1f}" y1="{y}" y2="{y + 16}" stroke="{t.ink}" stroke-width="1.5">'
                    f"<title>{escape(tip)}</title></line>"
                )
                need = CHAR * len(label)
                nxt = items[k + 1][0] if k + 1 < len(items) else W - 4
                if x + 5 + need <= nxt - 6:
                    out.append(text(x + 5, y + 12, label, t, size=11, color=t.ink, caps=True))
                    last_end = x + 5 + need
                elif x - 5 - need >= last_end + 6:
                    out.append(text(x - 5, y + 12, label, t, size=11, color=t.ink, caps=True, anchor="end"))
                    last_end = x

    def full_line(at: float, color: str, label: str, dash: str, left: bool) -> None:
        x = X(at)
        d = f' stroke-dasharray="{dash}"' if dash else ""
        out.append(
            f'<line x1="{x:.1f}" x2="{x:.1f}" y1="{top - 2}" y2="{axis_y}" stroke="{color}" stroke-width="1.5"{d}/>'
        )
        out.append(
            text(
                x - 5 if left else x + 5,
                top + 8,
                label,
                t,
                size=11,
                color=color,
                caps=True,
                anchor="end" if left else "start",
            )
        )

    # next start time per lane, so verdict labels only print where there is room
    starts: dict[str, list[float]] = {}
    for e in events:
        if e.node == "worker" and e.subtask and e.dur:
            starts.setdefault(e.subtask, []).append(X(e.t))

    round_start = t0
    for e in events:
        sid, tip = e.subtask, f"{e.node} {e.kind} {e.subtask or ''}: {e.detail} ({e.dur * 1000:.0f} ms)"
        if e.node == "planner":
            bar("planner", e.t, e.dur, "coord", tip, e.kind)
            round_start = e.t + e.dur
        elif e.node == "worker" and sid in titles:
            if e.kind == "done":
                bar(sid, e.t, e.dur, "call", tip)
            elif e.kind in ("retry", "exhausted", "error"):
                bar(sid, e.t, e.dur, "failed", tip)
            elif e.kind == "backoff":
                wait(sid, e.t, e.dur, tip)
        elif e.node == "judge" and e.kind in ("accept", "reject") and sid in titles:
            at = e.t + e.dur
            layer = m.group(1) if (m := re.match(r"\[(\w+)\]", e.detail)) else ""
            room = min((s - X(at) for s in starts.get(sid, []) if s >= X(at) - 2), default=1e9)
            verdict_mark(sid, at, e.kind == "accept", layer, tip, room)
        elif e.node == "judge" and e.kind == "gap":
            bar("judge", e.t, e.dur, "coord", tip)
        elif e.node == "judge" and e.kind == "verdict":
            rule("judge", e.t, e.detail.split(" after")[0].split(" (")[0].replace("_", " "), tip)
            round_start = e.t
        elif e.node == "human":
            rule("human", e.t, e.kind.replace("_", " "), tip)
        elif e.node == "synthesizer":
            bar("synthesizer", e.t, e.dur, "coord", tip, e.kind)
        elif e.node == "pipeline" and e.kind == "crash":
            if (m := re.search(r"\b(s\d+)\b", e.detail)) and m.group(1) in titles:
                bar(m.group(1), round_start, e.t - round_start, "failed", tip)
            full_line(e.t, t.accent, "killed", "", left=True)
        elif e.node == "pipeline" and e.kind == "resume":
            full_line(e.t, t.ink, "resumed", "2 3", left=False)

    draw_rules()
    out.append("</svg>")
    return "\n".join(out)


def render_scenario(name: str, path: str, latency_scale: float = 1.0) -> None:
    """Write one theme to `path`, or both themes when `path` ends in a stem without `.svg`."""
    events, titles = collect(name, latency_scale)
    p = Path(path)
    if p.suffix == ".svg":
        p.write_text(render(events, titles, THEMES[0]))
        return
    for t in THEMES:
        Path(f"{path}-{t.name}.svg").write_text(render(events, titles, t))
