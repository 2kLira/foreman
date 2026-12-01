"""Render a run as an SVG timeline: one lane per subtask, real timings.

Bars are spans from the trace (model calls, backoff waits, reviews), so what
you see is what the graph actually did, including parallel workers, retries,
review verdicts, crashes and human decisions.
"""

from __future__ import annotations

import re
from html import escape

from .scenarios import SCENARIOS, play
from .state import Event

INK, INK2, GRID, SURFACE = "#1a1a1a", "#6b6b6b", "#ececec", "#ffffff"
GOOD, CRITICAL, WAIT, COORD = "#0aac23", "#dc3c3d", "#d9d9d9", "#3a3a3a"
FONT = 'font-family="ui-sans-serif, -apple-system, Segoe UI, Helvetica, Arial, sans-serif"'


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


def render(events: list[Event], titles: dict[str, str], heading: str, sub: str) -> str:
    t0 = events[0].t
    t_end = max(e.t + e.dur for e in events)
    span = max(t_end - t0, 0.001)

    lanes = ["planner"] + list(titles) + ["judge"]
    if any(e.node == "human" for e in events):
        lanes.append("human")
    lanes.append("synthesizer")
    LW, W, ROW, TOP = 190, 980, 34, 78
    pw = W - LW - 30
    H = TOP + ROW * len(lanes) + 62

    def X(t: float) -> float:
        return LW + pw * (t - t0) / span

    def lane_y(lane: str) -> float:
        return TOP + ROW * lanes.index(lane)

    out = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" width="{W}" height="{H}" {FONT}>',
        f'<rect width="{W}" height="{H}" fill="{SURFACE}"/>',
        f'<text x="20" y="30" font-size="16" font-weight="600" fill="{INK}">{escape(heading)}</text>',
        f'<text x="20" y="50" font-size="12" fill="{INK2}">{escape(sub)}</text>',
    ]
    # time grid
    step = 0.25 if span < 2 else 0.5 if span < 5 else 1.0
    k = 0.0
    while k <= span + 1e-9:
        x = X(t0 + k)
        out.append(f'<line x1="{x:.1f}" x2="{x:.1f}" y1="{TOP - 6}" y2="{H - 50}" stroke="{GRID}"/>')
        out.append(
            f'<text x="{x:.1f}" y="{H - 36}" font-size="10.5" fill="{INK2}" text-anchor="middle">{k:.2g}s</text>'
        )
        k += step
    for lane in lanes:
        y = lane_y(lane)
        label = f"{lane}  {titles[lane]}" if lane in titles else lane
        out.append(f'<text x="20" y="{y + 20}" font-size="12" fill="{INK}">{escape(label)}</text>')
        out.append(f'<line x1="{LW}" x2="{W - 30}" y1="{y + ROW:.1f}" y2="{y + ROW:.1f}" stroke="{GRID}"/>')

    def bar(lane: str, t: float, dur: float, fill: str, text: str, tip: str, hatch: bool = False) -> None:
        x, w, y = X(t), max(pw * dur / span, 3), lane_y(lane) + 7
        pattern = ' fill-opacity="0.9"' if not hatch else ""
        out.append(
            f'<rect x="{x:.1f}" y="{y}" width="{w:.1f}" height="20" rx="4" fill="{fill}"{pattern} '
            f'stroke="{SURFACE}" stroke-width="2"><title>{escape(tip)}</title></rect>'
        )
        if text and w > 7 * len(text):
            color = INK if fill in (WAIT,) else SURFACE
            out.append(f'<text x="{x + 6:.1f}" y="{y + 14}" font-size="10.5" fill="{color}">{escape(text)}</text>')

    starts: dict[str, list[float]] = {}
    for e in events:
        if e.node == "worker" and e.subtask and e.dur:
            starts.setdefault(e.subtask, []).append(X(e.t))

    def tick(lane: str, t: float, color: str, text: str, tip: str) -> None:
        x, y = X(t), lane_y(lane)
        room = min((s - x for s in starts.get(lane, []) if s >= x - 2), default=1e9)
        if room < 7 * len(text) + 8:
            text = text[:1]  # keep the glyph, drop the words when the next bar is close
        out.append(
            f'<line x1="{x:.1f}" x2="{x:.1f}" y1="{y + 5}" y2="{y + 29}" stroke="{color}" stroke-width="2">'
            f"<title>{escape(tip)}</title></line>"
        )
        out.append(f'<text x="{x + 5:.1f}" y="{y + 21}" font-size="10.5" fill="{INK}">{escape(text)}</text>')

    def vline(t: float, color: str, text: str, dash: str = "4 3", left: bool = False) -> None:
        x = X(t)
        anchor, dx = ("end", -4) if left else ("start", 4)
        out.append(
            f'<line x1="{x:.1f}" x2="{x:.1f}" y1="{TOP - 14}" y2="{H - 50}" stroke="{color}" '
            f'stroke-width="1.5" stroke-dasharray="{dash}"/>'
        )
        out.append(
            f'<text x="{x + dx:.1f}" y="{TOP - 16}" font-size="10.5" fill="{color}" text-anchor="{anchor}">'
            f"{escape(text)}</text>"
        )

    round_start = t0
    for e in events:
        sid, tip = e.subtask, f"{e.node} {e.kind} {e.subtask or ''}: {e.detail} ({e.dur * 1000:.0f} ms)"
        if e.node == "planner":
            bar("planner", e.t, e.dur, COORD, e.kind, tip)
            round_start = e.t + e.dur
        elif e.node == "worker" and sid in titles:
            if e.kind == "done":
                bar(sid, e.t, e.dur, GOOD, "ok", tip)
            elif e.kind in ("retry", "exhausted", "error"):
                bar(sid, e.t, e.dur, CRITICAL, "timeout" if "timeout" in e.detail else "failed", tip)
            elif e.kind == "backoff":
                bar(sid, e.t, e.dur, WAIT, "wait", tip)
        elif e.node == "judge" and e.kind in ("accept", "reject") and sid in titles:
            layer = re.match(r"\[(\w+)\]", e.detail)
            mark = ("✓ " if e.kind == "accept" else "✕ ") + (layer.group(1) if layer else "")
            tick(sid, e.t + e.dur, GOOD if e.kind == "accept" else CRITICAL, mark, tip)
        elif e.node == "judge" and e.kind == "gap":
            bar("judge", e.t, e.dur, COORD, "gap found", tip)
        elif e.node == "judge" and e.kind == "verdict":
            verdict = e.detail.split(" after")[0]
            tick("judge", e.t, INK, verdict, tip)
            round_start = e.t
        elif e.node == "human":
            tick("human", e.t, INK, e.kind.replace("_", " "), tip)
        elif e.node == "synthesizer":
            bar("synthesizer", e.t, e.dur, COORD, e.kind, tip)
        elif e.node == "pipeline" and e.kind == "crash":
            m = re.search(r"\b(s\d+)\b", e.detail)
            if m and m.group(1) in titles:
                bar(m.group(1), round_start, e.t - round_start, CRITICAL, "killed", tip)
            vline(e.t, CRITICAL, "process killed", left=True)
        elif e.node == "pipeline" and e.kind == "resume":
            vline(e.t, INK, "resumed from checkpoint", "2 2")

    legend = [
        (GOOD, "model call ok / accepted"),
        (CRITICAL, "failed / rejected"),
        (WAIT, "backoff"),
        (COORD, "coordinator"),
    ]
    lx = LW
    for color, text in legend:
        out.append(f'<rect x="{lx}" y="{H - 12}" width="10" height="10" rx="2" fill="{color}"/>')
        out.append(f'<text x="{lx + 14}" y="{H - 3}" font-size="10.5" fill="{INK2}">{text}</text>')
        lx += 14 + 6 * len(text) + 22
    out.append("</svg>")
    return "\n".join(out)


def render_scenario(name: str, path: str, latency_scale: float = 1.0) -> None:
    events, titles = collect(name, latency_scale)
    sc = SCENARIOS[name]
    svg = render(
        events, titles, f"{name}: {sc.title}", "simulated model latency, real orchestration; hover a bar for details"
    )
    with open(path, "w") as f:
        f.write(svg)
