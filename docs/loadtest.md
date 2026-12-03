# Load test of the read functions

> **Measured at full volume (about 80,000 invented leads) and at double volume**, on a rented
> 8-CPU Linux machine, in two database configurations: "small", held close to the hosted free
> instance, and "roomy", the machine as it is. The code measured is commit `59011fb`. Two changes
> came after it and are not in the main tables: the call table now keeps only calls that
> connected by default, and the lead page's `api.open_lead` gained a skill-gap comparison (its
> re-timing is at the end of "Results"). The 5% run that found and fixed the open-promise
> problem is kept as history at the end.

The tool is in `tools/loadtest/` (README, "Load test"). Every row in these databases is invented:
"Load Advisor 017", example.test emails, lead ids `L0000001` and up, sentences of made-up words.

## Target

95% of calls under 300 ms, applied here to every read the app makes (the target was set for
`list_leads` and `home_counts`, the calls that compute stage and to-dos for every lead in scope
on each request).

## In short

- **Advisors and managers are under the target at full volume** in both configurations: their
  slowest call (`lead_filter_options` for the manager with about 22,000 leads) has a p95 of about
  200 ms. The lead page, search, recent calls, personas and the shell are far under it.
- **Leadership and admin lists are over it**: `list_leads` in every sort and page about 350 to
  390 ms p95, `home_breakdown` about 380 to 390 ms, `lead_filter_options` about 520 to 550 ms,
  and the admin-only `admin_ops_status` about 740 ms. 20 of 147 call types and users are over in
  the small configuration, 21 in the roomy one.
- **The small configuration is as fast as the roomy one.** These calls are CPU work on one core
  over every lead in scope; the tables they read fit in 128 MB of shared buffers, and no plan
  used a parallel worker or JIT. More memory or more cores does not make one call faster.
- **Everything doubles at double volume**: the leadership lists go to about 700 to 850 ms, filter
  options to about 1 s, and the manager's lists cross the target (34 over).
- **Size**: the full-volume invented database is about 516 MB (492 MiB), right at the free
  plan's 500 MB. Its shape is not production's (see "Size"), but the bytes per row are what to scale by.

## What was run

Volume: the generator at `--scale 1` (and `--scale 2`), seed 1, `--today 2026-12-02`, with a
real shape passed as command-line flags only: about 80,000 invented leads, 240,000 calls (every
dial, about 3.2 per lead), 344,000 activity events, 19,000 analysed leads (card, persona, items,
exchanges, per-call analyses), 28,000 promises, 530,000 access-log rows and 85,000 rate counters
over 67 days. Generation took 51 s at full volume and 100 s at double volume (roomy
configuration, all 8 CPUs).

Users timed (the bench picks them): an advisor with few leads (`pa_few`, about 130 leads in
scope), the advisor with the most leads (`pa_many`, about 12,000), the manager with the most team
leads (`manager`, about 22,000), leadership and admin (every lead not removed). At double volume
the scopes double.

Mix, per screen, as `web/src/api` and the pages call it: shell (`me`, `data_freshness`), home
(`home_counts`, `home_breakdown`, the 25-row to-do queue), Leads (`lead_filter_options` with and
without a pod, `list_leads` default and each sort, stage and promise filters, one pod, one
advisor, "load more" pages 2 and 20), My leads, search (a common word, a rare word, a lead id,
part of an id), recent calls (first and next page), personas (`personas`, `persona_page`, one
persona's 25 leads), lead page (`open_lead` for a lead with few and with many calls, the next
activity page, `call_card`) and admin (`admin_ops_status`, `admin_access_log`,
`admin_unmatched_owners`).

Each call runs as role `authenticated` with the request claims set the way PostgREST sets them,
one committed transaction per call, so the access-log row and the rate counter each read writes
are inside the time. The rate limits are raised in the test database only.

**Sample counts are smaller than the 5% run's 60 passes.** The machine was available in windows
of about ten minutes, so each configuration's bench ran in three parts (the two advisors and the
manager; leadership; admin) with 2.5 minutes of warm passes each. Warm samples per call type and
user: 24 to 31 at full volume (roomy 24 to 29, small 24 to 31), 13 to 15 at double volume. With
that many samples p95 is close to the second-slowest call, so read single-digit differences as
noise. Cold: 3 per call type and user; cold for the operating system too: 2; through PostgREST:
30; the read-caused writes: 200 each; the prune: 3.

## Environment, and what it does and does not tell us

One rented Linux machine: 8 dedicated vCPUs, 16 GB of memory, a local NVMe-backed volume.
PostgreSQL 17.11 (the repo's pinned embedded build), run as an unprivileged user on 127.0.0.1;
the bench client on the same machine, so no network. `fsync`, `synchronous_commit` and
`full_page_writes` on, JIT at its default (on), `work_mem` 4 MB unless stated.

| | small | roomy |
|---|---|---|
| CPUs for Postgres | 2 (`taskset -c 0,1`; the client ran on the other 6) | all 8 |
| `shared_buffers` / `effective_cache_size` | 128 MB / 384 MB | 2 GB / 4 GB |
| `work_mem` / `maintenance_work_mem` | 2 MB / 32 MB | 4 MB / 64 MB |
| `max_parallel_workers_per_gather` / `max_parallel_workers` / `max_worker_processes` | 1 / 2 / 6 | 2 / 8 / 8 |
| Memory | Postgres in its own memory cgroup limited to 512 MB, which counts its share of the file cache as well as its processes | no limit |

What the small configuration could and could not hold to the hosted instance:

- **Held**: two CPUs, the memory settings, a 512 MB ceiling on Postgres's processes plus the file
  cache charged to them (peak use during the bench 429 MB, almost all of it cache; no
  out-of-memory kill and no failed allocation), and the durability settings.
- **Not held**: the speed of a core. These were two dedicated cores of a fast machine; a shared
  2-core instance gets slower cores and shares them with neighbours, and every over-target call
  here is CPU-bound on one core, so expect those calls to be slower there, by an amount this test
  cannot tell. The disk: a local NVMe volume here, network storage with an I/O allowance there,
  so reads from disk (cold starts, the temp files these plans write) cost more there. Memory
  around Postgres: the hosted instance's 0.5 GB also holds the operating system and the platform's
  own processes, so Postgres gets less than the 512 MB here. The network: each hosted request
  also crosses tens of milliseconds to the region. Concurrency: one client, one call at a time.

## Results at full volume

### p95 in ms, warm, roomy → small (target 300)

| Screen | Call | pa_few | pa_many | manager | leadership | admin |
|---|---|---|---|---|---|---|
| admin | admin_access_log |  |  |  |  | 3.6 → 3.8 |
| admin | admin_ops_status |  |  |  |  | **760** → **737** |
| admin | admin_unmatched_owners |  |  |  |  | 22 → 22 |
| calls | recent_calls | 5.6 → 7.1 | 9.0 → 9.3 | 7.5 → 7.0 | 4.8 → 5.4 | 4.3 → 4.7 |
| calls | recent_calls next page | 6.4 → 7.0 | 9.0 → 9.3 | 8.0 → 7.3 | 5.7 → 5.5 | 5.3 → 4.5 |
| home | home_breakdown | 82 → 84 | 121 → 119 | 164 → 171 | **417** → **393** | **400** → **376** |
| home | home_counts | 50 → 50 | 72 → 66 | 84 → 76 | 137 → 138 | 134 → 126 |
| home | list_leads today queue | 64 → 68 | 80 → 79 | 87 → 80 | 112 → 105 | 106 → 106 |
| lead page | call_card | 1.7 → 1.6 | 1.6 → 1.9 | 1.5 → 1.8 | 1.8 → 1.6 | 1.6 → 1.7 |
| lead page | lead_activity next page |  | 3.3 → 3.1 | 3.2 → 3.0 | 3.6 → 3.2 | 3.4 → 2.9 |
| lead page | open_lead few calls | 2.7 → 2.7 | 2.7 → 2.6 | 2.3 → 2.3 | 3.8 → 3.3 | 3.7 → 3.4 |
| lead page | open_lead many calls | 2.8 → 3.1 | 4.8 → 4.4 | 5.0 → 4.7 | 5.1 → 4.7 | 4.4 → 4.8 |
| leads | lead_filter_options | 58 → 59 | 122 → 119 | 182 → 198 | **551** → **538** | **532** → **519** |
| leads | lead_filter_options one pod |  |  |  | **533** → **525** | **519** → **551** |
| leads | list_leads default | 69 → 75 | 126 → 125 | 168 → 167 | **386** → **384** | **386** → **371** |
| leads | list_leads load more (page 2) | 68 → 67 | 129 → 128 | 174 → 160 | **394** → **382** | **404** → **376** |
| leads | list_leads load more (page 20) |  | 137 → 138 | 175 → 170 | **381** → **378** | **390** → **388** |
| leads | list_leads one advisor |  |  |  | 112 → 111 | 111 → 128 |
| leads | list_leads one pod |  |  |  | 165 → 156 | 164 → 159 |
| leads | list_leads promises due | 62 → 71 | 73 → 73 | 82 → 78 | 100 → 95 | 97 → 104 |
| leads | list_leads sort entry_date | 67 → 71 | 117 → 122 | 161 → 153 | **409** → **354** | **368** → **351** |
| leads | list_leads sort last_call | 73 → 66 | 121 → 124 | 168 → 164 | **393** → **368** | **385** → **363** |
| leads | list_leads sort lead_id | 67 → 71 | 127 → 120 | 162 → 168 | **367** → **380** | **374** → **356** |
| leads | list_leads stage going_quiet | 63 → 63 | 73 → 76 | 83 → 82 | 117 → 96 | 92 → 97 |
| my leads | list_leads my leads | 69 → 73 | 111 → 115 | 141 → 142 | **313** → **301** | **305** → 290 |
| personas | list_leads one persona | 68 → 63 | 94 → 96 | 114 → 129 | 212 → 196 | 202 → 193 |
| personas | persona_page | 54 → 56 | 57 → 54 | 55 → 61 | 55 → 56 | 54 → 51 |
| personas | personas | 38 → 35 | 42 → 43 | 44 → 46 | 66 → 69 | 64 → 65 |
| search | search common word | 44 → 44 | 72 → 67 | 91 → 95 | 173 → 156 | 165 → 167 |
| search | search lead id | 42 → 43 | 66 → 56 | 75 → 76 | 136 → 142 | 152 → 134 |
| search | search part of an id | 41 → 42 | 68 → 62 | 77 → 78 | 148 → 150 | 135 → 139 |
| search | search rare word | 41 → 40 | 64 → 58 | 74 → 79 | 144 → 142 | 138 → 136 |
| shell | data_freshness | 9.3 → 9.5 | 9.5 → 8.6 | 9.3 → 8.6 | 9.2 → 9.2 | 12 → 8.8 |
| shell | me | 29 → 34 | 32 → 34 | 38 → 32 | 31 → 29 | 30 → 28 |

Bold: over the target. Empty: the call is not made for that user (pod and advisor filters are
leadership and admin only; "load more" needs more than one page).

### p50 in ms, warm, roomy → small

| Screen | Call | pa_few | pa_many | manager | leadership | admin |
|---|---|---|---|---|---|---|
| admin | admin_access_log |  |  |  |  | 3.0 → 3.0 |
| admin | admin_ops_status |  |  |  |  | **698** → **690** |
| admin | admin_unmatched_owners |  |  |  |  | 18 → 18 |
| calls | recent_calls | 4.9 → 5.6 | 7.3 → 8.1 | 5.9 → 6.2 | 4.0 → 4.3 | 3.9 → 4.2 |
| calls | recent_calls next page | 5.2 → 5.1 | 7.1 → 8.2 | 6.6 → 6.6 | 4.4 → 4.5 | 4.1 → 4.2 |
| home | home_breakdown | 77 → 78 | 111 → 113 | 144 → 153 | **378** → **371** | **380** → **360** |
| home | home_counts | 48 → 48 | 61 → 62 | 73 → 72 | 125 → 122 | 124 → 122 |
| home | list_leads today queue | 59 → 59 | 69 → 68 | 77 → 75 | 100 → 92 | 94 → 95 |
| lead page | call_card | 1.2 → 1.3 | 1.2 → 1.3 | 1.3 → 1.3 | 1.3 → 1.3 | 1.2 → 1.2 |
| lead page | lead_activity next page |  | 2.6 → 2.5 | 2.4 → 2.4 | 2.6 → 2.6 | 2.5 → 2.4 |
| lead page | open_lead few calls | 2.2 → 2.3 | 1.9 → 2.0 | 1.9 → 2.0 | 2.4 → 2.2 | 2.2 → 2.2 |
| lead page | open_lead many calls | 2.5 → 2.7 | 3.8 → 3.5 | 4.0 → 3.8 | 3.6 → 3.8 | 3.5 → 3.6 |
| leads | lead_filter_options | 53 → 54 | 110 → 111 | 158 → 182 | **517** → **499** | **495** → **491** |
| leads | lead_filter_options one pod |  |  |  | **506** → **493** | **499** → **486** |
| leads | list_leads default | 64 → 64 | 115 → 118 | 153 → 153 | **363** → **348** | **361** → **353** |
| leads | list_leads load more (page 2) | 61 → 64 | 115 → 116 | 160 → 155 | **370** → **350** | **359** → **348** |
| leads | list_leads load more (page 20) |  | 113 → 119 | 158 → 157 | **365** → **350** | **362** → **354** |
| leads | list_leads one advisor |  |  |  | 105 → 103 | 103 → 106 |
| leads | list_leads one pod |  |  |  | 155 → 146 | 151 → 148 |
| leads | list_leads promises due | 59 → 61 | 67 → 67 | 73 → 71 | 90 → 86 | 89 → 85 |
| leads | list_leads sort entry_date | 63 → 62 | 110 → 115 | 150 → 150 | **350** → **341** | **348** → **336** |
| leads | list_leads sort last_call | 65 → 62 | 110 → 116 | 151 → 153 | **357** → **344** | **356** → **344** |
| leads | list_leads sort lead_id | 62 → 62 | 110 → 114 | 147 → 147 | **337** → **326** | **337** → **332** |
| leads | list_leads stage going_quiet | 58 → 59 | 68 → 69 | 72 → 71 | 89 → 85 | 87 → 84 |
| my leads | list_leads my leads | 62 → 62 | 100 → 103 | 129 → 130 | 285 → 272 | 279 → 276 |
| personas | list_leads one persona | 59 → 59 | 88 → 87 | 104 → 103 | 190 → 179 | 186 → 183 |
| personas | persona_page | 48 → 50 | 51 → 51 | 52 → 52 | 49 → 47 | 46 → 46 |
| personas | personas | 32 → 32 | 38 → 37 | 41 → 41 | 59 → 58 | 57 → 57 |
| search | search common word | 40 → 39 | 65 → 62 | 79 → 78 | 152 → 147 | 149 → 154 |
| search | search lead id | 38 → 37 | 57 → 55 | 69 → 67 | 129 → 123 | 128 → 121 |
| search | search part of an id | 38 → 37 | 58 → 55 | 72 → 68 | 131 → 128 | 128 → 126 |
| search | search rare word | 37 → 37 | 56 → 54 | 69 → 68 | 126 → 124 | 126 → 121 |
| shell | data_freshness | 7.6 → 7.5 | 7.6 → 7.7 | 7.5 → 7.7 | 7.9 → 7.8 | 7.3 → 7.0 |
| shell | me | 26 → 27 | 27 → 27 | 28 → 28 | 28 → 26 | 27 → 26 |

### Why the slow calls are slow (from the plans)

Captured with `auto_explain` (ANALYZE, BUFFERS) for every call type over the target, small
configuration. No plan shows JIT and none launched a parallel worker.

- **Every leadership and admin list call** starts the same way: every lead in scope joined to
  its persona and to the open-promise aggregate, with `private.lead_state`
  worked out for each: about 105 to 140 ms. That part is the floor for any call that shows
  leadership "all leads".
- **`list_leads`** (all sorts and pages, my leads): after that, a window count over every row
  for the exact total (it spills about 1,500 blocks to a temp file) and a top-51 sort: about
  270 ms inside the function, about 350 ms at the client. The page number does not matter (page
  20 costs what page 1 costs), because every page computes and counts all leads.
- **`lead_filter_options`**: the per-lead state goes into a CTE (one row per lead, bigger than
  `work_mem`, so on disk), and then about a dozen separate sub-queries read that CTE again: one
  count per bucket, one per stage, the to-do counts, the enrolled and prior-customer counts. Each
  call reads about 25,000 temp blocks (about 200 MB) to answer. The re-reads, not the per-lead
  work, are most of the 500 ms.
- **`home_breakdown`**: the same CTE (about 140 ms to fill), then separate passes over it: by
  persona, the top item categories (a join to the leads' items, about 95 ms) and by pod and
  advisor (a sort of every lead, about 80 ms).
- **`admin_ops_status`** (admin only): the seven-day quality chart runs, for each of the seven
  days, four sub-queries that each read the whole `analysis_job` or `call_analysis` table and
  filter on the day computed from a timestamp (not indexable): about 650 ms of the 740 ms. One
  more full read of the call table (all 240,000 rows) adds about 90 ms.
- **Advisors and managers** pay the same shape of cost for their own scope, plus a read of every
  lead to apply the scope (the scope test is not indexable): the advisor with about 130 leads
  still takes 60 to 75 ms for a list, the manager with about 22,000 about 160 ms.

### Cold, cold for the operating system, through PostgREST, writes and prune

**Cold** (this database's pages evicted from shared buffers, new connection, file cache warm),
p50 of 3 in ms, small (roomy in brackets):

| Call | pa_few | pa_many | manager | leadership | admin |
|---|---|---|---|---|---|
| home_counts | 66 (72) | 78 (110) | 86 (124) | 134 (177) | 147 (173) |
| home_breakdown | 108 (195) | 142 (226) | 182 (257) | **396** (**497**) | **383** (**526**) |
| lead_filter_options | 73 (110) | 136 (166) | 202 (176) | **513** (**555**) | **527** (**572**) |
| list_leads default | 81 (123) | 110 (157) | 139 (145) | 256 (**321**) | 266 (**317**) |
| search common word | 66 (129) | 98 (196) | 123 (116) | 195 (**322**) | 194 (**332**) |
| open_lead many calls | 18 (22) | 19 (25) | 19 (22) | 18 (26) | 18 (24) |

**Cold for the operating system too** (Postgres stopped, the file cache charged to its cgroup
dropped, Postgres started, new connection, then one call), two samples each, small, in ms:

| Call | pa_few | pa_many | manager | leadership | admin |
|---|---|---|---|---|---|
| home_counts | 92–130 | 108–114 | 112–120 | 166–173 | 158–169 |
| home_breakdown | 164–240 | 181–273 | 228–275 | **448–458** | **458–460** |
| lead_filter_options | 110–114 | 158–164 | 234–237 | **554–574** | **541–556** |
| list_leads default | 124–125 | 153–154 | 179–184 | 296–**337** | 300–**311** |
| search common word | 120–146 | 199–**331** | 188–**384** | 263–269 | 257–265 |
| open_lead many calls | 40–45 | 39–41 | 41–46 | 43–44 | 40–45 |

The roomy configuration gave the same picture (for example leadership filter options 555–575 ms,
home breakdown 456–461 ms). A restarted server is slower mainly for the first use of each
function and catalog entry on a new connection; reading the data back from this machine's disk
is cheap. On network storage it would cost more.

**Through PostgREST** (the dev stack's pinned binary on its own ports, 30 calls each), p50 / p95
in ms, small: `home_counts` 49 / 64 (pa_few) to 122 / 132 (leadership); `list_leads` 60 / 64
(pa_few), 156 / 199 (manager), 352 / 368 (leadership); `open_lead` 2 / 4. The same as the direct
calls: the HTTP layer adds nothing measurable on one machine.

**The writes every read makes**, each alone with the tables at their steady size (about 85,000
counters, 535,000 log rows): the rate-counter upsert and sum p50 0.4 ms, p95 0.5 ms; the
access-log insert p50 0.3 ms, p95 0.4 ms.

**The nightly prune** (`worker.prune_retention()`, rolled back so it can repeat, removing about
29,000 log rows, 48,000 counters and 1,000 old cards): 60 to 80 ms small, 43 to 185 ms roomy; 74
to 202 ms at double volume.

### Double volume (small configuration), p95 in ms, warm, 1x → 2x

The generator at `--scale 2` (about 160,000 invented leads; scopes double: about 290, 24,000 and
43,000 leads for the two advisors and the manager). 13 to 15 warm samples per call type and user.

| Screen | Call | pa_few | pa_many | manager | leadership | admin |
|---|---|---|---|---|---|---|
| admin | admin_access_log |  |  |  |  | 3.8 → 4.6 |
| admin | admin_ops_status |  |  |  |  | **737** → **1519** |
| admin | admin_unmatched_owners |  |  |  |  | 22 → 58 |
| calls | recent_calls | 7.1 → 10 | 9.3 → 9.6 | 7.0 → 7.8 | 5.4 → 5.6 | 4.7 → 18 |
| calls | recent_calls next page | 7.0 → 7.8 | 9.3 → 9.7 | 7.3 → 9.0 | 5.5 → 5.9 | 4.5 → 15 |
| home | home_breakdown | 84 → 191 | 119 → 276 | 171 → **330** | **393** → **788** | **376** → **861** |
| home | home_counts | 50 → 113 | 66 → 142 | 76 → 174 | 138 → 251 | 126 → 282 |
| home | list_leads today queue | 68 → 137 | 79 → 154 | 80 → 166 | 105 → 190 | 106 → 208 |
| lead page | call_card | 1.6 → 1.6 | 1.9 → 1.6 | 1.8 → 1.6 | 1.6 → 1.6 | 1.7 → 2.1 |
| lead page | lead_activity next page |  | 3.1 → 3.6 | 3.0 → 3.3 | 3.2 → 3.2 | 2.9 → 3.9 |
| lead page | open_lead few calls | 2.7 → 2.8 | 2.6 → 2.6 | 2.3 → 2.4 | 3.3 → 3.3 | 3.4 → 4.2 |
| lead page | open_lead many calls | 3.1 → 3.4 | 4.4 → 4.1 | 4.7 → 4.8 | 4.7 → 4.5 | 4.8 → 6.6 |
| leads | lead_filter_options | 59 → 121 | 119 → 263 | 198 → **390** | **538** → **1019** | **519** → **1092** |
| leads | lead_filter_options one pod |  |  |  | **525** → **1002** | **551** → **1072** |
| leads | list_leads default | 75 → 147 | 125 → 259 | 167 → **352** | **384** → **721** | **371** → **798** |
| leads | list_leads load more (page 2) | 67 → 135 | 128 → 255 | 160 → **323** | **382** → **729** | **376** → **808** |
| leads | list_leads load more (page 20) |  | 138 → 242 | 170 → **345** | **378** → **744** | **388** → **841** |
| leads | list_leads one advisor |  |  |  | 111 → 208 | 128 → 214 |
| leads | list_leads one pod |  |  |  | 156 → 291 | 159 → **339** |
| leads | list_leads promises due | 71 → 122 | 73 → 144 | 78 → 146 | 95 → 183 | 104 → 195 |
| leads | list_leads sort entry_date | 71 → 140 | 122 → 265 | 153 → **318** | **354** → **717** | **351** → **773** |
| leads | list_leads sort last_call | 66 → 153 | 124 → 284 | 164 → **339** | **368** → **707** | **363** → **852** |
| leads | list_leads sort lead_id | 71 → 143 | 120 → 275 | 168 → **302** | **380** → **722** | **356** → **738** |
| leads | list_leads stage going_quiet | 63 → 133 | 76 → 153 | 82 → 149 | 96 → 172 | 97 → 204 |
| my leads | list_leads my leads | 73 → 133 | 115 → 217 | 142 → 282 | **301** → **570** | 290 → **599** |
| personas | list_leads one persona | 63 → 128 | 96 → 183 | 129 → 213 | 196 → **378** | 193 → **447** |
| personas | persona_page | 56 → 121 | 54 → 104 | 61 → 98 | 56 → 78 | 51 → 102 |
| personas | personas | 35 → 77 | 43 → 81 | 46 → 88 | 69 → 116 | 65 → 128 |
| search | search common word | 44 → 86 | 67 → 135 | 95 → 181 | 156 → **306** | 167 → **415** |
| search | search lead id | 43 → 81 | 56 → 120 | 76 → 146 | 142 → 258 | 134 → 254 |
| search | search part of an id | 42 → 86 | 62 → 120 | 78 → 154 | 150 → 269 | 139 → 288 |
| search | search rare word | 40 → 89 | 58 → 128 | 79 → 143 | 142 → 258 | 136 → 277 |
| shell | data_freshness | 9.5 → 25 | 8.6 → 16 | 8.6 → 16 | 9.2 → 16 | 8.8 → 16 |
| shell | me | 34 → 66 | 34 → 63 | 32 → 58 | 29 → 48 | 28 → 68 |

34 of 147 call types and users over the target (20 at full volume). Every call that reads every
lead in scope roughly doubles; the lead page, recent calls and the writes do not move. The
manager's lists and filter options cross the target; the leadership lists reach 0.7 to 0.85 s and
filter options about 1 s. Cold numbers double the same way (leadership filter options about
1 s cold, `list_leads` about 0.5 s). PostgREST and the operating-system-cold runs were not
repeated at double volume.

### The lead page after the measured commit

The clone was then moved to the current `main`, the two newer migrations (retention days, and
the skill-gap comparison in `api.open_lead` with `private.gap_agreement`) were applied to the
full-volume database with the repo's own `pgtest.apply_files`, and `open_lead` was timed again
in the small configuration, 60 passes: p50 2.2 to 3.3 ms, p95 2.7 to 4.5 ms for every user, cold
p50 18 to 21 ms. The same as before the comparison was added. The generator writes no
`ai_assessed` items and no `gap_source` detail, so the comparison ran over the plain stated
items of the timed leads; a lead with many assessed gaps was not measured.

## Size against the free plan's 500 MB

After `VACUUM (ANALYZE)` on freshly generated data: no dead rows, 0 to 4% free space in the
largest tables, so these numbers include almost no bloat and no write-ahead log.

| Table (with its indexes) | Full volume, MB | Double volume, MB | Bytes a row |
|---|---|---|---|
| access_log | 113.8 | 113.8 (depends on users and days, not leads) | 215 |
| activity_event | 79.5 | 159.5 | 231 (about 1,050 a lead) |
| lead_insight | 76.8 | 150.3 | about 4,000 |
| call (every dial) | 69.9 | 148.1 | 290 to 310 |
| lead_item | 39.1 | 77.9 | 344 |
| lead | 32.3 | 60.2 | 400 to 430 |
| objection_exchange | 18.9 | 38.0 | 505 |
| call_analysis | 13.9 | 27.7 | 393 |
| india_lead_id | 13.3 | 26.5 | 84 |
| rate_counter | 12.0 | 12.0 | 142 |
| promise | 10.0 | 20.1 | 351 |
| analysis_job, approach_stat, transcript_seen, lead_persona, history, the rest, and the catalog (about 10 MB) | 37.1 | 56.1 | |
| **Database** (`pg_database_size`) | **516.4** | **890.3** | |

MB here is a million bytes; `loadsize.py` prints MiB (the same full-volume database is 492.5 MiB
there).

- **At the limit at full volume.** The invented full-volume database is 516 MB (492 MiB): over
  500 MB if the plan counts a megabyte as a million bytes, just under it if it counts MiB. At
  double volume 890 MB.
- **Not production's shape.** The generator stores every dial (about 3.2 calls a lead, 70 MB of
  call table); production now stores only calls that connected, so its call table's share is
  much smaller and this table's line does not compare. Scale by the bytes a row instead.
- **Without `activity_event`** (that source is not configured in production yet): about 436 MB.
- **Analysed leads** are the heaviest per lead: `lead_insight`, `lead_item`,
  `objection_exchange`, `lead_persona`, `call_analysis` and `promise` together take about 8,500
  bytes per analysed lead (8,576 at full volume, 8,471 at double), about 8.6 MB per 1,000
  analysed leads. The generator analyses about a quarter of its leads; with half as many analysed
  leads the full-volume database would be about 434 MB, and without activity events as well about
  355 MB.
- **Per lead and per call**: the lead row about 430 bytes, each call about 290 bytes, activity
  events about 1,050 bytes a lead (about 4.6 events of 231 bytes); every table that grows with
  leads together about 5,000 bytes a lead (5,033 at full volume, 4,997 at double).
- **The access log is per day of use**: about 1.7 MB a day for the invented users (about 26 KB
  and 120 rows per user per day at about 215 bytes a row), so the 90-day keep holds it near
  150 MB for that many users unless `HUB_ACCESS_LOG_KEEP_DAYS` is lowered.

## Options (decisions for the owner)

The first two are built (migration `20261208001500_read_single_pass`); the others are not. Both rewrites return exactly the same results: a test calls the old and the new body in one transaction for every kind of caller and compares the output byte for byte. They have not been re-measured at full volume. On a one-tenth-volume database on a development PC, with `work_mem` lowered to stand in for full volume, the leadership p95 went from 61 to 50 ms for `lead_filter_options`, from 59 to 28 ms for `home_breakdown`, and from 61 to 15 ms for `admin_ops_status`; advisors were unchanged. What the numbers say about each option, in the order they argue for building them:

| Option | What the numbers say | Expected gain | Cost |
|---|---|---|---|
| **Count in one pass** in `lead_filter_options` and `home_breakdown` (new) | Most of their time is re-reading a CTE with a row per lead from disk about a dozen times | Filter options from about 520 ms towards the cost of one pass over the leads (roughly 150 to 250 ms, not measured); home breakdown similarly | Result-identical rewrite with the same before/after JSON comparison the read-performance fix used; no change users can see |
| **One grouped pass for the ops quality chart** (new) | `admin_ops_status` is 740 ms, 650 of it seven repeated full scans | Tens of milliseconds; admin page only | Result-identical rewrite, perhaps an index on the analysis timestamps |
| Store each lead's stage, to-do state and sort key on a schedule, indexed | The only option that takes leadership lists and filter options well under the target at double volume and on slower hosted cores | Leadership lists from 350–850 ms to tens of milliseconds | Stage and "calls to make today" can be minutes old; one more scheduled job and its failure mode |
| An approximate total for leadership lists | The exact total (a window count over every lead, spilling to disk) is a large part of `list_leads` | Roughly a third of a leadership list call (not measured) | The leads page shows a less exact number |
| An indexable scope pre-filter (owner or manager) inside each list query | Advisors and managers are under the target at full volume, but the manager crosses it at double volume, and an advisor with 130 leads pays 60–75 ms to read every lead | Advisor and manager calls in proportion to their own scope | Result-identical; not needed at today's volume |
| Cache home counts, home breakdown and filter options per user for a short time | Repeat visits cost nothing | | Counts can lag behind the list; invalidation on every sync |
| A larger hosted instance | More memory and cores did not shorten one call here (small and roomy were the same speed) | Room for many users at once, and faster cores if the plan has them | Monthly cost |
| Turn JIT off for the api functions | Not needed: no plan used JIT at full or double volume | | |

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

The full-volume run above was split by `--roles` (`pa_few,pa_many,manager`, `leadership`,
`admin`) with `--budget-min 2.5 --min-passes 5 --cold 3`, the read-caused writes and the prune
only in the admin part, and PostgREST as a separate run with `--cases` limited to `home_counts`,
`list_leads default` and `open_lead many calls`. For the "before" numbers on the same database,
apply the down file of `20261204000900_read_performance` to it before the bench run, then the
migration again (`tools/pgtest/pgtest.py`'s `apply_files`); that was not repeated at full
volume. A real shape is passed only as flags (`--leads`, `--advisors`, `--exited`,
`--matched-owners`, `--unmatched-share`, `--unmatched-owners`, `--bucket-shares`,
`--enrolled-share`, `--india-ratio` and the rest, see `--help`), never written into a file.

## History: the 5% run and the open-promise fix

Measured first at 5% of the default volume (4,000 invented leads) on a busy Windows PC. Before
the fix, 73 of 145 call types and users were over the target even at 5%: `list_leads`,
`home_counts`, `home_breakdown` and `lead_filter_options` took about 500 to 730 ms p95 for every
user, an advisor with three leads as long as leadership. After it, none was over at 5%.

**Why.** Those four functions each start from the same open-promise aggregate: for every open,
unmarked promise **in the whole database**, the due date (the stated date, or 2 working days
after the day it was made). The default date came from `private.add_working_days`, which joined a
74-day generated series to the whole working-day calendar on every call: about 0.35 ms each, once
per promise. So every one of these calls, for every user, paid for every open promise in the
database.

`recent_calls` read every call newest first and kept those on leads in the caller's scope: quick
for leadership, but for an advisor with three leads it read nearly every call before finding 51.

**The fix**, `supabase/migrations/20261204000900_read_performance.sql` (down file in
`supabase/migrations_down/`):

- `private.add_working_days` walks the days one calendar lookup at a time: same window, same
  rule for days missing from the calendar, same order, same errors; about 0.03 ms a call.
- `private.open_promise_due()`: the open-promise aggregate, working out the default due date once
  per distinct day the promises were made instead of once per promise. The four api functions
  read it; every other line of them is unchanged. At full volume it takes about 8 to 11 ms of
  each call.
- `api.recent_calls`: when the caller is not leadership or admin and has fewer than 2,000 leads,
  it starts from those leads (each lead's newest 51 calls through `call_lead_started_idx`, then
  the newest 51 of those). Leadership, admin and larger scopes keep the original query. At full
  volume `recent_calls` is 4 to 9 ms p95 for every user.

**Why it cannot change a result**, and how that is checked (`db/tests/test_read_performance.py`):
the old text of `add_working_days` is compared with the new one over about 7,400 days and n
values plus the error cases; the new aggregate is compared with the old expression; and on one
database every read in the mix is called for all five users with the old function texts, then
the migration is applied and the same reads are called again, the JSON compared byte for byte,
including every list walked to its last page in four sorts and seven filters and recent calls
page by page.

The 5% run's projections to full volume (leadership lists "roughly 0.6 to 1 s", database "about
600 MB") were too pessimistic on time and close on size; the measured numbers above replace them.
