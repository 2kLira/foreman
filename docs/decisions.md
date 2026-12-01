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

## 8. Durability through the checkpointer, not custom persistence

**Decision.** Every run goes through a LangGraph checkpointer, in memory by default and SQLite with a path.

**Why.** LangGraph already persists each superstep and keeps the writes of tasks that finished inside a
superstep that later failed. Reusing that gives crash resume and human pauses with no bespoke storage. The
only work was allowlisting the checkpointed Pydantic types for the serializer, which newer LangGraph versions
require.

**How it is tested.** The crash is a `BaseException` raised mid call, so no `except Exception` in the
pipeline can hide it, and a test resumes from a second checkpointer instance on the same SQLite file.

## 9. The human gets their own node

**Decision.** `interrupt()` lives in a dedicated `human_review` node, not inside the judge.

**Why.** On resume LangGraph re-executes the interrupted node from its first line. Inside the judge that
would repeat every LLM review. A separate node with no side effects makes re-execution free. Escalation is
opt in (`human_review=True`) because a batch job has nobody to ask.

## 10. A benchmark that shows the judge failing

**Decision.** The offline judge stays a simple keyword check, and the benchmark reports the silent failures
it lets through instead of tuning them away.

**Why.** A chart where the judge is perfect proves nothing. Showing where a lexical check gets fooled (an off
topic answer that mentions "cost" passes for "Cost comparison") is the honest argument for a model based
judge, and it tells anyone plugging in a real judge which metric to watch.

## 11. Fix the judge where it fails, not everywhere

**Decision.** A stricter audit review runs only for answers that pass by less than `audit_margin`.

**Why.** The benchmark showed every silent failure of the plain judge was a narrow pass (0.75 against a 0.7
bar). Auditing everything would roughly double review cost to fix a problem that lives in one score band.
Targeting the band took silent failures from 11% to 0% at a 30% fault rate for about 0.3 extra calls per
run. The benchmark keeps the unaudited configuration so the before and after stay visible.

## 12. Budgets are checked between rounds

**Decision.** `max_model_calls` and `max_cost_usd` stop new rounds; they do not interrupt calls in flight.

**Why.** Killing a call halfway wastes what was already paid for and leaves state ambiguous. Checking at
the judge, where the decision to spend more is made anyway, keeps the overshoot bounded to the final
synthesis and makes the stop explainable (`stop_reason`). The bound for a run without budgets is still
`worst_case_calls(cfg)`.

## 13. Invariants as property tests

**Decision.** The claims in the README (bounded cost, accepted work is final, nothing unreviewed ships)
are tested with Hypothesis over generated fault scripts and configurations, not only with examples.

**Why.** Example tests prove the paths I thought of. Generated inputs find the ones I did not, and when one
fails Hypothesis shrinks it to a minimal case. A documented bound that is never checked is a guess.

## 14. Strict typing

**Decision.** The package passes `mypy --strict`, enforced in CI.

**Why.** Graph nodes pass dictionaries around, which is exactly where typos and None leaks hide. Typing the
state, node updates and provider protocol caught a real gap (an `ok` result whose output could be `None`
reaching the rules) that is now an explicit assertion.

## 15. Verify citations mechanically, before any reviewer

**Decision.** With a corpus, workers must cite with verbatim quotes, and the judge checks each quote against
the source text before a reviewer sees the answer.

**Why.** A fabricated quote in fluent, on topic prose is the failure a model reviewer is worst at, and the
cheapest to check exactly. Adding fabricated citations to the benchmark's fault mix showed the plain judge
loop letting 28% of answers through wrong at a 30% fault rate; the free check took that to zero. Retrieval is
TF-IDF on purpose: no model downloads, no service, and it is not the interesting part.

## 16. Measure the judge on data it was not built from

**Decision.** A hand written, labelled set of answers and `foreman calibrate`, kept separate from the
scripted provider that generates benchmark answers.

**Why.** The benchmark can only find failures I inject, and I wrote both the faults and the judge. The
calibration set includes families the offline judge cannot catch (vague answers, answers that misstate
their own source) and shows it, with numbers. I did not tune the offline reviewers to that set: doing so
would make the page look better and mean nothing. Its job is to be the harness for the live judge.

## 17. Cancellation is cooperative

**Decision.** `cancel()` sets an event; workers check it before each attempt and wake from backoff on it,
the judge treats it like a spent budget.

**Why.** Killing threads mid call leaves paid for work unusable and state ambiguous. A cooperative stop
returns within one model call, keeps every verified answer, and reuses the budget path, so there is one way
a run ends early, not two.

## 18. One visual system, ink and a single accent

**Decision.** Every figure, the viewer and the docs share `style.py`: ink on paper, three grays, and one
accent (#D7261E) that always means "look here". Success is never green and failure is never a traffic
light: failed attempts are hatched, rejections are open squares, and series are told apart by weight,
dash and a direct label. Every SVG ships in a light and a dark variant selected with `<picture>`.

**Why.** Candy palettes and red/green status colors read as a generated dashboard, and hue alone fails
color blind readers and print anyway. Restricting color to one meaning makes the one thing that matters in
each figure, the default configuration, the current threshold, a crash, a run waiting for a human, the only
thing that stands out. The design was reviewed adversarially before it was built: three independent
critiques of the charts, the viewer and the README, reconciled into this one system.
