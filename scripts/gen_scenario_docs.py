"""Regenerate docs/scenarios.md from real runs, so the docs can never drift
from what the code actually does.

    python scripts/gen_scenario_docs.py
"""

from __future__ import annotations

from pathlib import Path

from foreman import run
from foreman.cli import stats
from foreman.scenarios import SCENARIOS, TASK

OUT = Path(__file__).resolve().parents[1] / "docs" / "scenarios.md"

HEADER = f"""# Scenarios

Every trace on this page was produced by `python scripts/gen_scenario_docs.py`,
which runs the real graph with the offline `ScriptedLLM`. Nothing here is hand
written except the commentary. Timings are milliseconds since the run started;
backoff is shortened to 50 ms so the demo is fast.

All scenarios share one task and one initial plan, only the injected failure changes:

> {TASK}

| id | subtask |
|----|---------|
| s1 | Cost comparison |
| s2 | Migration effort |
| s3 | Operational risk |

"""

COMMENTARY = {
    "happy_path": "The baseline. Note the three workers start within a millisecond of each other: they are "
    "dispatched with `Send` in one superstep and LangGraph runs them concurrently. The judge "
    "runs exactly once, after all three have returned.",
    "transient_retry": "The retry is invisible to the judge. s1 and s3 finish immediately while s2 backs "
    "off 50 ms, then 100 ms, then succeeds. The round still counts as 1 because a timeout says "
    "nothing about quality, so it should not cost a review cycle.",
    "judge_rejects": "The hard rules catch the bad answer before any model is asked to review it, which is "
    "free and deterministic. The list of violations travels back to the worker as feedback. "
    "s1 and s3 are not rerun; their round 1 results are reused as is.",
    "off_topic": "This answer is long, confident and cites a source, so every hard rule passes. It is caught "
    "by the second judge layer (`[llm]` in the trace) because it does not address the subtask. "
    "This is why the judge has two layers: rules are cheap, but they cannot read.",
    "replan": "Here nothing is wrong with any single answer; the plan itself has a hole. The judge sends "
    "control back to the planner with the missing aspect. The planner appends `s4` and only "
    "`s4` is dispatched. The first three results are kept.",
    "degraded": "The failure never clears. Each round s2 burns its three attempts, the judge records the "
    "failure, and after `max_rounds` the verdict becomes `give_up`. The final answer still ships "
    "what was verified and names the gap explicitly instead of making something up.",
    "chaos": "Four different failures in one run, each handled by its own mechanism: the timeout is "
    "absorbed by the worker retry, the sloppy answer by the rules, the off topic answer by the "
    "LLM review, and the missing subtask by a replan. Rejected work and the new subtask run "
    "together in round 2.",
}


def trace_text(state) -> str:
    events = sorted(state["trace"], key=lambda e: e.t)
    t0 = events[0].t
    rows = []
    for e in events[1:]:
        rows.append(f"{(e.t - t0) * 1000:5.0f}  {e.node:<11} {e.kind:<9} {e.subtask or '':<3} {e.detail}")
    return "\n".join(rows)


def main() -> None:
    parts = [
        HEADER,
        "## Summary\n\n| scenario | verdict | rounds | subtasks | worker runs | model attempts | gaps |",
        "|---|---|---|---|---|---|---|",
    ]
    bodies = []
    for name, sc in SCENARIOS.items():
        state = run(TASK, sc.llm(), sc.config)
        st = stats(state)
        parts.append(
            f"| [{name}](#{name}) | {st['verdict']} | {st['rounds']} | {st['subtasks']} | "
            f"{st['worker_runs']} | {st['llm_attempts']} | {', '.join(st['gaps']) or 'none'} |"
        )
        bodies.append(
            f"## {name}\n\n**{sc.title}.** {sc.story}\n\n{COMMENTARY[name]}\n\n"
            f"Run it: `foreman demo {name}`\n\n```text\n{trace_text(state)}\n```\n\n"
            f"Final answer:\n\n```text\n{state['final']}\n```\n"
        )
    OUT.write_text("\n".join(parts) + "\n\n" + "\n".join(bodies))
    print(f"wrote {OUT}")


if __name__ == "__main__":
    main()
