# Design decisions

Short records of choices that shaped the code, including what I considered and did not do.

## 1. Two retry mechanisms, not one

**Decision.** Transient errors are retried inside the worker. Quality problems go through the judge.

**Why.** They are different failures with different fixes. A 429 needs the same request again after a pause; a weak answer needs a different request with feedback. If timeouts went through the judge, every rate limit would cost a full review cycle and the round counter would stop meaning "how many times did we have to correct the work".

**Rejected.** Using LangGraph's `RetryPolicy` on the worker node. It works, but once attempts are exhausted the exception propagates and ends the whole run. A worker should be able to fail without taking its siblings down, so the worker owns its retry loop and returns a `failed` result instead. `RetryPolicy` is still used on the planner, judge and synthesizer, where failing loudly is the right behaviour.

## 2. Rules before the LLM judge

**Decision.** The judge runs deterministic checks first and only calls a model for answers that pass them.

**Why.** Empty summaries, missing sources and placeholder text are common and obvious. Detecting them with code costs nothing, is reproducible, and the violation list is precise feedback. It also means the LLM judge only spends tokens on answers that are at least plausible.

**Trade off.** Rules cannot read. The `off_topic` scenario exists to prove the second layer is necessary.

## 3. Accepted work is final

**Decision.** Once a subtask is accepted, it is never reviewed or recomputed again, even if other subtasks need more rounds.

**Why.** Re-reviewing accepted work with a stochastic judge can flip a pass into a fail for no reason, which makes convergence worse and costs tokens. Stable partial progress is more valuable than re-litigating it.

## 4. Replan appends, never rewrites

**Decision.** On a coverage gap the planner can only add subtasks. Existing ids are protected, and duplicated ids from the model are renumbered.

**Why.** A full replan would throw away verified results. Append only keeps every accepted answer valid and makes the plan's history easy to read in the trace.

## 5. Give up honestly

**Decision.** After `max_rounds`, the pipeline returns a partial answer built from accepted results and lists the gaps.

**Why.** The alternative, letting the synthesizer fill holes with its own guesses, produces confident answers to questions nobody verified. In a decision support context a clearly labelled partial answer is more useful than a complete looking wrong one.

## 6. One protocol method per role

**Decision.** The `LLM` protocol has `plan`, `work`, `review`, `coverage`, `synthesize` instead of a generic `complete(prompt)`.

**Why.** Each role owns its prompt and its output schema, which keeps prompts out of graph code and makes the offline stand in natural to write. Swapping vendors means implementing five small methods.

## 7. Offline first

**Decision.** The default path (`foreman demo`, tests, CI) never touches a network.

**Why.** Anyone reviewing the repo can run every scenario in seconds without a key, CI is free and deterministic, and failures are injected on purpose instead of hoped for.
