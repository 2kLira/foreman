# Scenarios

Every trace on this page was produced by `python scripts/gen_scenario_docs.py`,
which runs the real graph with the offline `ScriptedLLM`. Nothing here is hand
written except the commentary. Timings are milliseconds since the run started;
backoff is shortened to 50 ms so the demo is fast.

All scenarios share one task and one initial plan, only the injected failure changes:

> Should a 12 person startup move its backend from Heroku to AWS, Fly.io or Render this quarter?

| id | subtask |
|----|---------|
| s1 | Cost comparison |
| s2 | Migration effort |
| s3 | Operational risk |


## Summary

| scenario | verdict | rounds | subtasks | worker runs | model attempts | gaps |
|---|---|---|---|---|---|---|
| [happy_path](#happy_path) | accept | 1 | 3 | 3 | 3 | none |
| [transient_retry](#transient_retry) | accept | 1 | 3 | 3 | 5 | none |
| [judge_rejects](#judge_rejects) | accept | 2 | 3 | 4 | 4 | none |
| [off_topic](#off_topic) | accept | 2 | 3 | 4 | 4 | none |
| [replan](#replan) | accept | 2 | 4 | 4 | 4 | none |
| [degraded](#degraded) | give_up | 3 | 3 | 5 | 11 | Migration effort |
| [chaos](#chaos) | accept | 2 | 4 | 6 | 7 | none |

## happy_path

**Everything works first time.** Three workers run in parallel, the judge accepts all three in one round.

The baseline. Note the three workers start within a millisecond of each other: they are dispatched with `Send` in one superstep and LangGraph runs them concurrently. The judge runs exactly once, after all three have returned.

Run it: `foreman demo happy_path`

```text
    2  planner     plan          s1:Cost comparison, s2:Migration effort, s3:Operational risk
    3  worker      start     s1  round 1
    3  worker      done      s1  attempt 1, confidence 0.82
    4  worker      start     s3  round 1
    4  worker      done      s3  attempt 1, confidence 0.82
    4  worker      start     s2  round 1
    4  worker      done      s2  attempt 1, confidence 0.82
    5  judge       accept    s1  [llm] score 0.95. On topic and specific.
    5  judge       accept    s2  [llm] score 0.95. On topic and specific.
    5  judge       accept    s3  [llm] score 0.95. On topic and specific.
    5  judge       verdict       accept after round 1
    5  synthesizer complete      0 gap(s)
```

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

The retry is invisible to the judge. s1 and s3 finish immediately while s2 backs off 50 ms, then 100 ms, then succeeds. The round still counts as 1 because a timeout says nothing about quality, so it should not cost a review cycle.

Run it: `foreman demo transient_retry`

```text
    1  planner     plan          s1:Cost comparison, s2:Migration effort, s3:Operational risk
    2  worker      start     s1  round 1
    2  worker      done      s1  attempt 1, confidence 0.82
    3  worker      start     s3  round 1
    3  worker      done      s3  attempt 1, confidence 0.82
    3  worker      start     s2  round 1
    3  worker      retry     s2  attempt 1 failed (upstream timeout after 30s (call #1)); backoff 50ms
   53  worker      retry     s2  attempt 2 failed (upstream timeout after 30s (call #2)); backoff 100ms
  153  worker      done      s2  attempt 3, confidence 0.82
  154  judge       accept    s1  [llm] score 0.95. On topic and specific.
  154  judge       accept    s2  [llm] score 0.95. On topic and specific.
  154  judge       accept    s3  [llm] score 0.95. On topic and specific.
  154  judge       verdict       accept after round 1
  155  synthesizer complete      0 gap(s)
```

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

The hard rules catch the bad answer before any model is asked to review it, which is free and deterministic. The list of violations travels back to the worker as feedback. s1 and s3 are not rerun; their round 1 results are reused as is.

Run it: `foreman demo judge_rejects`

```text
    1  planner     plan          s1:Cost comparison, s2:Migration effort, s3:Operational risk
    2  worker      start     s1  round 1
    2  worker      done      s1  attempt 1, confidence 0.82
    2  worker      start     s3  round 1
    2  worker      done      s3  attempt 1, confidence 0.82
    2  worker      start     s2  round 1
    2  worker      done      s2  attempt 1, confidence 0.30
    3  judge       accept    s1  [llm] score 0.95. On topic and specific.
    3  judge       reject    s2  [rules] score 0.00. Fix before resubmitting: summary too short (17 chars, need 120); summary contains placeholder text; needs at least 2 key points, got 0; no sources cited; confidence 0.30 below 0.6.
    3  judge       accept    s3  [llm] score 0.95. On topic and specific.
    3  judge       verdict       revise after round 1
    3  worker      start     s2  round 2, with judge feedback
    3  worker      done      s2  attempt 1, confidence 0.82
    4  judge       accept    s2  [llm] score 0.95. On topic and specific.
    4  judge       verdict       accept after round 2
    4  synthesizer complete      0 gap(s)
```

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

This answer is long, confident and cites a source, so every hard rule passes. It is caught by the second judge layer (`[llm]` in the trace) because it does not address the subtask. This is why the judge has two layers: rules are cheap, but they cannot read.

Run it: `foreman demo off_topic`

```text
    1  planner     plan          s1:Cost comparison, s2:Migration effort, s3:Operational risk
    2  worker      start     s1  round 1
    2  worker      done      s1  attempt 1, confidence 0.82
    2  worker      start     s2  round 1
    2  worker      done      s2  attempt 1, confidence 0.82
    2  worker      start     s3  round 1
    2  worker      done      s3  attempt 1, confidence 0.90
    3  judge       accept    s1  [llm] score 0.95. On topic and specific.
    3  judge       accept    s2  [llm] score 0.95. On topic and specific.
    3  judge       reject    s3  [llm] score 0.35. Answer does not address 'Operational risk'. Stay on the subtask.
    3  judge       verdict       revise after round 1
    4  worker      start     s3  round 2, with judge feedback
    4  worker      done      s3  attempt 1, confidence 0.82
    4  judge       accept    s3  [llm] score 0.95. On topic and specific.
    4  judge       verdict       accept after round 2
    4  synthesizer complete      0 gap(s)
```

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

Here nothing is wrong with any single answer; the plan itself has a hole. The judge sends control back to the planner with the missing aspect. The planner appends `s4` and only `s4` is dispatched. The first three results are kept.

Run it: `foreman demo replan`

```text
    1  planner     plan          s1:Cost comparison, s2:Migration effort, s3:Operational risk
    2  worker      start     s1  round 1
    2  worker      done      s1  attempt 1, confidence 0.82
    2  worker      start     s3  round 1
    3  worker      done      s3  attempt 1, confidence 0.82
    3  worker      start     s2  round 1
    3  worker      done      s2  attempt 1, confidence 0.82
    3  judge       accept    s1  [llm] score 0.95. On topic and specific.
    3  judge       accept    s2  [llm] score 0.95. On topic and specific.
    3  judge       accept    s3  [llm] score 0.95. On topic and specific.
    4  judge       gap           plan misses: compliance and data residency
    4  judge       verdict       replan after round 1
    4  planner     replan        s4:Compliance and data residency
    5  worker      start     s4  round 2
    5  worker      done      s4  attempt 1, confidence 0.82
    5  judge       accept    s4  [llm] score 0.95. On topic and specific.
    5  judge       verdict       accept after round 2
    6  synthesizer complete      0 gap(s)
```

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

The failure never clears. Each round s2 burns its three attempts, the judge records the failure, and after `max_rounds` the verdict becomes `give_up`. The final answer still ships what was verified and names the gap explicitly instead of making something up.

Run it: `foreman demo degraded`

```text
    1  planner     plan          s1:Cost comparison, s2:Migration effort, s3:Operational risk
    2  worker      start     s1  round 1
    2  worker      done      s1  attempt 1, confidence 0.82
    2  worker      start     s3  round 1
    2  worker      done      s3  attempt 1, confidence 0.82
    2  worker      start     s2  round 1
    2  worker      retry     s2  attempt 1 failed (upstream timeout after 30s (call #1)); backoff 50ms
   52  worker      retry     s2  attempt 2 failed (upstream timeout after 30s (call #2)); backoff 100ms
  153  worker      exhausted s2  3 attempts, last error: upstream timeout after 30s (call #3)
  154  judge       accept    s1  [llm] score 0.95. On topic and specific.
  154  judge       reject    s2  [worker] score 0.00. Worker failed: upstream timeout after 30s (call #3)
  154  judge       accept    s3  [llm] score 0.95. On topic and specific.
  154  judge       verdict       revise after round 1
  154  worker      start     s2  round 2, with judge feedback
  154  worker      retry     s2  attempt 1 failed (upstream timeout after 30s (call #4)); backoff 50ms
  204  worker      retry     s2  attempt 2 failed (upstream timeout after 30s (call #5)); backoff 100ms
  305  worker      exhausted s2  3 attempts, last error: upstream timeout after 30s (call #6)
  305  judge       reject    s2  [worker] score 0.00. Worker failed: upstream timeout after 30s (call #6)
  305  judge       verdict       revise after round 2
  306  worker      start     s2  round 3, with judge feedback
  306  worker      retry     s2  attempt 1 failed (upstream timeout after 30s (call #7)); backoff 50ms
  356  worker      retry     s2  attempt 2 failed (upstream timeout after 30s (call #8)); backoff 100ms
  456  worker      exhausted s2  3 attempts, last error: upstream timeout after 30s (call #9)
  457  judge       reject    s2  [worker] score 0.00. Worker failed: upstream timeout after 30s (call #9)
  457  judge       verdict       give_up after round 3
  457  synthesizer partial       1 gap(s)
```

Final answer:

```text
Answer to: Should a 12 person startup move its backend from Heroku to AWS, Fly.io or Render this quarter?

[Cost comparison] Cost comparison does not block the move if it is handled in phase one.
[Operational risk] Operational risk does not block the move if it is handled in phase one.

Not covered with enough confidence: Migration effort. Treat the recommendation as partial.
```

## chaos

**Several things go wrong at once.** s1 times out once, s2 is sloppy, s3 is off topic, and the plan is missing a subtask. Each failure is routed to the mechanism built for it.

Four different failures in one run, each handled by its own mechanism: the timeout is absorbed by the worker retry, the sloppy answer by the rules, the off topic answer by the LLM review, and the missing subtask by a replan. Rejected work and the new subtask run together in round 2.

Run it: `foreman demo chaos`

```text
    1  planner     plan          s1:Cost comparison, s2:Migration effort, s3:Operational risk
    2  worker      start     s1  round 1
    2  worker      retry     s1  attempt 1 failed (upstream timeout after 30s (call #1)); backoff 50ms
    2  worker      start     s2  round 1
    2  worker      done      s2  attempt 1, confidence 0.30
    4  worker      start     s3  round 1
    4  worker      done      s3  attempt 1, confidence 0.90
   52  worker      done      s1  attempt 2, confidence 0.82
   53  judge       accept    s1  [llm] score 0.95. On topic and specific.
   53  judge       reject    s2  [rules] score 0.00. Fix before resubmitting: summary too short (17 chars, need 120); summary contains placeholder text; needs at least 2 key points, got 0; no sources cited; confidence 0.30 below 0.6.
   53  judge       reject    s3  [llm] score 0.35. Answer does not address 'Operational risk'. Stay on the subtask.
   53  judge       gap           plan misses: compliance and data residency
   53  judge       verdict       replan after round 1
   54  planner     replan        s4:Compliance and data residency
   55  worker      start     s2  round 2, with judge feedback
   55  worker      done      s2  attempt 1, confidence 0.82
   56  worker      start     s4  round 2
   56  worker      done      s4  attempt 1, confidence 0.82
   56  worker      start     s3  round 2, with judge feedback
   56  worker      done      s3  attempt 1, confidence 0.82
   57  judge       accept    s2  [llm] score 0.95. On topic and specific.
   57  judge       accept    s3  [llm] score 0.95. On topic and specific.
   57  judge       accept    s4  [llm] score 0.95. On topic and specific.
   57  judge       verdict       accept after round 2
   57  synthesizer complete      0 gap(s)
```

Final answer:

```text
Answer to: Should a 12 person startup move its backend from Heroku to AWS, Fly.io or Render this quarter?

[Cost comparison] Cost comparison does not block the move if it is handled in phase one.
[Migration effort] Migration effort does not block the move if it is handled in phase one.
[Operational risk] Operational risk does not block the move if it is handled in phase one.
[Compliance and data residency] Compliance and data residency does not block the move if it is handled in phase one.

Recommendation: proceed with a phased migration, revalidating costs before committing.
```
