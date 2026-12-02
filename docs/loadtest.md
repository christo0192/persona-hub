# Load test of the read functions

> **Measured at 5% of the default volume (4,000 invented leads). The full-volume (about 80,000
> leads) and double-volume runs have not been done.** Everything said about full volume below is
> a projection from the 5% run, labelled as such. The commands for the full run are at the end.

The tool is in `tools/loadtest/` (README, "Load test"). Every row in these databases is invented:
"Load Advisor 017", example.test emails, lead ids `L0000001` and up, sentences of made-up words.

## Target

95% of calls under 300 ms, applied here to every read the app makes (the target was set for
`list_leads` and `home_counts`, the calls that compute stage and to-dos for every lead in scope
on each request).

## What was run

Volume: the generator's defaults at `--scale 0.05`, seed 1, `--today 2026-12-02`:

| Rows | 5% run | Default (full volume) |
|---|---|---|
| Leads | 4,000 (most of them in the not-interested bucket; 15% with an owner name that has no HR row; a few owners with very many leads) | 80,000 |
| People | 2 heads, 8 managers, 50 advisors, 150 who left; 3 leadership, 1 admin (64 app users) | same |
| Calls / activity events | 13,023 / 18,524 | about 260,000 / 370,000 |
| Analysed leads (card, persona, items, exchanges) | 1,000 | about 20,000 |
| Promises (40% open; 60% without a stated due date) | 1,524 | about 30,000 |
| Access log / rate counters | 517,000 / 83,000 (92 and 3 days of 64 users) | same (they depend on users, not leads) |

Users timed: an advisor with few leads (`pa_few`, 3 leads in scope), the advisor with the most
leads (`pa_many`, 690), the manager with the most team leads (`manager`, 1,022), leadership and
admin (3,965: every lead not removed).

Mix, per screen, as `web/src/api` and the pages call it: shell (`me`, `data_freshness`), home
(`home_counts`, `home_breakdown`, the 25-row to-do queue), Leads (`lead_filter_options` with and
without a pod, `list_leads` default and each sort, stage and promise filters, one pod, one
advisor, "load more" pages 2 and 10), My leads (the four working buckets), search (a common word,
a rare word, a lead id, part of an id), recent calls (first and next page), personas
(`personas`, `persona_page`, one persona's 25 leads), lead page (`open_lead` for a lead with few
and with many calls, the next activity page, `call_card`) and admin (`admin_ops_status`,
`admin_access_log`, `admin_unmatched_owners`).

Each call runs as role `authenticated` with the request claims set the way PostgREST sets them,
one committed transaction per call, so the access-log row and the rate counter each read writes
are inside the time. Warm runs repeat the whole mix round robin (22 passes before the fix, 60
after). Cold runs evict this database's pages from shared buffers and open a new connection
before each call (3 per call type and user). The rate limits are raised in the test database
only, so repeated runs are not refused; the cost of the check does not depend on the limit.

## Environment, and what it does and does not tell us

A busy Windows 11 PC (8 logical CPUs, 16 GB RAM, most of it in use), the project-local
PostgreSQL 17.11 shared with other test runs that were running at the same time: `shared_buffers`
128 MB, `work_mem` 4 MB, JIT on, `fsync` and `synchronous_commit` off. Client and server on the
same machine, so no network.

It tells us: which calls scale with what (all leads in scope, all open promises, all calls), the
plan shapes, and the relative cost of each call and of the fix.

It does not tell us: the hosted latency (each request also crosses the network, tens of
milliseconds from the users to the region); the behaviour of a small hosted instance with 1 GB of
memory and fewer, slower cores, where CPU-bound calls (leadership lists, home breakdown, filter
options) will be slower and cold reads more frequent; commits with `fsync` on (each read commits
one access-log row and one counter update, so slightly slower there); and many users at once (one
client here). Likely better on the hosted instance: no other test suites competing for the same
CPU and disk.

## Results

### Before and after the fix: p95 in ms, warm (target 300)

| Screen | Call | pa_few | pa_many | manager | leadership | admin |
|---|---|---|---|---|---|---|
| shell | data_freshness | 4.5 → 4.5 | 5.1 → 4.0 | 5.1 → 4.5 | 4.3 → 4.3 | 10 → 5.5 |
| shell | me | 7.8 → 6.9 | 6.3 → 5.8 | 6.0 → 6.1 | 6.0 → 5.7 | 7.1 → 5.9 |
| home | home_breakdown | **537** → 23 | **553** → 27 | **631** → 31 | **697** → 64 | **567** → 65 |
| home | home_counts | **499** → 16 | **523** → 17 | **561** → 18 | **540** → 28 | **507** → 27 |
| home | list_leads today queue | **568** → 17 | **566** → 25 | **516** → 28 | **581** → 47 | **531** → 42 |
| leads | lead_filter_options | **614** → 17 | **548** → 26 | **584** → 31 | **577** → 80 | **532** → 75 |
| leads | lead_filter_options one pod |  |  |  | **624** → 70 | **559** → 72 |
| leads | list_leads default | **543** → 16 | **547** → 39 | **530** → 34 | **629** → 67 | **547** → 63 |
| leads | list_leads load more (page 10) |  | **643** → 32 | **522** → 34 | **543** → 66 | **579** → 67 |
| leads | list_leads load more (page 2) |  | **573** → 31 | **525** → 35 | **664** → 65 | **551** → 74 |
| leads | list_leads one advisor |  |  |  | **582** → 30 | **545** → 32 |
| leads | list_leads one pod |  |  |  | **632** → 34 | **498** → 49 |
| leads | list_leads promises due | **556** → 17 | **522** → 22 | **517** → 25 | **499** → 53 | **602** → 45 |
| leads | list_leads sort entry_date | **553** → 18 | **498** → 31 | **578** → 36 | **639** → 72 | **571** → 66 |
| leads | list_leads sort last_call | **485** → 17 | **537** → 33 | **584** → 34 | **729** → 66 | **535** → 62 |
| leads | list_leads sort lead_id | **494** → 17 | **537** → 32 | **583** → 33 | **579** → 60 | **568** → 63 |
| leads | list_leads stage going_quiet | **555** → 16 | **610** → 27 | **519** → 28 | **533** → 45 | **662** → 45 |
| my leads | list_leads my leads | **593** → 17 | **575** → 30 | **557** → 36 | **546** → 56 | **587** → 60 |
| search | search common word | 15 → 9.2 | 29 → 34 | 27 → 26 | 47 → 38 | 43 → 40 |
| search | search lead id | 9.1 → 8.5 | 12 → 12 | 13 → 14 | 54 → 22 | 24 → 22 |
| search | search part of an id | 8.9 → 9.3 | 17 → 16 | 16 → 17 | 29 → 26 | 25 → 30 |
| search | search rare word | 9.0 → 8.5 | 9.4 → 12 | 13 → 12 | 24 → 24 | 22 → 22 |
| calls | recent_calls | 65 → 4.2 | 12 → 21 | 11 → 24 | 27 → 10 | 11 → 9.3 |
| calls | recent_calls next page |  | 11 → 18 | 9.6 → 24 | 11 → 8.9 | 8.5 → 10 |
| personas | list_leads one persona | 9.2 → 9.2 | **508** → 25 | **535** → 26 | **593** → 40 | **548** → 41 |
| personas | persona_page | 57 → 32 | 44 → 36 | 34 → 34 | 57 → 38 | 37 → 34 |
| personas | personas | 14 → 8.9 | 11 → 10 | 10 → 10 | 18 → 14 | 14 → 13 |
| lead page | call_card | 5.1 → 3.3 | 4.2 → 3.4 | 3.6 → 3.7 | 5.8 → 3.3 | 3.9 → 3.5 |
| lead page | lead_activity next page |  | 7.3 → 6.8 | 7.7 → 6.2 | 7.4 → 6.0 | 6.2 → 7.1 |
| lead page | open_lead few calls | 7.8 → 6.0 | 7.6 → 5.9 | 7.1 → 5.8 | 11 → 5.8 | 12 → 6.3 |
| lead page | open_lead many calls | 5.2 → 5.4 | 14 → 11 | 12 → 11 | 24 → 10 | 12 → 10 |
| admin | admin_access_log |  |  |  |  | 14 → 15 |
| admin | admin_ops_status |  |  |  |  | 133 → 123 |
| admin | admin_unmatched_owners |  |  |  |  | 8.3 → 7.2 |

Bold: over the target. Empty: the call is not made for that user (pod and advisor filters are
leadership and admin only; "load more" needs more than one page). Before the fix, 73 of the 145
call types and users were over the target, at only 5% of the volume; after it, none.

### After the fix: p50 / p95 / p99 / max in ms, warm

| Screen | Call | pa_few | pa_many | manager | leadership | admin |
|---|---|---|---|---|---|---|
| home | home_breakdown | 17 / 23 / 28 / 30 | 20 / 27 / 28 / 29 | 25 / 31 / 51 / 76 | 52 / 64 / 67 / 69 | 51 / 65 / 74 / 77 |
| home | home_counts | 11 / 16 / 17 / 17 | 13 / 17 / 18 / 20 | 14 / 18 / 20 / 20 | 20 / 28 / 29 / 30 | 20 / 27 / 38 / 48 |
| home | list_leads today queue | 13 / 17 / 18 / 20 | 19 / 25 / 34 / 35 | 21 / 28 / 30 / 30 | 35 / 47 / 114 / 189 | 34 / 42 / 45 / 47 |
| leads | lead_filter_options | 12 / 17 / 21 / 21 | 20 / 26 / 87 / 88 | 25 / 31 / 43 / 59 | 58 / 80 / 123 / 137 | 59 / 75 / 101 / 108 |
| leads | list_leads default | 13 / 16 / 17 / 17 | 25 / 39 / 57 / 58 | 28 / 34 / 40 / 45 | 54 / 67 / 76 / 76 | 53 / 63 / 67 / 69 |
| leads | list_leads load more (page 10) |  | 24 / 32 / 37 / 43 | 28 / 34 / 36 / 38 | 53 / 66 / 76 / 85 | 54 / 67 / 90 / 115 |
| my leads | list_leads my leads | 13 / 17 / 21 / 24 | 22 / 30 / 32 / 34 | 26 / 36 / 39 / 41 | 45 / 56 / 63 / 72 | 44 / 60 / 75 / 78 |
| search | search common word | 6.7 / 9.2 / 15 / 17 | 21 / 34 / 42 / 46 | 22 / 26 / 32 / 36 | 30 / 38 / 51 / 61 | 30 / 40 / 54 / 61 |
| calls | recent_calls | 3.1 / 4.2 / 5.3 / 5.4 | 14 / 21 / 34 / 35 | 18 / 24 / 32 / 42 | 7.3 / 10 / 24 / 25 | 7.0 / 9.3 / 24 / 26 |
| personas | persona_page | 26 / 32 / 39 / 47 | 27 / 36 / 51 / 51 | 27 / 34 / 43 / 54 | 28 / 38 / 48 / 51 | 28 / 34 / 66 / 88 |
| lead page | open_lead many calls | 3.7 / 5.4 / 12 / 13 | 8.1 / 11 / 19 / 20 | 8.3 / 11 / 22 / 38 | 7.9 / 10 / 18 / 20 | 8.3 / 10 / 24 / 28 |
| admin | admin_ops_status |  |  |  |  | 89 / 123 / 130 / 130 |

The harness prints the full table for every call type (`--out` keeps it as JSON).

### Cold, through PostgREST, the writes and the prune (after the fix)

- **Cold** (this database's pages evicted from shared buffers, new connection, operating-system
  file cache still warm): 67 to 300 ms for `home_counts`, `home_breakdown`, `list_leads`,
  `lead_filter_options`, `open_lead` and search, one outlier at 418 ms (`open_lead` for the
  advisor with few leads). Most of that is the new connection's first use of each function and
  table, not reading data. Before the fix the same calls took 90 to 465 ms cold.
- **Through PostgREST** (the dev stack's pinned binary, its own ports, 30 calls each): p50 / p95
  of 9 / 12 ms (`home_counts`), 12 / 17 ms (`list_leads`) and 5 / 9 ms (`open_lead`) for the
  advisor with few leads; 20 / 25, 47 / 58 and 8 / 10 ms for leadership. The HTTP layer adds
  nothing measurable on one machine; it is cheaper than this harness's three round trips a call.
- **The writes every read makes**, each alone with the tables at their steady size
  (83,000 counters, 520,000 log rows): the rate-counter upsert and sum p50 0.4 ms, p95 0.7 ms;
  the access-log insert p50 0.3 ms, p95 0.6 ms.
- **The nightly prune** (`worker.prune_retention()`, rolled back so it can repeat): 24 to 174 ms
  before and 31 to 54 ms after (the migration does not touch it; the spread is noise) for about
  23,000 log rows, 27,000 counters and 59 old cards.

## What was slow, and the fix

**Why.** `list_leads`, `home_counts`, `home_breakdown` and `lead_filter_options` each start from
the same open-promise aggregate: for every open, unmarked promise **in the whole database**, the
due date (the stated date, or 2 working days after the day it was made). The default date came
from `private.add_working_days`, which joined a 74-day generated series to the whole working-day
calendar (about 2,500 rows) on every call: about 0.35 ms each, once per promise. So every one of
these calls, for every user, paid for every open promise in the database; an advisor with three
leads waited as long as leadership. The captured plans (`auto_explain`, ANALYZE, BUFFERS, so with
its own overhead) show the aggregate taking 230 to 290 ms of a call, almost all of it inside
`add_working_days`. Open
promises only accumulate (a promise on a lead that goes quiet stays open), so this grows every
month regardless of who is asking.

`recent_calls` read every call newest first and kept those on leads in the caller's scope: quick
for leadership, but for an advisor with three leads it read nearly every call before finding 51.

**The fix**, `supabase/migrations/20261204000900_read_performance.sql` (down file in
`supabase/migrations_down/`):

- `private.add_working_days` walks the days one calendar lookup at a time: same window, same
  rule for days missing from the calendar, same order, same errors; about 0.03 ms a call.
- `private.open_promise_due()`: the open-promise aggregate, working out the default due date once
  per distinct day the promises were made instead of once per promise. The four api functions
  read it; every other line of them is unchanged.
- `api.recent_calls`: when the caller is not leadership or admin and has fewer than 2,000 leads,
  it starts from those leads (each lead's newest 51 calls through `call_lead_started_idx`, then
  the newest 51 of those). Leadership, admin and larger scopes keep the original query.

**Why it cannot change a result**, and how that is checked (`db/tests/test_read_performance.py`):
the old text of `add_working_days` is loaded next to the new one and both are compared over about
7,400 days and n values (before, inside and after the calendar, holidays, working Saturdays,
deleted calendar days, n from 0 to 366) plus the error cases; the new aggregate is compared with
the old expression; and on one database (generated data, and separately the dev seed) every read
in the mix is called for all five users with the old function texts, then the migration is
applied and the same reads are called again, the JSON compared byte for byte. That includes every
list walked to its last page in four sorts and seven filters, and recent calls page by page, with
130 calls sharing one start time so ties in the sort key fall on page boundaries. The order of
recent calls is total (`call_id` breaks ties), so the newest 51 of each lead's newest 51 are the
newest 51 overall.

**Trade-off.** For the advisor and the manager with 690 and 1,022 leads, `recent_calls` went from
about 9 to about 15–19 ms p50: their scopes are under the 2,000-lead switch, where the old query
happened to be cheaper at this volume. At full volume the old query's cost for a small scope grows
with the whole call table, which is why the switch is there.

## Projection to full volume (not measured)

These are linear extrapolations from the 5% run and have not been checked. With the fix:

- **Leadership and admin `list_leads`, `home_breakdown`, `lead_filter_options`**: each computes
  the stage and to-do state for every lead in scope, sorts them and counts them, on every call.
  At 5% that is about 10 µs a lead above a 13 ms base; at 80,000 leads that projects to roughly
  0.6 to 1 s, **over the target**. JIT compilation may add to it once the plans are that big
  (it did not start at 5%).
- **Leadership `home_counts`**: about 2 µs a lead, so about 0.2 s: near the target.
- **Advisors and managers**: these functions still read every lead to apply the scope (the scope
  test is not indexable), and the open-promise aggregate covers every open promise. The advisor
  with three leads projects to tens of milliseconds; an advisor or manager with ten thousand
  leads to about 0.2 to 0.3 s for lists and filter options, near or over the target.
- **`recent_calls`** for scopes over 2,000 leads uses the original query, which is fast when the
  scope's calls are spread over time and slower for a scope whose calls are all old.
- **Search** for a common word reads every lead and every searchable card; it projects to a few
  hundred milliseconds for leadership.

## Options not built (decisions for the owner)

None of these is built, because each changes what users see or when, or a rule of the design.

| Option | Expected gain | Cost |
|---|---|---|
| Store each lead's stage, to-do state and sort key on a schedule (for example every few minutes and after each sync), indexed | Leadership lists, filter options and home breakdown read an index instead of computing every lead: from a projected second or so to tens of milliseconds | Stage and "calls to make today" can be minutes old; the midnight change of "today" and a promise falling due show late; one more scheduled job and its failure mode |
| Cache home counts, home breakdown and filter options per user for a short time | Repeat visits to Home and Leads cost nothing | Counts can lag behind the list by the cache time; invalidation on every sync |
| An approximate total for leadership lists ("over 1,000") instead of an exact count | The sorts other than priority could stop early | The leads page shows a less exact number |
| Turn JIT off for the api functions or the API role | Avoids compile time on the largest leadership plans if it appears at full volume (not measured) | Changes the "search_path only" rule for api functions, or a database setting on the hosted project |
| A larger hosted instance | More CPU for the leadership calls | Monthly cost |
| An indexable scope pre-filter (owner or manager) inside each list query, as `recent_calls` now does | Advisor and manager calls stop reading every lead | Result-identical and could be built; not built because the 5% run does not show it is needed. First candidate if the full run shows advisor or manager calls over the target |

## Size

Measured at 5% (4,000 leads) and projected linearly to full volume. The projection assumes the
same rows per lead and does not include write-ahead log or bloat from updates.

| Table | 5% measured, MB | Full volume projected, MB | Bytes a row, incl. indexes |
|---|---|---|---|
| access_log (92 days, 64 users) | 106.7 | 107 (depends on users and days, not leads) | about 210 |
| rate_counter (3 days) | 11.3 | 11 | about 140 |
| lead_insight | 6.5 | 130 | about 6,500 (card, search vector and its index) |
| approach_stat (30 days of statistics) | 5.7 | 6 | about 150 |
| activity_event | 4.1 | 82 | about 220 |
| call | 3.7 | 74 | about 290 |
| lead | 2.3 | 46 | about 600 |
| lead_item | 2.1 | 42 | about 350 |
| objection_exchange | 1.1 | 22 | about 570 |
| call_analysis, india_lead_id, promise, analysis_job, transcript_seen, lead_persona, history | 3.5 | 70 | |
| **Database** | **about 165** | **about 600** (and about 1,100 at double volume) | |

Growth a month is the rows a month times these bytes a row: for example, every 10,000 new leads
with their calls, events and analysis add about 60 MB, and every 100,000 access-log rows about
21 MB until the 90-day prune holds the log flat.

## Running the full test

Needs about 2.5 GB free for the full volume (the generator refuses below that), more for double.
Run one at a time, with nothing else heavy running on the machine.

```powershell
.venv\Scripts\python tools/loadtest/loadgen.py --name hub_load --scale 1        # add real-shape flags here
.venv\Scripts\python tools/loadtest/loadsize.py --name hub_load
.venv\Scripts\python tools/loadtest/loadbench.py --name hub_load --label after --reps 60 --min-passes 10 `
    --budget-min 25 --depth 20 --cold 5 --http --out .loadtest/full_after.json
.venv\Scripts\python tools/loadtest/loadgen.py --name hub_load --drop
# double volume: the same with --scale 2
```

For the "before" numbers on the same database, apply the down file of
`20261204000900_read_performance` to it before the bench run, then the migration again
(`tools/pgtest/pgtest.py`'s `apply_files`). A real shape is passed only as flags (`--leads`,
`--advisors`, `--exited`, `--matched-owners`, `--unmatched-share`, `--unmatched-owners`,
`--bucket-shares`, `--enrolled-share`, `--india-ratio` and the rest, see `--help`), never written
into a file.
