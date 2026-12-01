# foreman

[![ci](https://github.com/2kLira/foreman/actions/workflows/ci.yml/badge.svg)](https://github.com/2kLira/foreman/actions/workflows/ci.yml)
![python](https://img.shields.io/badge/python-3.10%2B-black)
![langgraph](https://img.shields.io/badge/LangGraph-1.x-black)

A multi agent pipeline built on LangGraph. A **planner** splits a task into subtasks, **workers** solve them in parallel with retry, a **judge** decides what is good enough, and a **synthesizer** writes the final answer from accepted work only.

The interesting part is not the happy path. It is what the system does when a model times out, hands in lazy work, answers the wrong question, or when the plan itself was wrong from the start. Each of those has its own mechanism, its own test, and its own reproducible demo.

```bash
git clone https://github.com/2kLira/foreman && cd foreman
pip install -e ".[dev]"
foreman demo chaos        # no API key needed
```

## How it works

```mermaid
flowchart TD
    S([start]) --> P[Planner]
    P -- "Send × N" --> W1[Worker s1]
    P -- "Send × N" --> W2[Worker s2]
    P -- "Send × N" --> W3[Worker s3]
    W1 --> J{Judge}
    W2 --> J
    W3 --> J
    J -- "accept / give_up" --> Y[Synthesizer] --> E([end])
    J -- "revise: resend only rejected subtasks + feedback" --> W2
    J -- "replan: plan missed something" --> P
    W2 -. "transient error: backoff and retry inside the worker" .-> W2
```

The planner returns a typed `Plan`. LangGraph's `Send` API fans it out so every subtask gets its own worker running concurrently in the same superstep. Workers write into a shared dict through a merge reducer, which is what makes parallel writes safe. The judge runs once, after all workers return.

The judge has two layers. First come deterministic rules (length, placeholders, number of key points, sources, confidence floor). They are free, explainable, and when they fail the violations go straight back to the worker as feedback. Only answers that pass the rules reach the second layer, an LLM review that scores relevance and specificity. Then the judge looks at the plan as a whole and asks whether anything decision relevant was never assigned.

From there it routes. Everything accepted goes to the synthesizer. Rejected subtasks are resent to fresh workers with feedback, and accepted work is never recomputed. A gap in the plan sends control back to the planner, which appends subtasks without touching existing ones. After `max_rounds` the pipeline stops and ships a partial answer that names what it could not verify.

## What it does in each scenario

Every scenario runs the same task with the same three subtasks. Only the injected failure changes, so traces are easy to compare. All of them are deterministic and run offline.

| scenario | what goes wrong | how the pipeline reacts | outcome |
|---|---|---|---|
| `happy_path` | nothing | 3 workers in parallel, one judge pass | accept, 1 round |
| `transient_retry` | s2 times out twice | worker retries with exponential backoff; judge never notices | accept, 1 round, s2 took 3 attempts |
| `judge_rejects` | s2 returns a placeholder with no sources | rules reject it with no model call, violations become feedback, only s2 reruns | accept, 2 rounds |
| `off_topic` | s3 answers confidently about something else | passes every rule, caught by the LLM review layer | accept, 2 rounds |
| `replan` | every answer is fine but the plan skipped compliance | judge sends control back to the planner, which adds s4; only s4 runs | accept, plan grows to 4 |
| `degraded` | s2's dependency is down for good | 3 rounds × 3 attempts, then `give_up` | partial answer that names the gap |
| `chaos` | all of the above at once | each failure routed to its own mechanism | accept, 2 rounds, 4 subtasks |

```bash
foreman demo                 # summary table of all scenarios
foreman demo degraded        # one scenario with its full trace
foreman demo --all           # every trace
```

Full traces with commentary are in [docs/scenarios.md](docs/scenarios.md). That file is generated from real runs by [scripts/gen_scenario_docs.py](scripts/gen_scenario_docs.py), so it cannot drift from the code.

A trimmed trace from `chaos`, to give an idea:

```text
   ms  node     event   sub detail
    3  planner  plan        s1:Cost comparison, s2:Migration effort, s3:Operational risk
    5  worker   retry   s1  attempt 1 failed (upstream timeout after 30s); backoff 50ms
   55  worker   done    s1  attempt 2, confidence 0.82
   57  judge    reject  s2  [rules] Fix before resubmitting: no sources cited; ...
   57  judge    reject  s3  [llm] score 0.35. Answer does not address 'Operational risk'.
   57  judge    gap         plan misses: compliance and data residency
   57  planner  replan      s4:Compliance and data residency
   59  worker   start   s2  round 2, with judge feedback
   60  judge    verdict     accept after round 2
```

## Design decisions worth reading

Two kinds of retry, on purpose. A timeout is an infrastructure problem and gets retried inside the worker with backoff. A bad answer is a quality problem and goes through the judge with feedback. Mixing them would make every rate limit cost a full review round, and it would hide flaky infrastructure behind "the model needed another try".

Workers never crash the graph. Coordinator nodes (planner, judge, synthesizer) use LangGraph's `RetryPolicy` and fail loudly if they cannot recover, because without them there is no run. Workers catch their own errors and return a `failed` result, so one broken subtask degrades the answer instead of killing it.

Rules before models. Most bad outputs are obviously bad. Catching them with code is cheaper, faster, testable, and produces feedback a worker can act on.

Bounded by construction. Rounds, attempts and plan size all have hard caps, so worst case cost is known before the run starts.

Honest failure. When the pipeline gives up, the synthesizer only uses accepted results and states the gaps. It never fills them in.

The longer reasoning, including alternatives I rejected, is in [docs/decisions.md](docs/decisions.md). Internals (state schema, reducers, routing, cost bounds) are in [docs/architecture.md](docs/architecture.md).

## Running it against a real model

The offline `ScriptedLLM` is for demos and tests. For a live run the same graph uses `AnthropicLLM`, which wraps `langchain-anthropic` with structured output for every role.

```bash
pip install -e ".[anthropic]"
export ANTHROPIC_API_KEY=...
foreman run "Should our 5 person agency move from Notion to Linear for client projects?"
```

Swapping providers means implementing the five methods of the `LLM` protocol in [src/foreman/llm.py](src/foreman/llm.py) (`plan`, `work`, `review`, `coverage`, `synthesize`). The graph does not know or care which vendor is behind it.

## Layout

```text
src/foreman/
  graph.py       nodes, routing, the compiled LangGraph
  state.py       shared state, reducers, trace events
  models.py      Pydantic contracts for every LLM call
  rules.py       deterministic judge checks
  llm.py         LLM protocol, offline ScriptedLLM, live AnthropicLLM
  scenarios.py   the seven reproducible scenarios
  cli.py         foreman demo / run / graph
tests/           22 tests, one or more per scenario plus edge cases
docs/            architecture, decisions, generated scenario traces
```

## Tests

```bash
pytest
```

The tests assert on behaviour, not wording: which workers ran and how many times, which judge layer rejected what, how the plan changed, and whether accepted work was preserved. There are also edge cases outside the scenarios, such as a planner that reuses an existing subtask id (it gets renumbered instead of overwriting work) and a worker that throws an unexpected exception (the run degrades instead of crashing). CI runs lint, tests and every scenario on Python 3.10, 3.12 and 3.13.

## Limitations and next steps

The offline judge measures relevance with keyword overlap, which is enough to exercise the routing but is not a real semantic check; the live judge uses a model. There is no checkpointer yet, so a long live run cannot resume after a crash. Adding LangGraph's `SqliteSaver` is the next step, followed by per node token accounting and a human in the loop interrupt before `give_up`.

## Author

Guillermo Lira Sánchez. Computer science at Tecnológico de Monterrey, Apple Developer Academy Naples. [github.com/2kLira](https://github.com/2kLira)

MIT licensed.
