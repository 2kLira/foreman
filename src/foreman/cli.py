"""Command line entry point.

foreman demo                     summary of every offline scenario
foreman demo chaos               stream one scenario live, with usage
foreman demo human_review -i     you answer the human review prompt
foreman bench                    fault injection benchmark
foreman timeline chaos -o x.svg  render a scenario timeline
foreman run "task"               live run against Anthropic
foreman graph                    print the compiled graph as Mermaid
"""

from __future__ import annotations

import argparse
import sys
import time
from collections import Counter
from typing import Any

from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.prompt import Prompt
from rich.table import Table

from .graph import PipelineConfig, build_graph, make_checkpointer
from .llm import Meter
from .models import HumanDecision
from .providers.scripted import ScriptedLLM
from .runner import OnEvent
from .scenarios import PLAN, SCENARIOS, TASK, play
from .state import Event, PipelineState

console = Console()

# Same system as the figures: ink, dim gray, and one accent for the things to look at.
ACCENT = "#D7261E"
STYLE = {
    "plan": "bold",
    "replan": "bold",
    "done": "default",
    "accept": "default",
    "retry": "bold",
    "exhausted": "bold",
    "error": "bold",
    "reject": "bold",
    "backoff": "dim",
    "gap": "bold",
    "verdict": "bold",
    "complete": "bold",
    "partial": "bold",
    "crash": f"bold {ACCENT}",
    "resume": "bold",
    "retry_human": f"bold {ACCENT}",
    "accept_partial": f"bold {ACCENT}",
    "cancelled": "bold",
}


class LivePrinter:
    """Prints events as the graph streams them."""

    def __init__(self) -> None:
        self.t0 = time.time()

    def __call__(self, e: Event) -> None:
        s = STYLE.get(e.kind, "default")
        dur = f" [dim]({e.dur * 1000:.0f}ms)[/]" if e.dur >= 0.001 else ""
        console.print(
            f"[dim]{(e.t - self.t0) * 1000:6.0f}[/]  {e.node:<11} [{s}]{e.kind:<9}[/] "
            f"[bold]{e.subtask or '':<3}[/] {escape(e.detail)}{dur}",
            highlight=False,
        )


def stats(state: PipelineState) -> dict[str, Any]:
    runs = Counter(e.subtask for e in state["trace"] if e.node == "worker" and e.kind == "start")
    return {
        "verdict": state["verdict"],
        "rounds": max((r.round for r in state["results"].values()), default=0),
        "subtasks": len(state["plan"]),
        "worker_runs": sum(runs.values()),
        "gaps": state.get("gaps", []),
    }


def usage_table(meter: Meter, title: str = "usage") -> Table:
    t = Table(title=title, title_style="dim", box=None, header_style="dim")
    for c in ("role", "calls", "failed", "in tok", "out tok", "time"):
        t.add_column(c, justify="right" if c != "role" else "left")
    for role, u in meter.by_role().items():
        if u.calls:
            t.add_row(
                role,
                str(u.calls),
                str(u.failed or ""),
                f"{u.input_tokens:,}",
                f"{u.output_tokens:,}",
                f"{u.seconds:.2f}s",
            )
    tot = meter.total()
    t.add_row(
        "[bold]total",
        f"[bold]{tot.calls}",
        str(tot.failed or ""),
        f"{tot.input_tokens:,}",
        f"{tot.output_tokens:,}",
        f"${meter.cost(tot):.4f}",
    )
    return t


def ask_human(payload: dict[str, Any]) -> HumanDecision:
    console.print(
        Panel(
            f"{payload['question']}\n\nround {payload['round']}, gaps: {', '.join(payload['gaps'])}\n"
            + "\n".join(f"{k}: {escape(v)}" for k, v in payload["reasons"].items()),
            title="human review",
            border_style="yellow",
            expand=False,
        )
    )
    action = Prompt.ask("decision", choices=["retry", "accept_partial"], default="retry")
    note = Prompt.ask("note for the workers", default="")
    return HumanDecision(action="retry" if action == "retry" else "accept_partial", note=note)


def demo_one(name: str, latency: float, interactive: bool, otel: bool = False) -> None:
    sc = SCENARIOS[name]
    if interactive:
        sc = type(sc)(**{**sc.__dict__, "decisions": []})
    console.print(
        Panel(
            f"[bold]{sc.title}[/]\n{sc.story}\n\n[dim]expected:[/] {sc.expect}",
            title=f"scenario: {name}",
            expand=False,
        )
    )
    t = time.perf_counter()
    on_event: OnEvent = LivePrinter()
    sink = None
    if otel:
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import ConsoleSpanExporter, SimpleSpanProcessor

        from .telemetry import OTelSink

        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(ConsoleSpanExporter()))
        sink = OTelSink(provider.get_tracer("foreman"))
        printer = on_event

        def on_event(e: Event) -> None:
            printer(e)
            sink(e)

    if interactive:
        from .runner import Execution

        llm = sc.llm(latency)
        state = Execution(llm, sc.config).start(TASK, on_event, ask_human)
        meter = llm.meter
    else:
        p = play(sc, on_event, latency_scale=latency)
        state, meter = p.state, p.llm.meter
    if sink:
        sink.close(state)
    st = stats(state)
    console.print(Panel(state["final"], title=f"final answer ({st['verdict']})", expand=False))
    console.print(usage_table(meter, "usage (simulated tokens, placeholder prices)"))
    console.print(
        f"[dim]rounds {st['rounds']} | subtasks {st['subtasks']} | worker runs {st['worker_runs']} "
        f"| wall {time.perf_counter() - t:.2f}s[/]\n"
    )


def demo_summary() -> None:
    t = Table(title="all scenarios (run offline, latency off)")
    for c in ("scenario", "verdict", "rounds", "subtasks", "worker runs", "model calls", "tokens", "notes"):
        t.add_column(c)
    for n, sc in SCENARIOS.items():
        p = play(sc)
        st, tot = stats(p.state), p.llm.meter.total()
        notes = []
        if p.crashed:
            notes.append("crashed + resumed")
        if p.asked:
            notes.append(f"asked a human {len(p.asked)}x")
        if st["gaps"]:
            notes.append("gap: " + ", ".join(st["gaps"]))
        t.add_row(
            n,
            st["verdict"],
            str(st["rounds"]),
            str(st["subtasks"]),
            str(st["worker_runs"]),
            str(tot.calls),
            f"{tot.input_tokens + tot.output_tokens:,}",
            "; ".join(notes),
        )
    console.print(t)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="foreman", description="Planner, parallel workers and a judge on LangGraph.")
    sub = p.add_subparsers(dest="cmd", required=True)

    d = sub.add_parser("demo", help="offline scenarios (no API key)")
    d.add_argument("scenario", nargs="?", choices=list(SCENARIOS))
    d.add_argument("--all", action="store_true", help="stream every scenario")
    d.add_argument("--fast", action="store_true", help="no simulated latency")
    d.add_argument("-i", "--interactive", action="store_true", help="answer human reviews yourself")
    d.add_argument("--otel", action="store_true", help="also emit OpenTelemetry spans to the console")

    b = sub.add_parser("bench", help="fault injection benchmark")
    b.add_argument("--runs", type=int, default=200)
    b.add_argument("--out", default=None, help="write the markdown report and SVG chart next to this path")
    b.add_argument("--redraw", action="store_true", help="redraw figures from the saved results, no rerun")

    cal = sub.add_parser("calibrate", help="measure the judge against labelled answers")
    cal.add_argument("--provider", choices=["scripted", "anthropic"], default="scripted")
    cal.add_argument("--out", default=None, help="write the markdown report and chart next to this path")

    tl = sub.add_parser("timeline", help="render a scenario as an SVG timeline")
    tl.add_argument("scenario", choices=list(SCENARIOS))
    tl.add_argument("-o", "--out", required=True)

    r = sub.add_parser("run", help="live run with Anthropic")
    r.add_argument("task", nargs="?")
    r.add_argument("--model", default=None)
    r.add_argument("--max-rounds", type=int, default=3)
    r.add_argument("--human", action="store_true", help="ask before giving up")
    r.add_argument("--db", default=None, help="SQLite checkpoint file, enables --resume across processes")
    r.add_argument("--thread", default=None, help="thread id to start or resume")
    r.add_argument("--resume", action="store_true")

    sv = sub.add_parser("serve", help="HTTP API with live viewer (needs the [server] extra)")
    sv.add_argument("--host", default="127.0.0.1")
    sv.add_argument("--port", type=int, default=8000)

    sub.add_parser("graph", help="print the graph as Mermaid")
    args = p.parse_args(argv)

    if args.cmd == "serve":
        import uvicorn

        console.print(f"foreman API on http://{args.host}:{args.port}  (viewer at /, docs at /docs)")
        uvicorn.run("foreman.server:app", host=args.host, port=args.port, log_level="warning")
    elif args.cmd == "graph":
        print(build_graph(ScriptedLLM(PLAN)).get_graph().draw_mermaid())
    elif args.cmd == "bench":
        from .bench import main as bench_main

        bench_main(args.runs, args.out, args.redraw)
    elif args.cmd == "calibrate":
        from .calibrate import run as calibrate

        calibrate(args.provider, args.out)
    elif args.cmd == "timeline":
        from .timeline import render_scenario

        render_scenario(args.scenario, args.out)
        console.print(f"wrote {args.out}")
    elif args.cmd == "run":
        from .providers.anthropic import AnthropicLLM
        from .runner import Execution

        if not args.resume and not args.task:
            p.error("run needs a task, or --resume with --thread and --db")
        llm = AnthropicLLM(args.model)
        cfg = PipelineConfig(max_rounds=args.max_rounds, backoff_base=1.0, human_review=args.human)
        ex = Execution(llm, cfg, checkpointer=make_checkpointer(args.db), thread_id=args.thread)
        console.print(f"[dim]thread {ex.thread_id}" + (f", checkpoints in {args.db}" if args.db else "") + "[/]")
        printer, decide = LivePrinter(), ask_human if args.human else None
        state = ex.resume(printer, decide) if args.resume else ex.start(args.task, printer, decide)
        console.print(Panel(state["final"], title=f"final answer ({state['verdict']})"))
        console.print(usage_table(llm.meter, f"usage ({llm.model})"))
    elif args.scenario and not args.all:
        demo_one(args.scenario, 0.0 if args.fast else 1.0, args.interactive, args.otel)
    elif args.all:
        for n in SCENARIOS:
            demo_one(n, 0.0 if args.fast else 1.0, False)
    else:
        demo_summary()
    return 0


if __name__ == "__main__":
    sys.exit(main())
