# foreman

A multi agent research pipeline on LangGraph that is built to fail well, and measures how well it does.

<sub>Python 3.10+&nbsp;&nbsp;·&nbsp;&nbsp;LangGraph 1.x&nbsp;&nbsp;·&nbsp;&nbsp;mypy strict&nbsp;&nbsp;·&nbsp;&nbsp;<a href="https://github.com/2kLira/foreman/actions/workflows/ci.yml">CI</a>&nbsp;&nbsp;·&nbsp;&nbsp;MIT</sub>

At 30% injected faults per model call, foreman returns a correct answer 96% of the time and a silently wrong one 0% of the time, against 37% and 42% for a single pass.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/img/bench-wrong-dark.svg">
  <img src="docs/img/bench-wrong-light.svg" width="100%" alt="Silently wrong answers by fault rate and configuration">
</picture>
<p><sub>Fig. 1&nbsp;&nbsp;Share of runs where bad content reached the final answer, 200 seeded runs per point. Red is the default configuration; each other line removes one layer of the judge.</sub></p>

## Run it

```bash
git clone https://github.com/2kLira/foreman && cd foreman
pip install -e ".[dev]"
foreman demo chaos          # streams live, no API key needed
```

## How it works

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/img/pipeline-dark.svg">
  <img src="docs/img/pipeline-light.svg" width="100%" alt="Planner, parallel workers, judge and synthesizer, with revise, replan and escalate paths">
</picture>
<p><sub>Fig. 2&nbsp;&nbsp;The graph. Returns run above the spine, inputs and the human below it.</sub></p>

A planner splits the question into subtasks, and LangGraph's `Send` API gives each one its own worker in the same superstep. Each worker retrieves the most relevant documents from a corpus and must cite them with verbatim quotes. The judge then runs four layers, cheapest first, and the first failure decides. Rules check the shape of the answer for free. Grounding checks every quote against its source, also for free. A reviewer model scores relevance, and a stricter audit re-checks only the answers that pass by a narrow margin. Rejected subtasks go back to a fresh worker with the judge's feedback while accepted work is kept, a gap in the plan goes back to the planner, and when the rounds run out the graph can pause for a person instead of guessing. The synthesizer only ever sees accepted work.

## Failure, scenario by scenario

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/img/timeline-chaos-dark.svg">
  <img src="docs/img/timeline-chaos-light.svg" width="100%" alt="Timeline of the chaos scenario">
</picture>
<p><sub>Fig. 3&nbsp;&nbsp;Four failures in one run. A timeout is retried inside the worker, sloppy work fails the rules, an off topic answer fails the reviewer, and a missing subtask triggers a replan.</sub></p>

Eleven deterministic scenarios each inject one failure: a timeout, lazy work, an answer to the wrong question, a fabricated quote, an incomplete plan, a dependency that never recovers, a process killed mid round, a human decision, a spent budget, and all of them at once. Every one has a timeline, a full trace and its token usage in [docs/scenarios.md](docs/scenarios.md), generated from real runs.

<details>
<summary>Commands</summary>

```bash
foreman demo                         # summary of every scenario
foreman demo hallucinated_citation   # one scenario, streamed live, with token usage
foreman demo human_review -i         # you are the human reviewer
foreman demo chaos --otel            # also emit OpenTelemetry spans
foreman bench --out docs/benchmark.md
foreman calibrate --out docs/calibration.md
```

</details>

## Where the judge is still weak

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/img/calibration-dark.svg">
  <img src="docs/img/calibration-light.svg" width="100%" alt="Judge false accepts and false rejects by pass threshold">
</picture>
<p><sub>Fig. 4&nbsp;&nbsp;Judge error rates on 26 hand written, labelled answers, by pass threshold. Solid audits every answer, dashed only narrow passes.</sub></p>

The benchmark can only contain failures I thought to inject, so the same judge is also measured against answers written by hand across six failure families. The free layers catch every sloppy and fabricated answer. The offline reviewers, which are keyword matchers, reject 40% of good answers and cannot see vague answers or answers that contradict their own source; [docs/calibration.md](docs/calibration.md) has the breakdown. The harness is the part that transfers: `foreman calibrate --provider anthropic` produces the same figure for the live judge, which is how its threshold should be chosen.

## Engineering

Model calls are bounded before a run starts by `worst_case_calls(cfg)`, and property tests check hundreds of generated fault combinations against that bound; call and cost budgets stop new rounds and say why. A single semaphore caps concurrent calls, and a provider's Retry-After overrides the computed backoff. Runs are checkpointed in memory or SQLite, so a crashed run resumes without redoing finished work, and cancellation is cooperative. Every model call, wait and review is a span with real timing, streamed by the CLI and exportable to OpenTelemetry. The package passes `mypy --strict`, and CI runs lint, types, 59 tests plus the property tests on three Python versions, every scenario, and a Docker smoke test. Reasoning and rejected alternatives are in [docs/decisions.md](docs/decisions.md), internals in [docs/architecture.md](docs/architecture.md).

## Service

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/img/viewer-dark.png">
  <img src="docs/img/viewer-light.png" width="100%" alt="The live viewer after a run">
</picture>
<p><sub>Fig. 5&nbsp;&nbsp;The live viewer, driven entirely by the public API.</sub></p>

`foreman serve` exposes runs over HTTP with Server-Sent Events, and a paused human review is a plain request. `/?scenario=chaos` starts a demo run directly.

<details>
<summary>Endpoints</summary>

```text
POST /runs                    {"scenario": "chaos"} or {"task": "...", "human_review": true}
GET  /runs/{id}               status, verdict, answer, pending question, usage per role
GET  /runs/{id}/events        SSE: replay from ?after=n, then live, ends with a status event
POST /runs/{id}/decision      {"action": "retry" | "accept_partial", "note": "..."}
POST /runs/{id}/cancel        stop cooperatively, ship what is verified
```

```bash
pip install -e ".[server]" && foreman serve
docker build -t foreman . && docker run -p 8000:8000 foreman
```

</details>

<details>
<summary>Live runs with a real model</summary>

```bash
pip install -e ".[anthropic,durable]"
export ANTHROPIC_API_KEY=...
foreman calibrate --provider anthropic --out docs/calibration-live.md
foreman run "Should our 5 person agency move from Notion to Linear?" --human --db runs.sqlite
foreman run --resume --thread <id printed at start> --db runs.sqlite
```

Another provider means implementing the six methods of the `LLM` protocol in [src/foreman/llm.py](src/foreman/llm.py). Another corpus is a folder of markdown files.

</details>

## Limitations

The offline reviewers are keyword matchers, and the calibration shows what that costs. Retrieval is TF-IDF, fine for dozens of documents and not for thousands. Simulated token counts are estimates and prices are placeholders. Live mode is tested up to the API boundary, since CI never calls a paid model. The service keeps its run index in memory, so it runs as one process.

<sub>Guillermo Lira Sánchez&nbsp;&nbsp;·&nbsp;&nbsp;Tecnológico de Monterrey, Apple Developer Academy Naples&nbsp;&nbsp;·&nbsp;&nbsp;<a href="https://github.com/2kLira">github.com/2kLira</a></sub>
