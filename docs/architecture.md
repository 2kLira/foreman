# Architecture

## The graph

```mermaid
flowchart TD
    S([__start__]) --> planner
    planner -. "Send per pending subtask" .-> worker
    worker --> judge
    judge -. "revise: Send per rejected subtask" .-> worker
    judge -. replan .-> planner
    judge -. "accept / give_up" .-> synthesizer
    synthesizer --> E([__end__])
```

This is the shape LangGraph itself reports. You can print it with `foreman graph`, and `tests/test_rules_and_graph.py::test_graph_has_expected_topology` fails if an edge disappears.

There is a single `worker` node. Parallelism comes from the planner's conditional edge returning a list of `Send("worker", payload)` objects, one per subtask. LangGraph schedules all of them in the same superstep and runs them concurrently. Because `worker → judge` is a normal edge, the judge is triggered once, in the next superstep, after every worker in the batch has finished. That is the fan in.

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
    verdict: Literal["accept", "revise", "replan", "give_up"]
    final: str
    gaps: list[str]
    trace: Annotated[list[Event], operator.add]
```

Only two keys have reducers, and they are exactly the two that workers write to. `results` uses `merge_dicts`, so three workers finishing in the same superstep each add their own key instead of overwriting the others; when a subtask is redone, the new result replaces the old one under the same key. `trace` uses list concatenation so every node can append events. Every other key is written by a single node per step, so last write wins is correct and a reducer would only hide bugs.

Workers do not receive the full state. Each `Send` carries a small `WorkerInput` (task, subtask, feedback, round). That keeps workers independent of each other and makes the worker function trivial to test in isolation.

## Nodes

**planner.** On the first call it asks the model for a `Plan`. On a replan it passes the existing subtasks and the missing aspects, and only appends. It defends itself against the model: ids that already exist are renumbered, and the plan is capped at `max_subtasks`. Pending work after a replan is the judge's rejected subtasks plus the new ones, so both run in the same round.

**worker.** Calls `llm.work`. A `TransientLLMError` (timeout, rate limit, 5xx) is retried in place with exponential backoff, up to `worker_max_attempts`. Any other exception, for example a schema validation error, is not retried blindly; it becomes a `failed` result and the judge decides what happens next. Every attempt is logged in the trace.

**judge.** For each subtask not already accepted: a failed worker is rejected outright; otherwise `rules.check` runs; only if the rules pass does `llm.review` score it against `pass_score`. Then, if there are rounds left, `llm.coverage` checks the plan for missing aspects. The verdict is the first that applies of: everything accepted and nothing missing → `accept`; out of rounds → `give_up`; something missing → `replan`; otherwise `revise`.

**synthesizer.** Builds the answer from accepted results only and lists gaps when the verdict was `give_up`.

## Routing after the judge

```python
def route_after_judge(state):
    if state["verdict"] in ("accept", "give_up"):
        return "synthesizer"
    if state["verdict"] == "replan":
        return "planner"
    return dispatch(state)   # list[Send], only rejected ids
```

Returning `Send` objects straight from the judge's router is what lets a revise round skip the planner entirely. Accepted subtasks are never sent again.

## Error handling, by layer

| failure | where it is handled | mechanism |
|---|---|---|
| worker timeout or rate limit | inside the worker | exponential backoff, `worker_max_attempts` |
| worker unexpected exception | inside the worker | becomes a `failed` result, never crashes the run |
| worker gives a bad answer | judge, rules layer | violations returned as feedback |
| worker gives a plausible but wrong answer | judge, LLM layer | score below `pass_score`, feedback returned |
| plan is incomplete | judge coverage check → planner | append only replan |
| planner, judge or synthesizer transient error | LangGraph `RetryPolicy` on the node | retries, then the run fails loudly |
| nothing converges | judge | `give_up` after `max_rounds`, partial answer with gaps |

## Cost bounds

With R = `max_rounds`, K = `max_subtasks` and A = `worker_max_attempts`, the worst case number of model calls is

```
worker calls      ≤ R · K · A
judge reviews     ≤ R · K
coverage checks   ≤ R − 1
planner calls     ≤ R
synthesizer       = 1
```

With the defaults (R=3, K=6, A=3) that is at most 78 calls. In practice the `chaos` scenario, where four different things go wrong, uses 7 worker attempts. Recursion depth is also bounded: each round is at most three supersteps, so LangGraph's recursion limit (set to 50) is never the thing that stops a run.

## Testing strategy

`ScriptedLLM` replaces the model with a deterministic script per subtask (`ok`, `timeout`, `sloppy`, `off_topic`) and a queue of coverage gaps. Everything else, including concurrency, reducers, routing and retries, is the real production code path. Tests assert on the trace and on the final state, never on generated wording.
