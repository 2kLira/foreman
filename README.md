# foreman

[![ci](https://github.com/2kLira/foreman/actions/workflows/ci.yml/badge.svg)](https://github.com/2kLira/foreman/actions/workflows/ci.yml)
![python](https://img.shields.io/badge/python-3.10%2B-black)
![langgraph](https://img.shields.io/badge/LangGraph-1.x-black)
![tests](https://img.shields.io/badge/tests-59%20%2B%201.4k%20generated-black)
![mypy](https://img.shields.io/badge/mypy-strict-black)

A multi agent research pipeline on LangGraph that is built to fail well. A **planner** splits a question, **workers** research the pieces in parallel against a document corpus, a layered **judge** decides what is good enough and checks every citation, and a **synthesizer** answers from accepted work only.

The happy path is the easy part. This repo is about the rest: a model that times out or rate limits, lazy work, a confident answer to the wrong question, a quote that was never in the source, a plan that forgot something, a process that dies halfway through, a budget that runs out, and the moment a human should decide instead of the code. Each has its own mechanism, test and reproducible demo. Then it measures how much each mechanism is worth, and where the judge is still weak.

![chaos scenario timeline](docs/img/timeline-chaos.svg)

<sub>The `chaos` scenario: a timeout is retried inside the worker, sloppy work is rejected by rules, an off topic answer by the reviewer, and a missing subtask triggers a replan. Every bar is a real span from the trace.</sub>

```bash
git clone https://github.com/2kLira/foreman && cd foreman
pip install -e ".[dev]"
foreman demo chaos          # streams live, no API key needed
```

## How it works

```mermaid
flowchart TD
    S([start]) --> P[Planner]
    P -- "Send, one per subtask" --> W[Workers in parallel]
    C[(Corpus)] -. "retrieved context" .-> W
    W --> J{Judge}
    J -- "accept" --> Y[Synthesizer] --> E([end])
    J -- "revise: only rejected subtasks, with feedback" --> W
    J -- "replan: the plan missed something" --> P
    J -- "escalate: rounds exhausted" --> H[[Human review]]
    H -- "retry with a note" --> W
    H -- "accept partial" --> Y
    W -. "timeout or 429: backoff inside the worker" .-> W
```

The planner returns a typed `Plan` and LangGraph's `Send` API gives each subtask its own worker in the same superstep. Each worker retrieves the most relevant documents (TF-IDF over the corpus) and must cite them with verbatim quotes. Parallel writes merge through a reducer, and the judge runs once all workers return.

The judge is four layers, cheapest first, and the first failure decides:

| layer | catches | cost |
|---|---|---|
| rules | placeholders, missing key points or sources, low confidence | free |
| grounding | citations to documents that do not exist, quotes that are not in the document | free |
| reviewer | answers to the wrong question, vague answers | one model call |
| audit | narrow passes, re-checked against the subtask's instructions | one call, only near the threshold |

Then it checks the plan as a whole for anything nobody was assigned. Every superstep is checkpointed, so a crashed run resumes without redoing finished work, and when the automatic rounds run out the graph can pause on `interrupt()` for a person.

## Scenarios

Same question, same three subtasks, one injected failure each. All run offline and deterministically.

| scenario | what goes wrong | how the pipeline reacts | outcome |
|---|---|---|---|
| `happy_path` | nothing | 3 workers in parallel, one judge pass | accept, 1 round |
| `transient_retry` | s2 times out twice | exponential backoff inside the worker; the judge never notices | accept, 1 round |
| `judge_rejects` | s2 hands in a placeholder | rules reject it with no model call, only s2 reruns | accept, 2 rounds |
| `off_topic` | s3 answers a different question | real citation, wrong argument; caught by the reviewer | accept, 2 rounds |
| `hallucinated_citation` | s2 quotes a sentence that is not in its source | grounding rejects it before any reviewer is asked | accept, 2 rounds |
| `replan` | the plan skipped compliance | back to the planner, which appends s4; only s4 runs | accept, 4 subtasks |
| `degraded` | s2's dependency is down for good | 3 rounds × 3 attempts, then stops | partial answer that names the gap |
| `crash_resume` | process killed while s3 runs | resume from checkpoint, s1 and s2 restored | accept, 1 extra call |
| `human_review` | same outage as `degraded` | pauses and asks; reviewer grants a round | accept in round 4 |
| `over_budget` | `chaos`, capped at 8 model calls | no repair round once the budget is spent | partial, reason stated |
| `chaos` | four of the above at once | each routed to its own mechanism | accept, 2 rounds |

```bash
foreman demo                         # summary of every scenario
foreman demo hallucinated_citation   # one scenario, streamed live, with token usage
foreman demo human_review -i         # you are the human reviewer
foreman demo chaos --otel            # also emit OpenTelemetry spans
```

[docs/scenarios.md](docs/scenarios.md) has a timeline, the full trace, token usage and the final answer for every scenario, generated from real runs so it cannot drift from the code.

## What each layer is worth

`foreman bench` runs the pipeline 6,000 times against a model that misbehaves at random, from 0% to 50% of calls: timeouts, sloppy answers, off topic answers and fabricated citations. Five configurations add one mechanism at a time.

![silently wrong answers by configuration](docs/img/bench-wrong.svg)

| at 30% faults | correct | silently wrong | model calls per run |
|---|---|---|---|
| naive single pass | 37% | 42% | 5.0 |
| judge loop (rules + reviewer) | 72% | 28% | 10.3 |
| + audit | 74% | 25% | 10.5 |
| + audit + grounding (default) | **96%** | **0%** | 11.0 |

The first version of this benchmark exposed a flaw in my own judge: off topic answers that share a keyword with the subtask title slipped through as narrow passes. The audit layer targets exactly that score band. Adding fabricated citations to the fault mix then showed a much bigger hole, one no reviewer prompt fixes, because the prose is fine and only the quote is false. Checking quotes against the source closes it for free. Details in [docs/benchmark.md](docs/benchmark.md).

## Where the judge is still weak

A benchmark only contains the failures its author thought to inject, so `foreman calibrate` measures the same judge against [26 answers written by hand](src/foreman/data/judge_eval.jsonl), labelled good or bad, across six failure families. It sweeps the pass threshold and compares audit policies, the way you would evaluate any classifier.

![judge calibration](docs/img/calibration.svg)

The free layers catch every sloppy and fabricated answer. The offline reviewers, which are keyword matchers, do much worse on realistic text: they reject 40% of good answers that do not repeat the subtask's words, accept answers that parrot the title, and cannot see vague answers or answers that contradict their own source at all. [docs/calibration.md](docs/calibration.md) has the breakdown. The scripted reviewers exist to exercise the routing; the harness is what transfers. `foreman calibrate --provider anthropic` produces the same tables for the live judge, which is how its threshold and audit policy should be chosen.

## Built like production code

**Bounded and proven.** `worst_case_calls(cfg)` is known before a run starts (96 with the defaults), and Hypothesis checks every generated run against it. `max_model_calls` and `max_cost_usd` are hard budgets: once spent, no new round starts and the reason ships with the answer.

**Provider friendly.** `max_concurrency` caps simultaneous model calls across workers and reviews with one semaphore. A 429's `Retry-After` overrides the computed backoff when it is longer. The SDK's own retries are off so every attempt is visible in the trace.

**Durable and stoppable.** Runs are checkpointed (in memory or SQLite). `Execution.cancel()` is cooperative: calls in flight finish, backoff waits wake immediately, nothing new starts, and the answer ships with what was verified.

**Observable.** Every model call, wait and review is a span with real start and end times. The CLI streams them, the timelines draw them, and `OTelSink` exports them to anything that speaks OpenTelemetry. A meter tracks calls, tokens, latency and cost per role.

**Honest.** The synthesizer only ever sees accepted work. When the pipeline stops early it says what is missing and why, and never fills the gap with a guess.

The reasoning behind these, including alternatives I rejected, is in [docs/decisions.md](docs/decisions.md). Internals are in [docs/architecture.md](docs/architecture.md).

## As a service

```bash
pip install -e ".[server]" && foreman serve        # or: docker build -t foreman . && docker run -p 8000:8000 foreman
open "http://localhost:8000/?scenario=human_review"
```

```text
POST /runs                    {"scenario": "chaos"} or {"task": "...", "human_review": true}
GET  /runs/{id}               status, verdict, answer, pending question, usage per role
GET  /runs/{id}/events        SSE: replay from ?after=n, then live, ends with a status event
POST /runs/{id}/decision      {"action": "retry" | "accept_partial", "note": "..."}
POST /runs/{id}/cancel        stop cooperatively, ship what is verified
```

Runs execute on background threads and stream their trace over Server-Sent Events. A paused human review is plain HTTP. A small viewer at `/` drives the same API, and OpenAPI docs are at `/docs`. CI builds the Docker image and smoke tests the API inside it.

<img src="docs/img/viewer.png" width="560" alt="live viewer">

## Live runs

The offline `ScriptedLLM` drives demos, tests, the benchmark and calibration. The same graph runs against Anthropic models through `AnthropicLLM`, with structured output for every role and real token usage.

```bash
pip install -e ".[anthropic,durable]"
export ANTHROPIC_API_KEY=...
foreman calibrate --provider anthropic --out docs/calibration-live.md    # measure the live judge first
foreman run "Should our 5 person agency move from Notion to Linear?" --human --db runs.sqlite
foreman run --resume --thread <id printed at start> --db runs.sqlite       # after a crash
```

Any other provider means implementing the six methods of the `LLM` protocol in [src/foreman/llm.py](src/foreman/llm.py). Any other corpus is a folder of markdown files: `Corpus.from_dir(path)`.

## Layout

```text
src/foreman/
  graph.py                nodes, routing, budgets, cancellation, the compiled graph
  judging.py              the layered judge as one pure function, shared with calibration
  corpus.py               retrieval and citation verification
  runner.py               streaming execution, crash resume, human decisions
  state.py, models.py     typed state, reducers, trace spans, Pydantic contracts
  rules.py                deterministic checks
  llm.py, prompts.py      provider protocol, usage meter, prompts
  providers/              offline (scripted, random faults) and Anthropic
  scenarios.py            the eleven reproducible scenarios
  bench.py, calibrate.py  fault injection benchmark, judge calibration
  telemetry.py            OpenTelemetry export
  server.py, viewer.html  HTTP API with SSE and the live viewer
  corpus/, data/          demo documents, labelled judge answers
tests/                    example, property, API and production tests
docs/                     architecture, decisions, scenarios, benchmark, calibration
```

## Tests

```bash
pytest
```

Example tests pin each scenario. Property tests (Hypothesis) state what must hold for any fault script and configuration: the run terminates with an answer, calls stay within `worst_case_calls`, accepted work is never dispatched again, the synthesizer only sees accepted work, every gap is named, no round starts after a budget is spent, and with every judge layer on no bad answer ships. API tests cover the HTTP flow. Production tests cover the concurrency cap, Retry-After, cancellation, calibration and OpenTelemetry export.

The package passes `mypy --strict`. CI runs ruff, the format check, mypy, the tests and every scenario on Python 3.10, 3.12 and 3.13, then builds the Docker image and smoke tests it.

## Limitations

The offline reviewers are keyword matchers, and [docs/calibration.md](docs/calibration.md) shows exactly what that costs. Retrieval is TF-IDF, fine for a few dozen documents and not meant for thousands. Simulated token counts are estimates and prices default to placeholders (`FOREMAN_PRICE_IN`, `FOREMAN_PRICE_OUT`). Live mode is tested up to the API boundary; CI never calls a paid model. The service keeps its run index in memory, so it is one process; the checkpointer is already pluggable for a shared store.

## Author

Guillermo Lira Sánchez. Computer science at Tecnológico de Monterrey, Apple Developer Academy Naples. [github.com/2kLira](https://github.com/2kLira)

MIT licensed.
