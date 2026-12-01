# Migration plan draft

Illustrative notes for the demo. All figures are invented.

The riskiest step is the Postgres cutover, which needs a maintenance window of about two hours.
Two engineers for three weeks covers the move to Render or Fly.io.
Moving to AWS adds an estimated two weeks for infrastructure as code.
Background workers can move first because they do not hold user sessions.
A rollback plan keeps the Heroku app warm for one week after the cutover.
