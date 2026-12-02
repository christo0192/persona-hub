# "The model subscription is locked"

Use this when the model subscription hit its usage limit or the account was locked: analysis
stops, everything else keeps working.

## What people see

- On a call or a lead: "Analysis delayed: AI capacity is paused", with the time the call was
  queued. Lead lists, statuses, owners, promises and everything already analysed keep working.
- The page header's data line shows calls waiting.
- The Ops page (admins) shows the model as paused, until when, and the queue growing.
- The hourly cron alert says "the model health check is failing" and adds that the model is
  paused, if Fly passes the worker's `/healthz` body on ([alerts.md](alerts.md), "Data age").

## What the worker already does by itself

- On a limit or lock message it stops claiming calls, marks waiting calls delayed, and pauses
  for 30 minutes; then it tries one call. Each failed try doubles the pause, up to 4 hours.
- No call is lost: every call stays in the queue until it is analysed or skipped with a reason.
- After the lock lifts, the newest calls go first, and the backlog drains at a limited rate.

## What to do

1. Look at the Ops page: is the model paused, since when, and what does the health line say
   (`limited` = usage limit; `auth` = not logged in, which is [model-cli-login.md](model-cli-login.md))?
2. Check the subscription's account in a browser for the stated reset time.
3. Tell the sales leads that analysis is delayed and when it should come back. Nothing else is
   affected.
4. When the reset time has passed, press **Resume queue** on the Ops page once. Within 15
   minutes the health line should be healthy and the queue should go down.
5. Write the event down (date, how long). The design's rule: if a limit happens more than once
   in two weeks, more than 10% of a week's calls wait over 2 hours, or a lock lasts longer than
   one working day, the subscription is not enough and the owner decides what changes.

## What not to do

- Do not press Resume queue again and again: each try counts against the same limit.
- Do not log in with another account or a personal API key, and do not change the model or its
  effort, without the owner's decision.
- Do not raise the number of job slots or restart the machine to "unstick" it: the pause is
  stored in the database and survives restarts, on purpose.
- Do not clear or delete waiting jobs.
- Do not run the model CLI by hand to test it with real call text.
