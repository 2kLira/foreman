"""Regenerate docs/scenarios.md and every timeline SVG from real runs, so the
docs can never drift from what the code actually does.

    python scripts/gen_scenario_docs.py
"""

from __future__ import annotations

from pathlib import Path

from foreman.cli import stats
from foreman.diagram import render as diagram
from foreman.scenarios import SCENARIOS, TASK, play
from foreman.style import caption, picture, write_variants
from foreman.timeline import collect, render

DOCS = Path(__file__).resolve().parents[1] / "docs"
OUT = DOCS / "scenarios.md"

HEADER = f"""# Scenarios

Everything on this page is produced by `python scripts/gen_scenario_docs.py`, which runs the real graph
against the offline `ScriptedLLM`. Only the commentary is hand written. Timelines use simulated model
latency so parallelism and backoff are visible; the text traces run with latency off.

All scenarios share one task and one initial plan; only the injected failure changes:

> {TASK}

| id | subtask |
|----|---------|
| s1 | Cost comparison |
| s2 | Migration effort |
| s3 | Operational risk |

"""

COMMENTARY = {
    "happy_path": "The baseline. The three workers start together: they are dispatched with `Send` in one "
    "superstep and LangGraph runs them concurrently. The judge reviews the three answers concurrently too, "
    "after all of them have returned.",
    "transient_retry": "The retry is invisible to the judge. s1 and s3 finish while s2 fails, waits, fails, "
    "waits longer, then succeeds. It still counts as round 1 because a timeout says nothing about quality.",
    "judge_rejects": "The hard rules catch the bad answer before any model is asked to review it, which is free "
    "and deterministic. The violations travel back to the worker as feedback. s1 and s3 are not rerun.",
    "off_topic": "This answer is long, confident and cites a source, so every hard rule passes. It is caught by "
    "the second judge layer (`[llm]` in the trace) because it does not address the subtask. Rules are cheap, "
    "but they cannot read.",
    "hallucinated_citation": "The dangerous failure: the answer is on topic, confident, and cites a document that "
    "really exists, so every model based layer is satisfied. The grounding layer compares the quote with the "
    "document text and finds it is not there. The worker gets the exact quote that failed as feedback and "
    "comes back with verbatim citations. No reviewer call is spent on the fabricated version.",
    "replan": "Nothing is wrong with any single answer; the plan itself has a hole. The judge sends control back "
    "to the planner with the missing aspect, the planner appends `s4`, and only `s4` is dispatched.",
    "degraded": "The failure never clears. Each round s2 burns its three attempts, and after `max_rounds` the "
    "verdict becomes `give_up`. The final answer ships what was verified and names the gap instead of "
    "inventing it.",
    "crash_resume": "The process is killed while s3 is still running. A fresh `Execution` on the same thread and "
    "checkpointer calls `resume()`. LangGraph stored the writes of s1 and s2 when they finished, so they are "
    "restored, not recomputed: the meter shows exactly one extra worker call. With `make_checkpointer(path)` "
    "the same works across real process restarts (there is a test for that).",
    "human_review": "With `human_review=True` the judge escalates instead of giving up. The `human_review` node "
    "calls LangGraph's `interrupt()`, the run is parked in the checkpointer, and the caller gets the question, "
    "the gaps and the reasons. Here the reviewer grants one more round with a note; the note is appended to "
    "the worker's feedback.",
    "over_budget": "Budgets are checked between rounds, so a round in flight always finishes and nothing is "
    "cut off mid call. Once the limit is reached the judge gives up instead of starting the repair round, and "
    "the stated reason travels with the result (`stop_reason`). The synthesizer still runs so the caller "
    "gets an answer; that last call is the only one past the limit.",
    "chaos": "Four failures in one run, each handled by its own mechanism: the timeout by the worker retry, the "
    "sloppy answer by the rules, the off topic answer by the LLM review, the missing subtask by a replan. "
    "Rejected work and the new subtask run together in round 2.",
}


def trace_text(state, extra) -> str:
    events = sorted(state["trace"] + extra, key=lambda e: e.t)
    t0 = events[0].t
    rows = []
    for e in events[1:]:
        rows.append(f"{(e.t - t0) * 1000:5.0f}  {e.node:<11} {e.kind:<14} {e.subtask or '':<3} {e.detail}")
    return "\n".join(rows)


def usage_text(meter) -> str:
    rows = ["| role | calls | failed | input tokens | output tokens |", "|---|---|---|---|---|"]
    for role, u in meter.by_role().items():
        if u.calls:
            rows.append(f"| {role} | {u.calls} | {u.failed or ''} | {u.input_tokens:,} | {u.output_tokens:,} |")
    t = meter.total()
    rows.append(f"| total | {t.calls} | {t.failed or ''} | {t.input_tokens:,} | {t.output_tokens:,} |")
    return "\n".join(rows)


def main() -> None:
    (DOCS / "img").mkdir(parents=True, exist_ok=True)
    write_variants(DOCS / "img", "pipeline", diagram)
    fig = 0
    parts = [
        HEADER,
        "## Summary\n\n| scenario | verdict | rounds | subtasks | worker runs | model calls | notes |",
        "|---|---|---|---|---|---|---|",
    ]
    bodies = []
    for name, sc in SCENARIOS.items():
        markers = []
        p = play(sc, lambda e, m=markers: m.append(e) if e.node == "pipeline" else None)
        st, tot = stats(p.state), p.llm.meter.total()
        notes = "; ".join(
            filter(
                None,
                [
                    "crashed and resumed" if p.crashed else "",
                    f"asked a human {len(p.asked)}x" if p.asked else "",
                    ("gap: " + ", ".join(st["gaps"])) if st["gaps"] else "",
                ],
            )
        )
        parts.append(
            f"| [{name}](#{name}) | {st['verdict']} | {st['rounds']} | {st['subtasks']} | "
            f"{st['worker_runs']} | {tot.calls} | {notes} |"
        )

        events, titles = collect(name, latency_scale=1.0)
        write_variants(DOCS / "img", f"timeline-{name}", lambda t, ev=events, ti=titles: render(ev, ti, t))
        fig += 1

        bodies.append(
            f"## {name}\n\n{sc.title}. {sc.story.replace('`', '')}\n\n{COMMENTARY[name]}\n\n"
            f"{picture(f'img/timeline-{name}', f'Timeline of the {name} scenario')}\n"
            f"{caption(fig, f'{sc.title}. One lane per subtask, simulated model latency, real orchestration.')}\n\n"
            f"Run it: `foreman demo {name}`\n\n```text\n{trace_text(p.state, markers)}\n```\n\n"
            f"Model usage (simulated tokens):\n\n{usage_text(p.llm.meter)}\n\n"
            f"Final answer:\n\n```text\n{p.state['final']}\n```\n"
        )
        print(f"  {name}")
    OUT.write_text("\n".join(parts) + "\n\n" + "\n".join(bodies))
    print(f"wrote {OUT}")


if __name__ == "__main__":
    main()
