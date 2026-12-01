# foreman

[![ci](https://github.com/2kLira/foreman/actions/workflows/ci.yml/badge.svg)](https://github.com/2kLira/foreman/actions/workflows/ci.yml)
![python](https://img.shields.io/badge/python-3.10%2B-black)
![langgraph](https://img.shields.io/badge/LangGraph-1.x-black)
![tests](https://img.shields.io/badge/tests-34%20passing-black)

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

The judge works in two layers. Deterministic rules go first (length, placeholders, key points, sources, a confidence floor). They cost nothing, and their violations go straight back to the worker as feedback. Answers that pass the rules get an LLM review for relevance and specificity, run concurrently across subtasks. Then the judge checks the plan as a whole for anything decision relevant that nobody was assigned.

Every superstep is checkpointed. If the process dies, a new one resumes the same thread, and workers that had already finished are restored instead of called again. When the automatic rounds run out, the graph can pause on an `interrupt()` and wait for a person instead of giving up.

## Scenarios

Same task, same three subtasks, one injected failure each. All run offline and deterministically.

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
| `chaos` | four of the above at once | each routed to its own mechanism | accept, 2 rounds |

```bash
foreman demo                     # summary table of every scenario
foreman demo crash_resume        # one scenario, streamed live, with token usage
foreman demo human_review -i     # you are the human reviewer
foreman timeline degraded -o t.svg
```

[docs/scenarios.md](docs/scenarios.md) has a timeline, the full trace, token usage and the final answer for every scenario. It is generated from real runs by [scripts/gen_scenario_docs.py](scripts/gen_scenario_docs.py), so it cannot drift from the code.

## Does the judge actually help?

Scenarios show that each mechanism works. The benchmark shows what each one is worth. `foreman bench` runs the pipeline 4,800 times with a model that misbehaves at random, at rates from 0% to 50% per call, under four configurations.

![correct answers by configuration](docs/img/bench-correct.svg)

At a 30% fault rate the full pipeline returns a correct, complete answer 88% of the time, against 37% for a single naive pass. The judge's other job matters as much. Without it, 38 to 46% of answers at that fault rate quietly include garbage; with it, that falls to 8 to 11%, and the difference is either fixed by the loop or reported as an honest gap. Every one of the remaining silent failures traces back to a single known weakness of the offline keyword judge, which [docs/benchmark.md](docs/benchmark.md) breaks down along with cost per configuration.

## Design decisions

**Two kinds of retry.** A timeout is an infrastructure problem and gets retried inside the worker. A bad answer is a quality problem and goes through the judge with feedback. Mixed together, every rate limit would cost a full review round.

**Workers never crash the run.** Coordinator nodes use LangGraph's `RetryPolicy` and fail loudly, because without them there is no run. Workers handle their own errors and return a `failed` result, so one broken subtask degrades the answer instead of killing it.

**Rules before models.** Most bad outputs are obviously bad. Catching them with code is cheaper, testable, and produces feedback a worker can act on.

**Accepted work is final, and the synthesizer only sees accepted work.** Re-reviewing with a stochastic judge can flip a pass into a fail for no reason, and unreviewed text must never reach the answer.

**Bounded by construction.** Rounds, attempts and plan size are capped, so the worst case cost is known before the run starts (78 model calls with the defaults). The meter tracks calls, tokens, latency and cost per role.

**Honest failure.** When the pipeline stops, it says what is missing. It never fills the gap with a guess.

The reasoning behind each, including alternatives I rejected, is in [docs/decisions.md](docs/decisions.md). Internals are in [docs/architecture.md](docs/architecture.md).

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
  scenarios.py          the nine reproducible scenarios
  bench.py              fault injection benchmark and charts
  timeline.py           SVG timelines from traces
tests/                  34 tests
docs/                   architecture, decisions, scenarios, benchmark
```

## Tests

```bash
pytest
```

The tests assert on behaviour rather than wording: which workers ran and how often, which judge layer rejected what, how the plan changed, that accepted work survives, that a resumed run makes exactly one extra call, that checkpoints survive on disk across checkpointer instances, that the synthesizer never sees unaccepted work, and that random fault runs are reproducible. CI runs lint, tests and every scenario on Python 3.10, 3.12 and 3.13.

## Limitations

The offline judge scores relevance by keyword overlap. That is enough to exercise the routing, and the benchmark shows exactly where it gets fooled; the live judge uses a model. Simulated token counts are estimates (about 4 characters per token) and prices default to placeholders you set with `FOREMAN_PRICE_IN` and `FOREMAN_PRICE_OUT`. Live mode is tested up to the API boundary; CI never calls a paid model.

## Author

Guillermo Lira Sánchez. Computer science at Tecnológico de Monterrey, Apple Developer Academy Naples. [github.com/2kLira](https://github.com/2kLira)

MIT licensed.
