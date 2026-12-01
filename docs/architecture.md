# Architecture

## The graph

```mermaid
%%{init: {"theme":"neutral","themeVariables":{"fontFamily":"Helvetica Neue, Helvetica, Arial, sans-serif","fontSize":"14px","lineColor":"#555555"},"flowchart":{"curve":"linear","nodeSpacing":40,"rankSpacing":48}}}%%
flowchart TD
    S[start] --> planner
    planner -. "Send per pending subtask" .-> worker
    worker --> judge
    judge -. "revise" .-> worker
    judge -. "replan" .-> planner
    judge -. "escalate" .-> human_review
    human_review -. "retry" .-> worker
    human_review -. "accept partial" .-> synthesizer
    judge -. "accept or give up" .-> synthesizer
    synthesizer --> E[end]
```

This is the shape LangGraph itself reports (`foreman graph` prints it), and
`test_graph_has_expected_topology` fails if an edge disappears.

There is a single `worker` node. Parallelism comes from conditional edges that return a list of
`Send("worker", payload)`, one per subtask. LangGraph schedules them in the same superstep and runs them
concurrently. Because `worker → judge` is a plain edge, the judge runs once, in the next superstep, after
every worker in the batch has finished. That is the fan in.

## State

```python
class PipelineState(TypedDict, total=False):
    task: str
    plan: list[Subtask]
    pending: list[str]                                      # ids the next dispatch runs
    feedback: dict[str, str]                                # judge notes per rejected subtask
    missing: list[str]                                      # aspects the plan forgot
    results: Annotated[dict[str, WorkerResult], merge_dicts]
    reviews: dict[str, Review]
    round: int
    verdict: Literal["accept", "revise", "replan", "escalate", "give_up"]
    final: str
    gaps: list[str]
    extra_rounds: int                                       # granted by a human
    trace: Annotated[list[Event], operator.add]
```

Only two keys have reducers, the two that parallel workers write to. `results` merges by key, so three
workers finishing in one superstep each add their own entry; a redone subtask replaces its old entry.
`trace` concatenates. Every other key has a single writer per step, so last write wins is correct and a
reducer would only hide bugs.

Workers get a small `WorkerInput` through their `Send` (task, subtask, feedback, round) instead of the full
state. They stay independent of each other and trivial to test.

Trace events are spans: a wall clock start and a duration. Model calls, backoff waits, reviews, planning
and synthesis all produce one. The timelines in the docs are drawn straight from them.

## Nodes

**planner.** First call: ask for a `Plan`. On replan: pass the existing subtasks and the missing aspects,
and only append. Duplicate ids from the model are renumbered and the plan is capped at `max_subtasks`.
After a replan, pending work is the rejected subtasks plus the new ones, so both run in the same round.

**worker.** Retrieves the `retrieval_k` most relevant corpus documents (TF-IDF over title and instructions)
and calls `llm.work` with them as context, under the shared concurrency semaphore. `TransientLLMError` is retried in place with exponential backoff up to
`worker_max_attempts`; a provider's `retry_after` hint wins when it is longer. The wait is `stop.wait(delay)`,
so a cancel wakes it immediately. Any other exception (schema errors, bad JSON) becomes a `failed` result without a
blind retry; the judge decides what happens next.

**judge.** For every subtask not yet accepted, in parallel: a failed worker is rejected; otherwise
`judging.judge_output` runs the layers. The rules run first; then, when a corpus is configured, every citation
is verified (the source must exist and the normalised quote must appear in it); only then does the LLM score
it against `pass_score`. A score inside
`[pass_score, pass_score + audit_margin)` triggers `llm.audit`, a stricter reviewer that checks the answer
against the subtask's instructions, and the lower of the two scores wins. Then, if rounds remain, a coverage
check looks for missing aspects. The verdict is the first that applies: all accepted and nothing missing →
`accept`; budget spent → `give_up` with a `stop_reason`; out of rounds → `escalate` (with `human_review`)
or `give_up`; something missing → `replan`; otherwise `revise`.

**human_review.** Calls `interrupt()` with the question, the gaps and the judge's reasons. The run is parked
in the checkpointer until someone resumes it with a `HumanDecision`. `retry` grants one more round and
appends the reviewer's note to the feedback; `accept_partial` goes to the synthesizer. LangGraph re-runs an
interrupted node from the top on resume, which is why this is its own node with no side effects instead of
a branch inside the judge: putting it in the judge would repeat every review call.

**synthesizer.** Receives only results the judge accepted and writes the answer, listing gaps if any.

## Execution, checkpoints and resume

`foreman.runner.Execution` wraps the compiled graph with a checkpointer and a thread id and streams updates
(`stream_mode="updates"`) so callers see events as they happen. It handles interrupts by calling a `decide`
callback, or stops and exposes `ex.interrupt` when there is none, so a web app could ask the human
asynchronously and call `ex.answer(decision)` later.

LangGraph checkpoints after every superstep and also stores the writes of tasks that finished inside a
superstep that later failed. That is what `crash_resume` demonstrates: s1 and s2 finish, the process dies
during s3, and `resume()` on a new `Execution` restores s1 and s2 and only calls s3 again.
`make_checkpointer(path)` gives a SQLite saver for real restarts. Checkpointed types are allowlisted
explicitly for LangGraph's msgpack serializer.

The crash is simulated with an exception deriving from `BaseException`. Application code catches
`Exception`, so it cannot swallow it, which is the property of a real kill that matters here.

## Error handling, by layer

| failure | where it is handled | mechanism |
|---|---|---|
| worker timeout or rate limit | inside the worker | exponential backoff, `worker_max_attempts` |
| worker unexpected exception | inside the worker | `failed` result, never crashes the run |
| bad answer | judge, rules layer | violations returned as feedback |
| plausible but wrong answer | judge, LLM layer | score below `pass_score`, feedback returned |
| incomplete plan | judge coverage check → planner | append only replan |
| coordinator transient error | LangGraph `RetryPolicy` | retries, then the run fails loudly |
| process dies | checkpointer | `Execution.resume()`, finished work restored |
| fabricated or misattributed citation | judge, grounding layer | quote checked against the source text |
| narrow pass by a lenient reviewer | judge, audit layer | stricter second review against the instructions |
| provider rate limit | worker | `retry_after` overrides backoff; `max_concurrency` caps fan out |
| caller cancels | worker and judge | cooperative stop, `stop_reason: cancelled` |
| budget spent | judge | `give_up` with `stop_reason`, no new round |
| nothing converges | judge → human or synthesizer | `escalate` to a person, or `give_up` with named gaps |

## Cost bounds and metering

With R = `max_rounds`, K = `max_subtasks` and A = `worker_max_attempts`:

```
worker calls      ≤ R · K · A
judge reviews     ≤ R · K
audits            ≤ R · K      (0 when audit_margin is 0)
coverage checks   ≤ R − 1
planner calls     ≤ R
synthesizer       = 1
```

`worst_case_calls(cfg)` computes it: 96 with the defaults, plus one round's worth for every retry a human
grants. It is not just documentation; `tests/test_properties.py` checks every generated run against it.

Budgets sit on top of the bound. `max_model_calls` and `max_cost_usd` are checked by the judge between
rounds, against the provider's meter. A round in flight always finishes, so no call is cut off halfway;
once the budget is spent no new round starts and the final synthesis is the only call past the limit. Each
provider owns a thread safe `Meter` that records calls, failures, input and output tokens and latency per
role. The live provider reads real usage from the API response (`include_raw=True` on structured output);
the offline provider estimates it from the actual prompt templates.

## Judge as a classifier

`judging.judge_output` is a pure function of the provider, the config, the subtask and the answer, so the
calibration harness evaluates exactly the code the graph runs. `foreman calibrate` scores a labelled set
with both reviewers, then replays the decision at every threshold and audit policy and reports false accepts
and false rejects per failure family.

## Telemetry

Trace events are spans already: a node, a kind, a subtask, a start and a duration. `telemetry.OTelSink` is an
`on_event` callback that turns each into an OpenTelemetry span under a root run span with the original
timestamps, marks failures with an error status, and puts the verdict and gaps on the root.

## HTTP service

`foreman.server` wraps `Execution` in FastAPI. Each run gets its own provider (so its own meter and budget),
its own thread id in the checkpointer, and a background thread. Events are pushed into a per run list
guarded by a `threading.Condition`; the SSE endpoint replays from `?after=n` and then waits on the condition
for new events, sending keepalives while idle and a final `status` event when the run finishes or pauses.
A paused run is answered with `POST /runs/{id}/decision`, which resumes it on a new thread. A decision for
a run that is not paused is a 409, not a silent no-op. `POST /runs/{id}/cancel` sets the run's stop event; a
paused run is resolved as a partial answer.

## Testing strategy

`ScriptedLLM` replaces the model with a per subtask script (`ok`, `timeout`, `sloppy`, `off_topic`, `crash`)
and a queue of coverage gaps; `RandomFaultLLM` draws faults from a seeded RNG per (subtask, call) so runs
are reproducible regardless of thread interleaving. Everything else, including concurrency, reducers,
routing, retries, checkpoints and interrupts, is the production code path. Tests assert on traces, call
counts and final state, never on generated wording.

Example tests pin the scenarios. Property tests generate fault scripts, plan gaps and configurations with
Hypothesis and assert invariants: termination, the call bound, accepted work never redone, the synthesizer
only seeing accepted work, gaps always named, budgets respected, and no bad answer shipping when judge and
audit are on. API tests drive the service through FastAPI's test client. The package is `mypy --strict`
clean.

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
  style.py                the shared visual system for every figure
  timeline.py, diagram.py timelines and the pipeline figure
  telemetry.py            OpenTelemetry export
  server.py, viewer.html  HTTP API with SSE and the live viewer
  corpus/, data/          demo documents, labelled judge answers
tests/                    example, property, API and production tests
docs/                     architecture, decisions, scenarios, benchmark, calibration
```
