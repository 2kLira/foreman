# Scenarios

Everything on this page is produced by `python scripts/gen_scenario_docs.py`, which runs the real graph
against the offline `ScriptedLLM`. Only the commentary is hand written. Timelines use simulated model
latency so parallelism and backoff are visible; the text traces run with latency off.

All scenarios share one task and one initial plan; only the injected failure changes:

> Should a 12 person startup move its backend from Heroku to AWS, Fly.io or Render this quarter?

| id | subtask |
|----|---------|
| s1 | Cost comparison |
| s2 | Migration effort |
| s3 | Operational risk |


## Summary

| scenario | verdict | rounds | subtasks | worker runs | model calls | notes |
|---|---|---|---|---|---|---|
| [happy_path](#happy_path) | accept | 1 | 3 | 3 | 9 |  |
| [transient_retry](#transient_retry) | accept | 1 | 3 | 3 | 11 |  |
| [judge_rejects](#judge_rejects) | accept | 2 | 3 | 4 | 11 |  |
| [off_topic](#off_topic) | accept | 2 | 3 | 4 | 12 |  |
| [hallucinated_citation](#hallucinated_citation) | accept | 2 | 3 | 4 | 11 |  |
| [replan](#replan) | accept | 2 | 4 | 4 | 13 |  |
| [degraded](#degraded) | give_up | 3 | 3 | 5 | 17 | gap: Migration effort |
| [crash_resume](#crash_resume) | accept | 1 | 3 | 3 | 10 | crashed and resumed |
| [human_review](#human_review) | accept | 4 | 3 | 6 | 19 | asked a human 1x |
| [over_budget](#over_budget) | give_up | 1 | 3 | 3 | 9 | gap: Migration effort, Operational risk, compliance and data residency |
| [chaos](#chaos) | accept | 2 | 4 | 6 | 17 |  |

## happy_path

**Everything works first time.** Three workers run in parallel, the judge accepts all three in one round.

The baseline. The three workers start together: they are dispatched with `Send` in one superstep and LangGraph runs them concurrently. The judge reviews the three answers concurrently too, after all of them have returned.

![happy_path timeline](img/timeline-happy_path.svg)

Run it: `foreman demo happy_path`

```text
    6  planner     plan               s1:Cost comparison, s2:Migration effort, s3:Operational risk
    7  worker      start          s1  round 1
    7  worker      done           s1  attempt 1, confidence 0.82
    8  worker      start          s3  round 1
    8  worker      done           s3  attempt 1, confidence 0.82
    9  worker      start          s2  round 1
    9  worker      done           s2  attempt 1, confidence 0.82
   12  judge       accept         s1  [llm] score 0.95. On topic and specific.
   13  judge       accept         s2  [llm] score 0.95. On topic and specific.
   13  judge       accept         s3  [llm] score 0.95. On topic and specific.
   13  judge       verdict            accept after round 1
   14  synthesizer complete           0 gap(s)
```

Model usage (simulated tokens):

| role | calls | failed | input tokens | output tokens |
|---|---|---|---|---|
| planner | 1 |  | 80 | 103 |
| worker | 3 |  | 849 | 600 |
| judge | 3 |  | 886 | 36 |
| coverage | 1 |  | 82 | 5 |
| synthesizer | 1 |  | 666 | 116 |
| **total** | **9** |  | 2,563 | 860 |

Final answer:

```text
Answer to: Should a 12 person startup move its backend from Heroku to AWS, Fly.io or Render this quarter?

[Cost comparison] Cost comparison does not block the move if it is handled in phase one.
[Migration effort] Migration effort does not block the move if it is handled in phase one.
[Operational risk] Operational risk does not block the move if it is handled in phase one.

Recommendation: proceed with a phased migration, revalidating costs before committing.
```

## transient_retry

**Worker 2 hits a timeout.** The migration worker times out twice, then succeeds. The retry happens inside the worker with exponential backoff, so the judge only ever sees the good result.

The retry is invisible to the judge. s1 and s3 finish while s2 fails, waits, fails, waits longer, then succeeds. It still counts as round 1 because a timeout says nothing about quality.

![transient_retry timeline](img/timeline-transient_retry.svg)

Run it: `foreman demo transient_retry`

```text
    2  planner     plan               s1:Cost comparison, s2:Migration effort, s3:Operational risk
    3  worker      start          s1  round 1
    3  worker      done           s1  attempt 1, confidence 0.82
    4  worker      start          s2  round 1
    4  worker      retry          s2  attempt 1 failed (upstream timeout (call #1))
    4  worker      backoff        s2  before attempt 2
    5  worker      start          s3  round 1
    5  worker      done           s3  attempt 1, confidence 0.82
   54  worker      retry          s2  attempt 2 failed (upstream timeout (call #2))
   54  worker      backoff        s2  before attempt 3
  155  worker      done           s2  attempt 3, confidence 0.82
  156  judge       accept         s1  [llm] score 0.95. On topic and specific.
  156  judge       accept         s3  [llm] score 0.95. On topic and specific.
  157  judge       accept         s2  [llm] score 0.95. On topic and specific.
  157  judge       verdict            accept after round 1
  158  synthesizer complete           0 gap(s)
```

Model usage (simulated tokens):

| role | calls | failed | input tokens | output tokens |
|---|---|---|---|---|
| planner | 1 |  | 80 | 103 |
| worker | 5 | 2 | 849 | 600 |
| judge | 3 |  | 886 | 36 |
| coverage | 1 |  | 82 | 5 |
| synthesizer | 1 |  | 666 | 116 |
| **total** | **11** | 2 | 2,563 | 860 |

Final answer:

```text
Answer to: Should a 12 person startup move its backend from Heroku to AWS, Fly.io or Render this quarter?

[Cost comparison] Cost comparison does not block the move if it is handled in phase one.
[Migration effort] Migration effort does not block the move if it is handled in phase one.
[Operational risk] Operational risk does not block the move if it is handled in phase one.

Recommendation: proceed with a phased migration, revalidating costs before committing.
```

## judge_rejects

**Worker 2 hands in sloppy work.** s2 returns a placeholder answer with no sources. The judge's hard rules reject it without spending a model call, and the violations become feedback. Only s2 reruns; s1 and s3 are kept.

The hard rules catch the bad answer before any model is asked to review it, which is free and deterministic. The violations travel back to the worker as feedback. s1 and s3 are not rerun.

![judge_rejects timeline](img/timeline-judge_rejects.svg)

Run it: `foreman demo judge_rejects`

```text
    2  planner     plan               s1:Cost comparison, s2:Migration effort, s3:Operational risk
    3  worker      start          s1  round 1
    3  worker      done           s1  attempt 1, confidence 0.82
    4  worker      start          s2  round 1
    5  worker      done           s2  attempt 1, confidence 0.30
    5  worker      start          s3  round 1
    5  worker      done           s3  attempt 1, confidence 0.82
    8  judge       accept         s1  [llm] score 0.95. On topic and specific.
    9  judge       accept         s3  [llm] score 0.95. On topic and specific.
   11  judge       reject         s2  [rules] score 0.00. Fix before resubmitting: summary too short (17 chars, need 120); summary contains placeholder text; needs at least 2 key points, got 0; no sources cited; confidence 0.30 below 0.6.
   14  judge       verdict            revise after round 1
   14  worker      start          s2  round 2, with judge feedback
   14  worker      done           s2  attempt 1, confidence 0.82
   16  judge       accept         s2  [llm] score 0.95. On topic and specific.
   17  judge       verdict            accept after round 2
   18  synthesizer complete           0 gap(s)
```

Model usage (simulated tokens):

| role | calls | failed | input tokens | output tokens |
|---|---|---|---|---|
| planner | 1 |  | 80 | 103 |
| worker | 4 |  | 1,161 | 636 |
| judge | 3 |  | 900 | 36 |
| coverage | 2 |  | 164 | 10 |
| synthesizer | 1 |  | 680 | 116 |
| **total** | **11** |  | 2,985 | 901 |

Final answer:

```text
Answer to: Should a 12 person startup move its backend from Heroku to AWS, Fly.io or Render this quarter?

[Cost comparison] Cost comparison does not block the move if it is handled in phase one.
[Migration effort] Migration effort does not block the move if it is handled in phase one.
[Operational risk] Operational risk does not block the move if it is handled in phase one.

Recommendation: proceed with a phased migration, revalidating costs before committing.
```

## off_topic

**Worker 3 answers the wrong question.** s3 returns a well formed, confident answer about something unrelated. It passes every hard rule, so only the judge's semantic review catches it.

This answer is long, confident and cites a source, so every hard rule passes. It is caught by the second judge layer (`[llm]` in the trace) because it does not address the subtask. Rules are cheap, but they cannot read.

![off_topic timeline](img/timeline-off_topic.svg)

Run it: `foreman demo off_topic`

```text
    2  planner     plan               s1:Cost comparison, s2:Migration effort, s3:Operational risk
    3  worker      start          s1  round 1
    3  worker      done           s1  attempt 1, confidence 0.82
    6  worker      start          s2  round 1
    6  worker      done           s2  attempt 1, confidence 0.82
    6  worker      start          s3  round 1
    6  worker      done           s3  attempt 1, confidence 0.90
    7  judge       accept         s1  [llm] score 0.95. On topic and specific.
    8  judge       accept         s2  [llm] score 0.95. On topic and specific.
    8  judge       reject         s3  [llm] score 0.35. Answer does not address 'Operational risk'. Stay on the subtask.
    9  judge       verdict            revise after round 1
   10  worker      start          s3  round 2, with judge feedback
   10  worker      done           s3  attempt 1, confidence 0.82
   11  judge       accept         s3  [llm] score 0.95. On topic and specific.
   12  judge       verdict            accept after round 2
   13  synthesizer complete           0 gap(s)
```

Model usage (simulated tokens):

| role | calls | failed | input tokens | output tokens |
|---|---|---|---|---|
| planner | 1 |  | 80 | 103 |
| worker | 4 |  | 1,114 | 715 |
| judge | 4 |  | 1,096 | 59 |
| coverage | 2 |  | 164 | 10 |
| synthesizer | 1 |  | 680 | 116 |
| **total** | **12** |  | 3,134 | 1,003 |

Final answer:

```text
Answer to: Should a 12 person startup move its backend from Heroku to AWS, Fly.io or Render this quarter?

[Cost comparison] Cost comparison does not block the move if it is handled in phase one.
[Migration effort] Migration effort does not block the move if it is handled in phase one.
[Operational risk] Operational risk does not block the move if it is handled in phase one.

Recommendation: proceed with a phased migration, revalidating costs before committing.
```

## hallucinated_citation

**Worker 2 invents a source.** s2 writes a strong, on topic answer and backs it with a quote from a real document in the corpus. The quote is not in that document. Rules pass, the LLM review passes, the audit is never triggered. The grounding check compares the quote against the source text and rejects it.

The dangerous failure: the answer is on topic, confident, and cites a document that really exists, so every model based layer is satisfied. The grounding layer compares the quote with the document text and finds it is not there. The worker gets the exact quote that failed as feedback and comes back with verbatim citations. No reviewer call is spent on the fabricated version.

![hallucinated_citation timeline](img/timeline-hallucinated_citation.svg)

Run it: `foreman demo hallucinated_citation`

```text
    2  planner     plan               s1:Cost comparison, s2:Migration effort, s3:Operational risk
    2  worker      start          s1  round 1
    3  worker      done           s1  attempt 1, confidence 0.82
    4  worker      start          s3  round 1
    4  worker      done           s3  attempt 1, confidence 0.82
    4  worker      start          s2  round 1
    4  worker      done           s2  attempt 1, confidence 0.82
    7  judge       accept         s1  [llm] score 0.95. On topic and specific.
    7  judge       accept         s3  [llm] score 0.95. On topic and specific.
    8  judge       reject         s2  [grounding] score 0.00. Citations do not check out: quote not found in 'migration-plan': "Fly.io is 90 percent cheaper than Heroku in every scenario w". Quote the sources verbatim.
    9  judge       verdict            revise after round 1
    9  worker      start          s2  round 2, with judge feedback
   10  worker      done           s2  attempt 1, confidence 0.82
   12  judge       accept         s2  [llm] score 0.95. On topic and specific.
   13  judge       verdict            accept after round 2
   13  synthesizer complete           0 gap(s)
```

Model usage (simulated tokens):

| role | calls | failed | input tokens | output tokens |
|---|---|---|---|---|
| planner | 1 |  | 80 | 103 |
| worker | 4 |  | 1,155 | 836 |
| judge | 3 |  | 900 | 36 |
| coverage | 2 |  | 164 | 10 |
| synthesizer | 1 |  | 680 | 116 |
| **total** | **11** |  | 2,979 | 1,101 |

Final answer:

```text
Answer to: Should a 12 person startup move its backend from Heroku to AWS, Fly.io or Render this quarter?

[Cost comparison] Cost comparison does not block the move if it is handled in phase one.
[Migration effort] Migration effort does not block the move if it is handled in phase one.
[Operational risk] Operational risk does not block the move if it is handled in phase one.

Recommendation: proceed with a phased migration, revalidating costs before committing.
```

## replan

**The plan itself was incomplete.** All three workers succeed, but the judge notices nobody looked at compliance and data residency. Control goes back to the planner, which adds one subtask. Only the new subtask runs.

Nothing is wrong with any single answer; the plan itself has a hole. The judge sends control back to the planner with the missing aspect, the planner appends `s4`, and only `s4` is dispatched.

![replan timeline](img/timeline-replan.svg)

Run it: `foreman demo replan`

```text
    2  planner     plan               s1:Cost comparison, s2:Migration effort, s3:Operational risk
    3  worker      start          s1  round 1
    3  worker      done           s1  attempt 1, confidence 0.82
    4  worker      start          s3  round 1
    4  worker      done           s3  attempt 1, confidence 0.82
    5  worker      start          s2  round 1
    5  worker      done           s2  attempt 1, confidence 0.82
    6  judge       accept         s1  [llm] score 0.95. On topic and specific.
    7  judge       accept         s3  [llm] score 0.95. On topic and specific.
    9  judge       accept         s2  [llm] score 0.95. On topic and specific.
    9  judge       gap                plan misses: compliance and data residency
    9  judge       verdict            replan after round 1
   10  planner     replan             s4:Compliance and data residency
   11  worker      start          s4  round 2
   11  worker      done           s4  attempt 1, confidence 0.82
   13  judge       accept         s4  [llm] score 0.95. On topic and specific.
   13  judge       verdict            accept after round 2
   14  synthesizer complete           0 gap(s)
```

Model usage (simulated tokens):

| role | calls | failed | input tokens | output tokens |
|---|---|---|---|---|
| planner | 2 |  | 207 | 164 |
| worker | 4 |  | 1,094 | 821 |
| judge | 4 |  | 1,214 | 48 |
| coverage | 2 |  | 171 | 18 |
| synthesizer | 1 |  | 888 | 145 |
| **total** | **13** |  | 3,574 | 1,196 |

Final answer:

```text
Answer to: Should a 12 person startup move its backend from Heroku to AWS, Fly.io or Render this quarter?

[Cost comparison] Cost comparison does not block the move if it is handled in phase one.
[Migration effort] Migration effort does not block the move if it is handled in phase one.
[Operational risk] Operational risk does not block the move if it is handled in phase one.
[Compliance and data residency] Compliance and data residency does not block the move if it is handled in phase one.

Recommendation: proceed with a phased migration, revalidating costs before committing.
```

## degraded

**A dependency is down for good.** s2 times out on every attempt in every round. After max_rounds the pipeline stops trying, ships the parts it trusts and states exactly what is missing instead of inventing it.

The failure never clears. Each round s2 burns its three attempts, and after `max_rounds` the verdict becomes `give_up`. The final answer ships what was verified and names the gap instead of inventing it.

![degraded timeline](img/timeline-degraded.svg)

Run it: `foreman demo degraded`

```text
    1  planner     plan               s1:Cost comparison, s2:Migration effort, s3:Operational risk
    5  worker      start          s1  round 1
    5  worker      done           s1  attempt 1, confidence 0.82
    6  worker      start          s3  round 1
    6  worker      done           s3  attempt 1, confidence 0.82
    7  worker      start          s2  round 1
    7  worker      retry          s2  attempt 1 failed (upstream timeout (call #1))
    7  worker      backoff        s2  before attempt 2
   57  worker      retry          s2  attempt 2 failed (upstream timeout (call #2))
   57  worker      backoff        s2  before attempt 3
  158  worker      exhausted      s2  3 attempts, last error: upstream timeout (call #3)
  159  judge       accept         s1  [llm] score 0.95. On topic and specific.
  159  judge       reject         s2  [worker] score 0.00. Worker failed: upstream timeout (call #3)
  159  judge       accept         s3  [llm] score 0.95. On topic and specific.
  161  judge       verdict            revise after round 1
  162  worker      start          s2  round 2, with judge feedback
  162  worker      retry          s2  attempt 1 failed (upstream timeout (call #4))
  162  worker      backoff        s2  before attempt 2
  212  worker      retry          s2  attempt 2 failed (upstream timeout (call #5))
  212  worker      backoff        s2  before attempt 3
  312  worker      exhausted      s2  3 attempts, last error: upstream timeout (call #6)
  314  judge       reject         s2  [worker] score 0.00. Worker failed: upstream timeout (call #6)
  314  judge       verdict            revise after round 2
  315  worker      start          s2  round 3, with judge feedback
  315  worker      retry          s2  attempt 1 failed (upstream timeout (call #7))
  315  worker      backoff        s2  before attempt 2
  365  worker      retry          s2  attempt 2 failed (upstream timeout (call #8))
  365  worker      backoff        s2  before attempt 3
  465  worker      exhausted      s2  3 attempts, last error: upstream timeout (call #9)
  466  judge       reject         s2  [worker] score 0.00. Worker failed: upstream timeout (call #9)
  467  judge       verdict            give_up after round 3
  468  synthesizer partial            1 gap(s)
```

Model usage (simulated tokens):

| role | calls | failed | input tokens | output tokens |
|---|---|---|---|---|
| planner | 1 |  | 80 | 103 |
| worker | 11 | 9 | 593 | 404 |
| judge | 2 |  | 595 | 24 |
| coverage | 2 |  | 164 | 10 |
| synthesizer | 1 |  | 473 | 92 |
| **total** | **17** | 9 | 1,905 | 633 |

Final answer:

```text
Answer to: Should a 12 person startup move its backend from Heroku to AWS, Fly.io or Render this quarter?

[Cost comparison] Cost comparison does not block the move if it is handled in phase one.
[Operational risk] Operational risk does not block the move if it is handled in phase one.

Not covered with enough confidence: Migration effort. Treat the answer as partial.
```

## crash_resume

**The process dies mid round.** s1 and s2 finish, then the process is killed while s3 is still running. A new process resumes the same thread from the checkpointer. LangGraph kept the finished siblings' writes, so only s3 runs again.

The process is killed while s3 is still running. A fresh `Execution` on the same thread and checkpointer calls `resume()`. LangGraph stored the writes of s1 and s2 when they finished, so they are restored, not recomputed: the meter shows exactly one extra worker call. With `make_checkpointer(path)` the same works across real process restarts (there is a test for that).

![crash_resume timeline](img/timeline-crash_resume.svg)

Run it: `foreman demo crash_resume`

```text
    2  planner     plan               s1:Cost comparison, s2:Migration effort, s3:Operational risk
    3  worker      start          s1  round 1
    3  worker      done           s1  attempt 1, confidence 0.82
    3  worker      start          s2  round 1
    3  worker      done           s2  attempt 1, confidence 0.82
   54  pipeline    crash              process killed while s3 was running
   63  pipeline    resume             thread ec3679a1 from last checkpoint
   65  worker      start          s3  round 1
   65  worker      done           s3  attempt 1, confidence 0.82
   66  judge       accept         s1  [llm] score 0.95. On topic and specific.
   69  judge       accept         s3  [llm] score 0.95. On topic and specific.
   69  judge       accept         s2  [llm] score 0.95. On topic and specific.
   69  judge       verdict            accept after round 1
   70  synthesizer complete           0 gap(s)
```

Model usage (simulated tokens):

| role | calls | failed | input tokens | output tokens |
|---|---|---|---|---|
| planner | 1 |  | 80 | 103 |
| worker | 4 | 1 | 849 | 600 |
| judge | 3 |  | 886 | 36 |
| coverage | 1 |  | 82 | 5 |
| synthesizer | 1 |  | 666 | 116 |
| **total** | **10** | 1 | 2,563 | 860 |

Final answer:

```text
Answer to: Should a 12 person startup move its backend from Heroku to AWS, Fly.io or Render this quarter?

[Cost comparison] Cost comparison does not block the move if it is handled in phase one.
[Migration effort] Migration effort does not block the move if it is handled in phase one.
[Operational risk] Operational risk does not block the move if it is handled in phase one.

Recommendation: proceed with a phased migration, revalidating costs before committing.
```

## human_review

**A human decides instead of giving up.** Same outage as `degraded`, but with human_review on. When the automatic rounds run out the graph pauses on an interrupt and asks. The reviewer knows the provider just recovered and grants one more round, with a note that is passed to the worker.

With `human_review=True` the judge escalates instead of giving up. The `human_review` node calls LangGraph's `interrupt()`, the run is parked in the checkpointer, and the caller gets the question, the gaps and the reasons. Here the reviewer grants one more round with a note; the note is appended to the worker's feedback.

![human_review timeline](img/timeline-human_review.svg)

Run it: `foreman demo human_review`

```text
    1  planner     plan               s1:Cost comparison, s2:Migration effort, s3:Operational risk
    2  worker      start          s1  round 1
    2  worker      done           s1  attempt 1, confidence 0.82
    4  worker      start          s3  round 1
    4  worker      done           s3  attempt 1, confidence 0.82
    4  worker      start          s2  round 1
    4  worker      retry          s2  attempt 1 failed (upstream timeout (call #1))
    4  worker      backoff        s2  before attempt 2
   54  worker      retry          s2  attempt 2 failed (upstream timeout (call #2))
   54  worker      backoff        s2  before attempt 3
  155  worker      exhausted      s2  3 attempts, last error: upstream timeout (call #3)
  156  judge       accept         s1  [llm] score 0.95. On topic and specific.
  156  judge       reject         s2  [worker] score 0.00. Worker failed: upstream timeout (call #3)
  156  judge       accept         s3  [llm] score 0.95. On topic and specific.
  156  judge       verdict            revise after round 1
  157  worker      start          s2  round 2, with judge feedback
  157  worker      retry          s2  attempt 1 failed (upstream timeout (call #4))
  157  worker      backoff        s2  before attempt 2
  207  worker      retry          s2  attempt 2 failed (upstream timeout (call #5))
  207  worker      backoff        s2  before attempt 3
  308  worker      exhausted      s2  3 attempts, last error: upstream timeout (call #6)
  308  judge       reject         s2  [worker] score 0.00. Worker failed: upstream timeout (call #6)
  309  judge       verdict            revise after round 2
  309  worker      start          s2  round 3, with judge feedback
  309  worker      retry          s2  attempt 1 failed (upstream timeout (call #7))
  309  worker      backoff        s2  before attempt 2
  360  worker      retry          s2  attempt 2 failed (upstream timeout (call #8))
  360  worker      backoff        s2  before attempt 3
  460  worker      exhausted      s2  3 attempts, last error: upstream timeout (call #9)
  462  judge       reject         s2  [worker] score 0.00. Worker failed: upstream timeout (call #9)
  462  judge       verdict            escalate after round 3
  466  human       retry              Provider status page says the outage is resolved.
  467  worker      start          s2  round 4, with judge feedback
  467  worker      done           s2  attempt 1, confidence 0.82
  468  judge       accept         s2  [llm] score 0.95. On topic and specific.
  468  judge       verdict            accept after round 4
  468  synthesizer complete           0 gap(s)
```

Model usage (simulated tokens):

| role | calls | failed | input tokens | output tokens |
|---|---|---|---|---|
| planner | 1 |  | 80 | 103 |
| worker | 12 | 9 | 887 | 613 |
| judge | 3 |  | 900 | 36 |
| coverage | 2 |  | 164 | 10 |
| synthesizer | 1 |  | 680 | 116 |
| **total** | **19** | 9 | 2,711 | 878 |

Final answer:

```text
Answer to: Should a 12 person startup move its backend from Heroku to AWS, Fly.io or Render this quarter?

[Cost comparison] Cost comparison does not block the move if it is handled in phase one.
[Migration effort] Migration effort does not block the move if it is handled in phase one.
[Operational risk] Operational risk does not block the move if it is handled in phase one.

Recommendation: proceed with a phased migration, revalidating costs before committing.
```

## over_budget

**The same chaos, on a hard budget.** The chaos scenario again, but the run may use at most 8 model calls. Round 1 spends exactly that. The judge sees the budget is gone, skips the repair round it would normally start, and the synthesizer (always allowed, so the caller gets an answer) ships the one verified part with every gap named.

Budgets are checked between rounds, so a round in flight always finishes and nothing is cut off mid call. Once the limit is reached the judge gives up instead of starting the repair round, and the stated reason travels with the result (`stop_reason`). The synthesizer still runs so the caller gets an answer; that last call is the only one past the limit.

![over_budget timeline](img/timeline-over_budget.svg)

Run it: `foreman demo over_budget`

```text
    2  planner     plan               s1:Cost comparison, s2:Migration effort, s3:Operational risk
    3  worker      start          s1  round 1
    3  worker      retry          s1  attempt 1 failed (upstream timeout (call #1))
    3  worker      backoff        s1  before attempt 2
    3  worker      start          s3  round 1
    3  worker      done           s3  attempt 1, confidence 0.90
    4  worker      start          s2  round 1
    4  worker      done           s2  attempt 1, confidence 0.30
   54  worker      done           s1  attempt 2, confidence 0.82
   58  judge       accept         s1  [llm] score 0.95. On topic and specific.
   59  judge       reject         s3  [llm] score 0.35. Answer does not address 'Operational risk'. Stay on the subtask.
   59  judge       reject         s2  [rules] score 0.00. Fix before resubmitting: summary too short (17 chars, need 120); summary contains placeholder text; needs at least 2 key points, got 0; no sources cited; confidence 0.30 below 0.6.
   60  judge       gap                plan misses: compliance and data residency
   60  judge       verdict            give_up after round 1 (budget: 8 of 8 model calls used)
   60  synthesizer partial            3 gap(s)
```

Model usage (simulated tokens):

| role | calls | failed | input tokens | output tokens |
|---|---|---|---|---|
| planner | 1 |  | 80 | 103 |
| worker | 4 | 1 | 849 | 329 |
| judge | 2 |  | 497 | 35 |
| coverage | 1 |  | 82 | 13 |
| synthesizer | 1 |  | 285 | 82 |
| **total** | **9** | 1 | 1,793 | 562 |

Final answer:

```text
Answer to: Should a 12 person startup move its backend from Heroku to AWS, Fly.io or Render this quarter?

[Cost comparison] Cost comparison does not block the move if it is handled in phase one.

Not covered with enough confidence: Migration effort, Operational risk, compliance and data residency. Treat the answer as partial.
```

## chaos

**Several things go wrong at once.** s1 times out once, s2 is sloppy, s3 is off topic, and the plan is missing a subtask. Each failure is routed to the mechanism built for it.

Four failures in one run, each handled by its own mechanism: the timeout by the worker retry, the sloppy answer by the rules, the off topic answer by the LLM review, the missing subtask by a replan. Rejected work and the new subtask run together in round 2.

![chaos timeline](img/timeline-chaos.svg)

Run it: `foreman demo chaos`

```text
    2  planner     plan               s1:Cost comparison, s2:Migration effort, s3:Operational risk
    3  worker      start          s1  round 1
    3  worker      retry          s1  attempt 1 failed (upstream timeout (call #1))
    3  worker      backoff        s1  before attempt 2
    4  worker      start          s2  round 1
    4  worker      done           s2  attempt 1, confidence 0.30
    4  worker      start          s3  round 1
    4  worker      done           s3  attempt 1, confidence 0.90
   54  worker      done           s1  attempt 2, confidence 0.82
   56  judge       accept         s1  [llm] score 0.95. On topic and specific.
   56  judge       reject         s3  [llm] score 0.35. Answer does not address 'Operational risk'. Stay on the subtask.
   56  judge       reject         s2  [rules] score 0.00. Fix before resubmitting: summary too short (17 chars, need 120); summary contains placeholder text; needs at least 2 key points, got 0; no sources cited; confidence 0.30 below 0.6.
   57  judge       gap                plan misses: compliance and data residency
   57  judge       verdict            replan after round 1
   57  planner     replan             s4:Compliance and data residency
   60  worker      start          s2  round 2, with judge feedback
   60  worker      done           s2  attempt 1, confidence 0.82
   62  worker      start          s4  round 2
   65  worker      done           s4  attempt 1, confidence 0.82
   65  worker      start          s3  round 2, with judge feedback
   65  worker      done           s3  attempt 1, confidence 0.82
   70  judge       accept         s2  [llm] score 0.95. On topic and specific.
   70  judge       accept         s4  [llm] score 0.95. On topic and specific.
   71  judge       accept         s3  [llm] score 0.95. On topic and specific.
   71  judge       verdict            accept after round 2
   72  synthesizer complete           0 gap(s)
```

Model usage (simulated tokens):

| role | calls | failed | input tokens | output tokens |
|---|---|---|---|---|
| planner | 2 |  | 207 | 164 |
| worker | 7 | 1 | 1,671 | 972 |
| judge | 5 |  | 1,438 | 71 |
| coverage | 2 |  | 171 | 18 |
| synthesizer | 1 |  | 915 | 145 |
| **total** | **17** | 1 | 4,402 | 1,370 |

Final answer:

```text
Answer to: Should a 12 person startup move its backend from Heroku to AWS, Fly.io or Render this quarter?

[Cost comparison] Cost comparison does not block the move if it is handled in phase one.
[Migration effort] Migration effort does not block the move if it is handled in phase one.
[Operational risk] Operational risk does not block the move if it is handled in phase one.
[Compliance and data residency] Compliance and data residency does not block the move if it is handled in phase one.

Recommendation: proceed with a phased migration, revalidating costs before committing.
```
