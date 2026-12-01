# foreman

[![ci](https://github.com/2kLira/foreman/actions/workflows/ci.yml/badge.svg)](https://github.com/2kLira/foreman/actions/workflows/ci.yml)
![python](https://img.shields.io/badge/python-3.10%2B-black)
![langgraph](https://img.shields.io/badge/LangGraph-1.x-black)
![tests](https://img.shields.io/badge/tests-52%20%2B%201.4k%20generated-black)
![mypy](https://img.shields.io/badge/mypy-strict-black)

A multi agent pipeline on LangGraph that is built to fail well. A **planner** splits a task, **workers** solve the pieces in parallel, a **judge** decides what is good enough, and a **synthesizer** answers using accepted work only.

The happy path is the easy part. This repo is about the rest: a model that times out, a worker that hands in lazy work, an answer that is confident and about the wrong thing, a plan that forgot something, a process that dies halfway through, and the moment where a human should decide instead of the code. Each case has its own mechanism, its own test and its own reproducible demo.

![chaos scenario timeline](docs/img/timeline-chaos.svg)

<sub>The `chaos` scenario: four things go wrong in one run. A timeout is retried inside the worker, sloppy work is rejected by rules, an off topic answer by the LLM judge, and a missing subtask triggers a replan. Every bar is a real span from the trace.</sub>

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
    W --> J{Judge}
    J -- "accept" --> Y[Synthesizer] --> E([end])
    J -- "revise: only rejected subtasks, with feedback" --> W
    J -- "replan: the plan missed something" --> P
    J -- "escalate: rounds exhausted" --> H[[Human review]]
    H -- "retry with a note" --> W
    H -- "accept partial" --> Y
    W -. "timeout: backoff and retry inside the worker" .-> W
```

The planner returns a typed `Plan` and LangGraph's `Send` API gives each subtask its own worker in the same superstep, so they run concurrently. Workers write into a dict through a merge reducer, which is what makes parallel writes safe, and the judge runs once after all of them return.

The judge works in two layers. Deterministic rules go first (length, placeholders, key points, sources, a confidence floor). They cost nothing, and their violations go straight back to the worker as feedback. Answers that pass the rules get an LLM review for relevance and specificity, run concurrently across subtasks, and answers that only just pass get a stricter audit. Then the judge checks the plan as a whole for anything decision relevant that nobody was assigned.

Every superstep is checkpointed. If the process dies, a new one resumes the same thread, and workers that had already finished are restored instead of called again. When the automatic rounds run out, the graph can pause on an `interrupt()` and wait for a person instead of giving up.

## Scenarios

Same task, same three subtasks, one injected failure each (ten scenarios). All run offline and deterministically.

| scenario | what goes wrong | how the pipeline reacts | outcome |
|---|---|---|---|
| `happy_path` | nothing | 3 workers in parallel, one judge pass | accept, 1 round |
| `transient_retry` | s2 times out twice | exponential backoff inside the worker; the judge never notices | accept, 1 round |
| `judge_rejects` | s2 hands in a placeholder | rules reject it with no model call, only s2 reruns | accept, 2 rounds |
| `off_topic` | s3 answers a different question | passes every rule, caught by the LLM review | accept, 2 rounds |
| `replan` | the plan skipped compliance | back to the planner, which appends s4; only s4 runs | accept, 4 subtasks |
| `degraded` | s2's dependency is down for good | 3 rounds × 3 attempts, then stops | partial answer that names the gap |
| `crash_resume` | process killed while s3 runs | resume from checkpoint, s1 and s2 restored | accept, 1 extra call |
| `human_review` | same outage as `degraded` | pauses and asks; reviewer grants a round | accept in round 4 |
| `over_budget` | `chaos`, capped at 8 model calls | no repair round once the budget is spent | partial, reason stated |
| `chaos` | four of the above at once | each routed to its own mechanism | accept, 2 rounds |

```bash
foreman demo                     # summary table of every scenario
foreman demo crash_resume        # one scenario, streamed live, with token usage
foreman demo human_review -i     # you are the human reviewer
foreman timeline degraded -o t.svg
```

[docs/scenarios.md](docs/scenarios.md) has a timeline, the full trace, token usage and the final answer for every scenario. It is generated from real runs by [scripts/gen_scenario_docs.py](scripts/gen_scenario_docs.py), so it cannot drift from the code.

## Measured, then fixed

Scenarios show that each mechanism works. The benchmark shows what each one is worth. `foreman bench` runs the pipeline 6,000 times against a model that misbehaves at random, from 0% to 50% of calls, under five configurations.

The first version of this benchmark exposed a flaw in my own judge. Without a judge, 38 to 46% of answers at a 30% fault rate quietly include garbage. The judge loop cut that to 11%, but not to zero, and every remaining case had the same cause: an off topic answer that mentions "maintenance cost" scored 0.75 for the subtask "Cost comparison", a narrow pass just above the 0.7 bar.

So I added an audit layer aimed at exactly that band. Answers that pass by less than `audit_margin` get a stricter second review that checks the answer against the subtask's instructions instead of its title. Confident passes skip it.

![silently wrong answers by configuration](docs/img/bench-wrong.svg)

| at 30% faults | correct | silently wrong | model calls per run |
|---|---|---|---|
| naive single pass | 37% | 38% | 5.0 |
| judge loop | 88% | 11% | 10.8 |
| judge loop + audit (default) | **98%** | **0%** | 11.1 |

The audit removes silent failures at every fault rate tested for about 0.3 extra calls per run, because it only fires on narrow passes. A property test now asserts that no bad answer ever ships with judge and audit on, over hundreds of generated fault combinations. Full tables and the correct answer chart are in [docs/benchmark.md](docs/benchmark.md).

## Design decisions

**Two kinds of retry.** A timeout is an infrastructure problem and gets retried inside the worker. A bad answer is a quality problem and goes through the judge with feedback. Mixed together, every rate limit would cost a full review round.

**Workers never crash the run.** Coordinator nodes use LangGraph's `RetryPolicy` and fail loudly, because without them there is no run. Workers handle their own errors and return a `failed` result, so one broken subtask degrades the answer instead of killing it.

**Rules before models.** Most bad outputs are obviously bad. Catching them with code is cheaper, testable, and produces feedback a worker can act on.

**Accepted work is final, and the synthesizer only sees accepted work.** Re-reviewing with a stochastic judge can flip a pass into a fail for no reason, and unreviewed text must never reach the answer.

**Bounded by construction, and proven.** Rounds, attempts and plan size are capped, so `worst_case_calls(cfg)` is known before the run starts (96 with the defaults). Hypothesis generates hundreds of fault and config combinations per test run and checks every one against that bound. On top of that, `max_model_calls` and `max_cost_usd` are hard budgets: once spent, no new round starts and the reason ships with the answer.

**Honest failure.** When the pipeline stops, it says what is missing. It never fills the gap with a guess.

The reasoning behind each, including alternatives I rejected, is in [docs/decisions.md](docs/decisions.md). Internals are in [docs/architecture.md](docs/architecture.md).

## As a service

```bash
pip install -e ".[server]" && foreman serve        # or: docker build -t foreman . && docker run -p 8000:8000 foreman
open "http://localhost:8000/?scenario=human_review"
```

The FastAPI service starts runs on background threads, streams their trace over Server-Sent Events, and exposes a paused human review as plain HTTP: `GET /runs/{id}` returns the question, `POST /runs/{id}/decision` answers it and the run continues. A small viewer at `/` drives the same API. OpenAPI docs are at `/docs`.

```text
POST /runs                    {"scenario": "chaos"} or {"task": "...", "human_review": true}
GET  /runs/{id}               status, verdict, answer, pending question, usage per role
GET  /runs/{id}/events        SSE: replay, then live, ends with a status event
POST /runs/{id}/decision      {"action": "retry" | "accept_partial", "note": "..."}
```

<img src="docs/img/viewer.png" width="560" alt="live viewer">

CI builds the Docker image and smoke tests the API inside it.

## Live runs

The offline `ScriptedLLM` drives demos, tests and the benchmark. The same graph runs against Anthropic models through `AnthropicLLM`, which uses structured output for every role and reports real token usage.

```bash
pip install -e ".[anthropic,durable]"
export ANTHROPIC_API_KEY=...
foreman run "Should our 5 person agency move from Notion to Linear?" --human --db runs.sqlite
# killed halfway? pick it up again:
foreman run --resume --thread <id printed at start> --db runs.sqlite
```

Any other provider means implementing the five methods of the `LLM` protocol in [src/foreman/llm.py](src/foreman/llm.py). The graph does not know which vendor is behind it.

## Layout

```text
src/foreman/
  graph.py              nodes, routing, checkpointing, the compiled graph
  runner.py             streaming execution, crash resume, human decisions
  state.py              shared state, reducers, trace spans
  models.py             Pydantic contracts for every model call
  rules.py              deterministic judge checks
  llm.py                provider protocol and usage meter
  providers/scripted.py offline providers with injectable and random faults
  providers/anthropic.py live provider
  scenarios.py          the ten reproducible scenarios
  bench.py              fault injection benchmark and charts
  timeline.py           SVG timelines from traces
  server.py, viewer.html  HTTP API with SSE and the live viewer
tests/                  example tests, property tests, API tests
docs/                   architecture, decisions, scenarios, benchmark
```

## Tests

```bash
pytest
```

Three layers. Example tests pin each scenario's behaviour: which workers ran and how often, which judge layer rejected what, that a resumed run makes exactly one extra call, that checkpoints survive on disk. Property tests (Hypothesis) state what must hold for any fault script and any configuration: the run terminates with an answer, model calls stay within `worst_case_calls`, accepted work is never dispatched again, the synthesizer only sees accepted work, every gap is named in the answer, no round starts after a budget is spent, and with judge and audit on no bad answer ships. API tests cover the HTTP flow including human review over HTTP.

The whole package passes `mypy --strict`. CI runs ruff, the format check, mypy, the tests and every scenario on Python 3.10, 3.12 and 3.13, then builds the Docker image and smoke tests it.

## Limitations

The offline reviewers score relevance by keyword overlap. That is enough to exercise the routing and to reproduce a realistic judge failure, but it is not semantic understanding; the live judge and audit are models. Simulated token counts are estimates (about 4 characters per token) and prices default to placeholders you set with `FOREMAN_PRICE_IN` and `FOREMAN_PRICE_OUT`. Live mode is tested up to the API boundary; CI never calls a paid model. The service keeps its run index in memory, so it is one process; the checkpointer is already pluggable for a shared store.

## Author

Guillermo Lira Sánchez. Computer science at Tecnológico de Monterrey, Apple Developer Academy Naples. [github.com/2kLira](https://github.com/2kLira)

MIT licensed.
