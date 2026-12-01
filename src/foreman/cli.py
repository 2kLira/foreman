"""Command line entry point.

foreman demo happy_path      run one offline scenario and print its trace
foreman demo --all           run every scenario, then a summary table
foreman run "your task"      live run against Anthropic (needs API key)
foreman graph                print the compiled graph as Mermaid
"""

from __future__ import annotations

import argparse
import sys
import time
from collections import Counter

from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table

from .graph import PipelineConfig, build_graph, run
from .llm import ScriptedLLM
from .scenarios import PLAN, SCENARIOS, TASK

console = Console()

STYLE = {
    "plan": "bold cyan",
    "replan": "bold cyan",
    "start": "white",
    "done": "green",
    "retry": "yellow",
    "exhausted": "bold red",
    "error": "bold red",
    "accept": "green",
    "reject": "red",
    "gap": "magenta",
    "verdict": "bold",
    "complete": "bold green",
    "partial": "bold yellow",
}


def render_trace(state) -> None:
    # parallel workers append their events in batches; sort to get real chronology
    trace = sorted(state["trace"], key=lambda e: e.t)
    t0 = trace[0].t
    table = Table(box=None, pad_edge=False, show_header=True, header_style="dim")
    table.add_column("ms", justify="right", style="dim")
    table.add_column("node")
    table.add_column("event")
    table.add_column("subtask", style="bold")
    table.add_column("detail", overflow="fold")
    for e in trace[1:]:
        s = STYLE.get(e.kind, "")
        table.add_row(
            f"{(e.t - t0) * 1000:.0f}", e.node, f"[{s}]{e.kind}[/]", e.subtask or "", escape(e.detail)
        )
    console.print(table)


def stats(state) -> dict:
    worker_calls = Counter(e.subtask for e in state["trace"] if e.node == "worker" and e.kind == "start")
    attempts = sum(
        1 for e in state["trace"] if e.node == "worker" and e.kind in ("done", "retry", "exhausted", "error")
    )
    return {
        "verdict": state["verdict"],
        "rounds": max((r.round for r in state["results"].values()), default=0),
        "subtasks": len(state["plan"]),
        "worker_runs": sum(worker_calls.values()),
        "llm_attempts": attempts,
        "gaps": state.get("gaps", []),
    }


def demo(name: str, quiet: bool = False) -> dict:
    sc = SCENARIOS[name]
    t = time.perf_counter()
    state = run(TASK, sc.llm(), sc.config)
    elapsed = time.perf_counter() - t
    st = stats(state) | {"ms": round(elapsed * 1000)}
    if not quiet:
        console.print(
            Panel(
                f"[bold]{sc.title}[/]\n{sc.story}\n\n[dim]expected:[/] {sc.expect}",
                title=f"scenario: {name}",
                expand=False,
            )
        )
        render_trace(state)
        console.print(Panel(state["final"], title=f"final answer ({st['verdict']})", expand=False))
        console.print(
            f"[dim]rounds {st['rounds']} | subtasks {st['subtasks']} | worker runs {st['worker_runs']}"
            f" | model attempts {st['llm_attempts']} | {st['ms']} ms[/]\n"
        )
    return st


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="foreman", description="Planner, parallel workers and a judge on LangGraph."
    )
    sub = p.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("demo", help="run offline scenarios (no API key)")
    d.add_argument("scenario", nargs="?", choices=list(SCENARIOS))
    d.add_argument("--all", action="store_true")
    r = sub.add_parser("run", help="live run with Anthropic")
    r.add_argument("task")
    r.add_argument("--model", default=None)
    r.add_argument("--max-rounds", type=int, default=3)
    sub.add_parser("graph", help="print the graph as Mermaid")
    args = p.parse_args(argv)

    if args.cmd == "graph":
        print(build_graph(ScriptedLLM(PLAN)).get_graph().draw_mermaid())
        return 0

    if args.cmd == "run":
        from .llm import AnthropicLLM

        state = run(
            args.task, AnthropicLLM(args.model), PipelineConfig(max_rounds=args.max_rounds, backoff_base=1.0)
        )
        render_trace(state)
        console.print(Panel(state["final"], title=f"final answer ({state['verdict']})"))
        return 0

    if args.all or not args.scenario:
        # `demo --all` prints every trace; bare `demo` prints only the summary
        rows = [(n, demo(n, quiet=not args.all)) for n in SCENARIOS]
        t = Table(title="all scenarios")
        for c in ("scenario", "verdict", "rounds", "subtasks", "worker runs", "model attempts", "gaps"):
            t.add_column(c)
        for n, s in rows:
            t.add_row(
                n,
                s["verdict"],
                str(s["rounds"]),
                str(s["subtasks"]),
                str(s["worker_runs"]),
                str(s["llm_attempts"]),
                ", ".join(s["gaps"]) or "none",
            )
        console.print(t)
        return 0

    demo(args.scenario)
    return 0


if __name__ == "__main__":
    sys.exit(main())
