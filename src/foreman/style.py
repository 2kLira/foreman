"""One visual system for every figure, the viewer and the docs.

Ink on paper, three grays, one accent. The accent has a single meaning
everywhere: the one thing to look at (the default configuration in the
benchmark, the current threshold in calibration, a crash in a timeline, a
run waiting for a human in the viewer). Success is never green and failure is
never a traffic light: failures are drawn with hatching and outlines.

Every SVG is generated twice, for GitHub's light and dark themes, and the
docs pick one with <picture>.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from html import escape
from pathlib import Path


@dataclass(frozen=True)
class Theme:
    name: str
    paper: str
    ink: str
    ink2: str  # secondary text, tick labels
    gray1: str  # secondary marks
    gray2: str  # leaders, waits
    rule: str  # gridlines
    accent: str


LIGHT = Theme("light", "#FFFFFF", "#111111", "#555555", "#8A8A8A", "#BDBDBD", "#E6E6E6", "#D7261E")
DARK = Theme("dark", "#0D1117", "#E6E6E6", "#9A9A9A", "#6E7681", "#484F58", "#21262D", "#F0524A")
THEMES = (LIGHT, DARK)

SANS = "'Helvetica Neue', Helvetica, Arial, 'Liberation Sans', 'Segoe UI', sans-serif"
MONO = "ui-monospace, 'SF Mono', Menlo, Consolas, 'Liberation Mono', monospace"


def open_svg(w: int, h: int, t: Theme) -> list[str]:
    return [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}" font-family="{SANS}">',
        f'<rect width="{w}" height="{h}" fill="{t.paper}"/>',
    ]


def text(
    x: float,
    y: float,
    s: str,
    t: Theme,
    *,
    size: float = 14,
    color: str | None = None,
    weight: int = 400,
    anchor: str = "start",
    caps: bool = False,
    num: bool = False,
) -> str:
    style = []
    if caps:
        style.append("letter-spacing:0.08em")
    if num:
        style.append("font-variant-numeric:tabular-nums")
    st = f' style="{";".join(style)}"' if style else ""
    body = escape(s.upper() if caps else s)
    return (
        f'<text x="{x:.1f}" y="{y:.1f}" font-size="{size}" font-weight="{weight}" '
        f'fill="{color or t.ink}" text-anchor="{anchor}"{st}>{body}</text>'
    )


def hatch_def(t: Theme, pid: str = "hatch") -> str:
    return (
        f'<defs><pattern id="{pid}" width="4" height="4" patternUnits="userSpaceOnUse" '
        f'patternTransform="rotate(45)"><rect width="4" height="4" fill="{t.paper}"/>'
        f'<line x1="0" y1="0" x2="0" y2="4" stroke="{t.ink}" stroke-width="1"/></pattern></defs>'
    )


def write_variants(directory: Path, stem: str, render: Callable[[Theme], str]) -> None:
    """`render(theme) -> str`; writes `stem-light.svg` and `stem-dark.svg`."""
    directory.mkdir(parents=True, exist_ok=True)
    for t in THEMES:
        (directory / f"{stem}-{t.name}.svg").write_text(render(t))


def picture(path_prefix: str, alt: str, width: str = "100%") -> str:
    """Markdown/HTML snippet that serves the right variant for the reader's theme."""
    return (
        "<picture>\n"
        f'  <source media="(prefers-color-scheme: dark)" srcset="{path_prefix}-dark.svg">\n'
        f'  <img src="{path_prefix}-light.svg" width="{width}" alt="{escape(alt)}">\n'
        "</picture>"
    )


def caption(n: int, s: str) -> str:
    return f"<p><sub>Fig. {n}&nbsp;&nbsp;{escape(s)}</sub></p>"
