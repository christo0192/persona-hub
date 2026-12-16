# Persona Hub API contract

What the app may call, what it sends and what comes back. The source of truth is the SQL in
`supabase/migrations/`; this file describes it for the people writing the app. When the two
disagree, the SQL wins and this file is wrong: fix it in the same change.

Migrations covered: `20261202000300` (helpers and hooks), `20261202000400` (lead functions),
`20261202000500` (first admin functions), `20261203000700` (app support), `20261213002000` (lead chat),
`20261218002500` (formatted date filter), `20261219002600` (export to Excel).

## How to call

- Every function lives in schema `api` and is called as a PostgREST RPC:
  `POST /rest/v1/rpc/<name>` with the header `Content-Profile: api` and a JSON body of named
  arguments (`{"p_lead_id": "..."}`). With supabase-js: `supabase.schema('api').rpc('<name>', {...})`.
- Reference tables live in schema `app` and are read with plain selects
  (`supabase.schema('app').from('persona').select('*')`). Nothing in `app` can be written.
- Only a signed-in user (role `authenticated`) can call anything. `anon` gets permission denied
  (42501) from every function and table.
- Role and active state are read from the database on every call. The token's `app_role` and
  `person_id` claims are for deciding which pages to show; they never widen access.
- Argument names all start with `p_`. Omitted optional arguments take the default shown.
- Dates are ISO strings (`2026-12-02`), timestamps ISO with offset (`2026-12-02T06:30:00+00:00`).
  "Today" is computed in IST (Asia/Kolkata) on the server and returned as `today` wherever it
  matters, so the app never computes it from the browser clock.
- Lists that can be long are keyset paged: a page carries `next_cursor` (null on the last page);
  send it back unchanged as `p_cursor`. Cursors are opaque, belong to one function (and, for
  `list_leads`, to one sort) and are refused (`invalid_cursor`) anywhere else.

## Errors

Errors arrive as PostgREST errors with `code` (SQLSTATE) and `message`:

| message | code | meaning | the app should |
|---|---|---|---|
| `not_authorised` | 42501 | not signed in, no account row, disabled by an admin, inactive in HR, no role, or the role may not use this function | show "You do not have access" (or sign in again when there is no session) |
| `permission denied ...` | 42501 | called as `anon` | send to sign-in |
| `rate_limited` | PT429 | over the hourly limit for this kind of call | say so politely and offer a retry later |
| `not_found` | P0002 | does not exist, **or is outside the caller's scope** (existence is never revealed) | show a not-found page |
| `invalid_argument`, `invalid_filter`, `invalid_sort`, `invalid_cursor` | 22023 | a bad argument; `details` names it | treat as a bug; for a cursor, restart from the first page |
| `invalid_state` | 55000 | the action does not fit the row's state (for example approving an approved fact) | refresh and show the current state |
| `maintenance` | 55000 | writes are paused (`maintenance` flag on) | disable write controls; `data_freshness().maintenance` and `me().maintenance` say this ahead of time |

A refused call writes nothing: no rate count, no log row, no change.

## Rate limits (per user, rolling 60 minutes)

| action | limit | functions |
|---|---|---|
| `list` | 600 | `list_leads`, `export_leads_page` (each page of an export counts as one list page) |
| `search` | 300 | `search_leads` |
| `home` | 600 | `home_counts`, `home_breakdown` |
| `open` | 300 | `open_lead`, `lead_activity`, `call_card` (shared) |
| `calls` | 600 | `recent_calls` |
| `mark` | 300 | `mark_promise` |
| `fresh` | 600 | `data_freshness` |
| `me` | 600 | `me` |
| `options` | 600 | `lead_filter_options` |
| `persona` | 600 | `personas`, `persona_page` |
| `admin` | 300 | every `admin_*` function (shared) |
| `chat` | 10 | `chat_ask` (a refused ask counts too, and so does a retry of the same ask: the limit is checked before the client key) |
| `chat_poll` | 1200 | `chat_poll` |
| `lead_load` | 10 | `lead_load_ask` (checked first, so a refused ask and a retry count too) |
| `lead_load_poll` | 1200 | `lead_load_poll`, `lead_load_status` |
| `chat_read` | 300 | `chat_open`, `chat_clear` (shared) |
| `export` | 20 | `export_leads_start`, `export_lead_start` (shared; a start over the cap is an answer, not an error, so it counts) |

## Scope

Which leads a caller sees (design 5.2): a PA the leads they own; a manager the leads they own
and the leads of their team; leadership and admin every lead. A lead whose owner matches nobody
in HR is leadership and admin only. A lead the facts sync removed is seen by nobody. Every count,
list and page below is computed inside that scope.

### Who sees which lead

The rule reads only the lead row: a lead is seen by its owner, by the person in its
`manager_person_id`, and by leadership and admin. What fills `manager_person_id` depends on
where teams come from, the switch `team_source` (Admin, Teams and pods):

- `hr` (as deployed): the owner's HR manager (the person whose email is the owner's HR
  `manager_email`). This is the rule from before the pod mapping, unchanged.
- `pod`: the confirmed leader of the owner's team pod. The team pod is the pod the pod mapping
  gives the owner, else the owner's HR pod. A pod's leader is decided by an admin.

| Lead owner | Owner's team pod | Pod decision | `manager_person_id` | Who sees the lead |
|---|---|---|---|---|
| matches nobody | | | null | leadership, admin |
| P | X | leader L, L active and a manager, leadership or admin, L is not P | L | P, L, leadership, admin |
| P | X | leader L, L no longer active or no longer a manager | null | P, leadership, admin |
| P | X | leader is P | null | P, leadership, admin |
| P | X | no leader | null | P, leadership, admin |
| P | X | not decided | null | P, leadership, admin |
| P | none (no mapped pod, no HR pod) | | null | P, leadership, admin |

"P sees" holds only while P can sign in, as before. So in pod mode a manager sees the leads owned
by the people of every pod they lead, plus their own leads. Every unknown resolves to "no
manager", never to a guess that grants access.

The switch takes effect at once for people and, lead by lead, in batches (see Teams and pods
below); the lead's pod (`lead.pod`, the pod filter and the home pods table) follows the owner's
team pod at the next data refresh in pod mode, and is the CRM pod in HR mode.

## Codes

- `status_bucket`: `dcd` Discovery call done, `fu` Follow up, `int` Interested, `ni` Not
  interested, `other`. "My leads" are `dcd`, `fu`, `int`, `ni`.
- `stage` (CRM stage): `new`, `followup`, `rte` (ready to enrol), `later`, `lost`, `archived`, `enrolled`.
- To-do state (`todo_state`, the list filter `stages`), most urgent first: `overdue`,
  `due_today`, `ready_to_enrol`, `promise_open`, `first_call`, `followup_due`, `going_quiet`,
  `on_track`, `waiting`, `not_interested`, `enrolled`, `other_status`.
- `todo_reason` (why the lead is in "Calls to make today", null when it is not):
  `overdue_promise`, `promise_due_today`, `ready_to_enrol`, `new_no_call`, `followup_due`, `going_quiet`.
- Persona codes: `P01` to `P99`, and the groups `PROV` (best fit, provisional; see
  `persona_suggested`), `NCP` (no clear persona), `LOG` (logistics only), `NMP` (no matching
  persona), `INSUF` (not enough yet).
- Category, objection theme and approach codes (`PAIN_C01`, `OBJ_C03`, `APP_C02`): labels are in
  `app.taxonomy_label`.
- Roles: `pa`, `manager`, `leadership`, `admin`.
- Formatted date (`entry_date`, 20261218002500): the date the lead entered the funnel, or last came
  back into it (the formatted date of the lead's latest funnel cycle; null when that cycle has
  none). Its month buckets are calendar months relative to today in India time: `m0` this month
  (future dates too), `m1` the month before, `m2` the month before that, `m3_older` anything
  earlier, `none` no formatted date. Labels: M0, M-1, M-2, M-3 and older, No formatted date.

## Functions for every role

### `me()`

The signed-in user, for the sidebar profile block. Not logged.

```json
{
  "user_id": "uuid", "email": "a.b@example.test", "person_id": 12, "name": "Name from HR",
  "role": "pa", "pod": "Pod North",
  "manager": {"person_id": 3, "name": "Manager name"},
  "reports": 0,
  "scope": "own",
  "leads_in_scope": 42,
  "maintenance": false,
  "today": "2026-12-02",
  "team_source": "hr",
  "leads_pods": []
}
```

`scope` is `own` (pa), `team` (manager) or `all`. `name`, `person_id`, `pod` and `manager` are
null for a leadership or admin account with no HR row. `reports` counts active direct reports.
`team_source` is `hr` or `pod` (20261215002200). In HR mode `pod`, `manager` and `reports` come
from HR and `leads_pods` is `[]`. In pod mode `pod` is the person's team pod (else the HR pod),
`manager` their pod's leader, `reports` the active people whose team manager they are, and
`leads_pods` the labels of the pods they are the confirmed leader of, sorted.

### `data_freshness()`

For the header line (design 4.8). Not logged.
`{server_time, today, facts_as_of, facts_age_minutes, facts_level, facts_last_run_status,
analysed_through, analysis_waiting, analysis_delayed, maintenance}`. `facts_level` follows the
worker's facts schedule (`HUB_FACTS_AT`): `amber` when the last good facts run is older than the
`facts_stale` limit the worker records in `sync_state` (`facts` / `schedule`: `{facts_max_age_s,
times}`; the longest gap between the facts times plus one hour: 2 hours when hourly, 4 hours in
production), `red` when older than twice that limit or 6 hours, whichever is longer, or never
loaded; otherwise `fresh`. Ages compare in whole minutes (`facts_age_minutes`). With no recorded
limit, or one that is not a number from 1800 to 43200 seconds (30 minutes to 12 hours), the
limits are 2 and 6 hours.

### `home_counts()`

The stat band. Not logged.
`{today, in_scope, my_leads, by_bucket: {dcd, fu, int, ni, other}, open, calls_today,
promises_due, promises_overdue, ready_to_enrol, going_quiet, enrolled, prior_customers, calls,
connected_calls}`.

### `home_breakdown()`

The lists and tables under the stat band. Not logged. Shares the `home` limit.

```json
{
  "today": "2026-12-02", "month_start": "2026-12-01",
  "persona_mix": [{"code": "P03", "leads": 18}, {"code": null, "leads": 4}],
  "top_objections": [{"theme": "OBJ_C02", "leads": 7}],
  "by_status": [{"bucket": "fu", "status": "Follow up", "leads": 11}],
  "by_owner": [{"person_id": 7, "name": "...", "pod": "...", "leads": 40, "my_leads": 31, "dcd": 9,
                "calls_today": 6, "promises_due": 2, "going_quiet": 3, "ready_to_enrol": 1,
                "enrolled": 2, "enrolled_this_month": 1, "calls": 96}],
  "by_pod": [{"pod": "...", "owners": 9, "leads": 400, "...": "same counts as by_owner"}]
}
```

- `persona_mix`: every lead in scope by `persona_code` (null = not analysed yet).
- `top_objections`: the 10 themes raised by the most leads (the lead's own objections only).
- `by_status`: up to 200 rows, most leads first.
- `by_owner`: null for a PA; the owners of leads in scope otherwise (for a manager, their team
  and themselves; `person_id` null is the unmatched-owner row for leadership). Up to 500 rows.
- `by_pod`: leadership and admin only, else null. Up to 200 rows.
- `enrolled_this_month` counts enrolled leads with a sale date from `month_start` to today (IST).
- `dcd` (20261220002700) counts the row's leads in the `dcd` status bucket (Discovery call done),
  on the same base as `leads` and `my_leads`: in scope and not removed, whatever their stage or
  enrolment. For a row with a pod or a matched owner, `dcd` equals the `list_leads` total for
  the same caller with `buckets: ["dcd"]` and that row's `pa` or `pod` (the no-pod and
  unmatched-owner rows have no such filter). Older servers leave the key out.

### `lead_filter_options(p_pod text default null)`

Every choice the leads list offers, with counts that match `list_leads` exactly. Not logged.

```json
{
  "today": "2026-12-02", "total": 139,
  "default_buckets": ["dcd", "fu", "int", "ni"],
  "buckets": [{"bucket": "int", "leads": 28,
               "statuses": [{"status": "Interested - ready to enrol", "leads": 11}]}],
  "stages": [{"stage": "overdue", "leads": 3}],
  "todo": [{"todo": "today", "leads": 19}, {"todo": "promise", "leads": 4}],
  "personas": [{"code": "P01", "name": "...", "kind": "persona", "leads": 12},
               {"code": "PROV", "name": null, "kind": "group", "leads": 5}],
  "enrolled": {"yes": 9, "no": 130},
  "prior_customer": {"yes": 2, "no": 137},
  "people_filters": "pod_and_pa",
  "pod": null,
  "pods": [{"pod": "Pod North", "leads": 11}],
  "pas": [{"person_id": 7, "name": "...", "pod": "...", "leads": 5}],
  "entry_months": [{"code": "m0", "from": "2026-12-01", "to": null, "leads": 30},
                   {"code": "m1", "from": "2026-11-01", "to": "2026-11-30", "leads": 41},
                   {"code": "m2", "from": "2026-10-01", "to": "2026-10-31", "leads": 37},
                   {"code": "m3_older", "from": null, "to": "2026-09-30", "leads": 28},
                   {"code": "none", "from": null, "to": null, "leads": 3}],
  "entry_dates": {"min": "2026-05-04", "max": "2026-12-09"}
}
```

- `buckets` always lists all five in order; `statuses` (up to 200 a bucket) are the exact
  `lead_status` values for the "Lead status" tree and for the `statuses` filter.
- `stages` always lists all twelve to-do states in order.
- `people_filters`: `none` (pa: no PA or pod control), `pa` (manager: one PA dropdown),
  `pod_and_pa` (leadership and admin: two dropdowns). `pods` is null unless `pod_and_pa`;
  `pas` is null for a PA.
  A PA's `pod` here and in `home_breakdown.by_owner` is their team pod (20261215002200): the HR pod
  in HR mode, the pod mapping's pod (else the HR pod) in pod mode.
- `p_pod` (leadership and admin only, else `invalid_argument`) narrows `pas` to owners of leads
  in that pod, so choosing a pod narrows the PA dropdown.
- `entry_months` (20261218002500) always lists all five formatted-date buckets in this order
  (see Codes): `from` and `to` are the dates the bucket covers, both inclusive, null for an open
  end; `leads` counts the caller's scope like every count here (not narrowed by other filters or
  by `p_pod`), so the five add up to `total` and each equals `list_leads` with that `entry_month`.
  Month names come from `from` / `to`, never from the browser clock. `entry_dates` is the earliest
  and latest formatted date in scope (null when no lead has one), for the range inputs' limits.
  An older server leaves both keys out.

### `list_leads(p_filters jsonb default '{}', p_sort text default 'priority', p_cursor text default null, p_size int default 50)`

Logged (`list`). Filters (any other key raises `invalid_filter`):

| key | type | matches |
|---|---|---|
| `buckets` | string[] | `status_bucket` |
| `statuses` | string[] | exact `lead_status` |
| `stages` | string[] | to-do state |
| `todo` | `today` or `promise` | in "Calls to make today" / a promise overdue or due today |
| `personas` | string[] | `persona_code` (persona or group code) |
| `enrolled` | boolean | enrolled or CRM stage enrolled |
| `prior_customer` | boolean | |
| `pa` | number | owner `person_id` |
| `pod` | string | lead pod |
| `entry_month` | `m0`, `m1`, `m2`, `m3_older` or `none` | formatted-date bucket (see Codes), computed from today in India time on the server |
| `entry_from` | string `YYYY-MM-DD` | formatted date on or after this day |
| `entry_to` | string `YYYY-MM-DD` | formatted date on or before this day |

Formatted date (20261218002500): `entry_from` and `entry_to` are real dates from 2000-01-01 to
2100-12-31, both inclusive, and either may be left out (an open range). A lead without a
formatted date is only in `none`, never in a month or a range. A month and a range together are
refused. Errors (`invalid_filter`, `details`): `entry_month` (not one of the five codes or not a
string), `entry_from` / `entry_to` (not a string in exactly that form, not a real date, or out of
range), `entry_range` (from after to), `entry_both` (`entry_month` with `entry_from` or
`entry_to`; `null` counts as left out).

Pages of a date-filtered list keep the month of their first page: its `next_cursor` carries the
month base, so "load more" after midnight on the 1st continues the same window, while a new
first page uses the new month. The month base is checked on the way back (a cursor whose month
base is not the first of a month within two months of today's gives `invalid_cursor`: restart
from the first page). Without a date filter the cursor and the result are exactly as before.

Sorts: `priority` (to-do rank), `last_call` (newest first), `entry_date` (newest first),
`lead_id`; ties break on `lead_id`. `p_size` 1 to 100 (larger is capped).

Returns `{rows, next_cursor, total, today}`; each row: `lead_id, persona_code,
persona_suggested, enrolled, prior_customer, lead_status, status_bucket, stage, calls,
connected_calls, role_domain, experience_band, city, owner_person_id, owner_name, entry_date,
sale_date, first_call_at, last_call_at, last_connected_at, channel, course, pod,
objection_count, objection_themes, open_promises, promise_due, promise_state (overdue |
due_today | open | null), followup_on, todo_state, todo_reason`. No quotes.

### `search_leads(p_q text, p_cursor text default null)`

Logged (`search`). `p_q` 2 to 100 characters. Matches a lead id (prefix first, then anywhere)
or words in the analysed quotes and summaries of the lead card. **The lead story is never
searched** (see the card below). The words follow web-search syntax (`"a phrase"`, `or`, `-word`
to exclude a word), but a query the text index cannot serve is not a text search: one with only
exclusions (`-word`, `-"a phrase"`, `-a -b`), or an OR with an exclusion such as `a or -b` (it
does not find `a`). For these only lead-id matches are returned (migration `20261215002250`;
before, they returned every lead in scope whose text lacked the excluded word). `a -b` searches
as usual. Pages of 50: `{rows, next_cursor}`; each row `lead_id,
persona_code, lead_status, status_bucket, owner_name, matched (lead_id | text), snippet`. In
`snippet` the matched words are wrapped in `[[` and `]]`; render it as text and turn only those
markers into highlighting.

### `open_lead(p_lead_id text)`

The lead page. Logged (`open_lead`), `open` limit. Returns:

- `today`
- `lead`: `lead_id, sf_record_id, owner_person_id, owner_name, owner_name_raw,
  manager_person_id, manager_name, pod, lead_status, status_bucket, stage, entry_date,
  sale_date, enrolled, prior_customer, l10x, calls, connected_calls, first_call_at,
  last_call_at, last_connected_at, followup_on, recontact_on, role_domain, experience_band,
  city, channel, course, missing_since, synced_at`
- `state`: `todo_state, todo_reason, promise_due`
- `persona` (null if not placed): `persona_code, persona_suggested, placement, qualified_at,
  method, rules_version, changed_at`
- `insight` (null if not analysed): `card` (below), `placement, prompt_version,
  taxonomy_version, rules_version, source_calls, analysed_through, analysed_at,
  calls_since_analysis` (stored calls started after `analysed_through`: with the default
  `HUB_FACTS_CALLS_KEEP=talked`, calls that connected, not dials; show it as "connected calls
  since the last analysis")
- `placement` (in `persona` and `insight`): an object with `how` (the rule that placed the lead),
  `anchor` and `reason` (a code-made sentence); the persona's also carries `method`,
  `rules_version`, `motivations` and the score table, and further keys may appear. `anchor` is
  `{kind (pain | motivation), category (a taxonomy code; its label is in app.taxonomy_label),
  call_id (the call it came from, or null)}`, or null when nothing anchored the placement. Rows
  written before this shape may hold the category code as plain text; read both.
- `items` (up to 500, oldest call first): `item_id, call_id, call_started_at, kind (pain |
  motivation | gap | outcome | objection | question), category, quote, minute, is_primary,
  method, provisional, what, source (stated | confirmed_summary | advisor_turn | ai_assessed),
  detail`. `detail` holds small facts by kind, for example `{"answered": false}` on a question or
  `{"speaker": "lead"}`; a skill gap carries `gap_source` (self_stated | advisor_diagnosed |
  ai_assessed) and, when the AI assessed it, `confidence` ("high"); unknown keys may appear and
  should be ignored. `ai_assessed` (skill gaps only) is the AI's judgement from one line of the
  lead's, never what the lead said: it is never counted as stated. Show gaps from `skill_gaps`.
- `skill_gaps` (skill gaps, below): `{agreement, lead_gaps, advisor_gaps, gaps}`
- `not_enrolled` (why the lead has not enrolled, below): null for an enrolled lead, else
  `{state, assessment, advisor_factors}`
- `exchanges` (up to 200, oldest call first; the "Objections so far" table):
  `exchange_id, call_id, call_no, call_started_at, persona_code, objection_theme, lead_quote,
  advisor_reply_summary, advisor_turn, outcome (advanced | pushback | neutral | unanswered),
  approach_code, before_sale`
- `promises` (up to 200, newest first): `promise_key, made_by (advisor | lead), what, quote,
  call_id, call_no, minute, made_on, due, due_source (stated | default_2_working_days), state
  (open | kept_in_call | superseded), resolved_by_call_id, mark (sent | not_needed | null),
  marked_at`
- `calls` (the latest 20 stored calls): `call_id, call_id_kind, call_no, started_at,
  duration_ms, connected, connected_3min, pa_person_id, pa_name, analysis_state,
  state_changed_at`

**Which calls are stored.** The worker stores only the calls worth a row
(`HUB_FACTS_CALLS_KEEP=talked`, the default): a call that connected, connected for 3 minutes, or
lasted at least `HUB_FACTS_CALL_KEEP_MIN_MS` (1 minute by default). Unanswered dials are not
stored, so `calls`, `recent_calls`, `call_card` and `calls_since_analysis` hold conversations,
and `call_no` is the call's rank among the lead's **stored** calls by start time (a lead's first
conversation is call 1 even after ten unanswered dials). The dial totals come from the lead row
and still count every dial: `lead.calls` (dialled) and `lead.connected_calls`, as the CRM
counts them. Label the two so they cannot read as a contradiction: the lead page shows "Calls
dialled" in Lead facts and "Calls that connected" over the list, with a line saying that calls
that did not connect are not listed (the fallback below). An item or exchange may name a call
that is not stored (a call before the facts window): it carries its own call time, and `call_no`
is null for it. With `HUB_FACTS_CALLS_KEEP=all` every dial is stored, as before. The dials that
get no call row are kept apart, packed one row per lead (`private.lead_dial`, with
`HUB_FACTS_DIALS=on`), and listed through `dials`.
- `dials` (every dialled call, below): `{complete, kept_from, listed, rows}`; absent from a
  server older than migration 20261212001900
- `activity`: the first page of `lead_activity`

#### Every dialled call (`dials`)

The lead's stored calls and its dials that have no call row (they did not connect and lasted
under a minute), merged, newest first: at the same instant a stored call before a dial, then
`call_id` descending, then the dial's place in its row, latest first. At most 400 rows are sent;
`listed` is how many exist. Each row: `kind (call | attempt), call_id, call_no, started_at,
duration_ms, connected, pa_person_id, pa_name, analysis_state`; an `attempt` has no call id, no
call number and no analysis state, `connected` false, and the advisor who dialled it (not the
lead's current owner; null when HR does not know them).

```json
"dials": {
  "complete": true,
  "kept_from": "2026-06-08",
  "listed": 29,
  "rows": [
    {"kind": "call", "call_id": "00T0000000000AB", "call_no": 3,
     "started_at": "2026-12-02T04:32:00+00:00", "duration_ms": 720000, "connected": true,
     "pa_person_id": 41, "pa_name": "Synthetic Advisor 041", "analysis_state": "ready"},
    {"kind": "attempt", "call_id": null, "call_no": null,
     "started_at": "2026-12-02T04:11:05+00:00", "duration_ms": 20000, "connected": false,
     "pa_person_id": 41, "pa_name": "Synthetic Advisor 041", "analysis_state": null}
  ]
}
```

`complete` is true only once the worker's first load of the dials has finished and while the
dials are on (`sync_state` facts / dials: `loaded` and `kept_from`). Until then `rows` holds the
stored calls only, `listed` counts them and `kept_from` is null: show the stored calls as before
("Calls that connected" and its line). Dials before `kept_from` (the retention cutoff,
`HUB_FACTS_DIALS_KEEP_DAYS`, 183 days by default) are not kept; stored calls before it still
are. The page lists the first 20 rows, then all it was sent ("Show all 29 calls", or "Show the
latest 400 calls" when `listed` is larger), can narrow the list to the stored calls ("With talk
time"), calls a stored call without the connected flag "Not marked connected", and sets `listed`
against the CRM's own counts (`lead.calls`, `lead.connected_calls`) in a footnote, since the two
counters may differ. Times are instants; the page shows IST.

#### The lead card (`insight.card`)

The card is passed through exactly as the worker stored it; the database adds, removes and
renames nothing, so a key the app does not know yet arrives untouched and should be ignored.
Keys written today: `summary` (latest call's one-line summary), `situation`, `pains`,
`motivations`, `gaps`, `outcomes`, `objections`, `questions`, `call_summaries`
(`[{call_id, started_at, summary}]`), `pay_quotes`, and `story`.

`story` (owner decision, 2 December 2026; design 7.6) is the model's short story of the lead
across all analysed calls. It is **optional**: absent (or null) on leads analysed before the
story existed, on a lead's first analysis if the checks dropped it, and on every lead until the
worker writes it. Shape when present:

| field | type | notes |
|---|---|---|
| `text` | string | 3 to 5 sentences, at most 600 characters |
| `what_changed` | string or null | what the `as_of` call changed, at most 240 characters; null on a lead's first call |
| `as_of_call_id` | string | the call the story was written after |
| `as_of_call_at` | timestamp | that call's start time |
| `calls_covered` | integer | calls the story covers |
| `model` | string | model that wrote it |
| `stale` | boolean | true when a later call was analysed without replacing the story (none was returned, or it failed the checks), so this one is out of date |

On screen (design 7.6): the overview opens with "Story so far" and "after call
`calls_covered` on `as_of_call_at` (IST date)", then "What changed on that call" when
`what_changed` is not null, labelled "AI summary of the calls. The quotes below are the
evidence." When `stale` is true add "not updated after the latest call". When the call it was
written after is not the lead's latest call, show `what_changed` with that call's date, not as
"the last call".

When there is no `story`, show `situation` instead (a paragraph from the earlier whole-lead
reading; for the leads of the 3-month run it is labelled "as of 6 Oct 2026"), and when there is
neither, the per-call one-line timeline from `call_summaries`. `situation` is a string or null.

The story is display only: it is not searched (`search_leads` and the `search_tsv` column
leave it out), not counted, and never feeds personas, to-do states or statistics.

#### Skill gaps (`skill_gaps`)

Owner decision of 3 December 2026 (migration `20261206001200_gap_assessed`, prompt v6.1). A skill
gap has one of three sources: the lead said it (`self_stated`, quoting the lead), the AI assessed
it from the lead's own words in the call (`ai_assessed`, quoting the lead's line; kept only at
high confidence), or the advisor named it and the lead did not dispute it (`advisor_diagnosed`,
quoting the advisor). The database compares the two sides for every reader
(`private.gap_agreement`): the lead side is what the lead said plus what the AI assessed, the
advisor side is what the advisor named. Two gaps match when they carry the same category code; a
gap without a code never matches. When a side has several gaps in one category, the newest call
wins (then, on one call, what the lead said over what the AI assessed, the primary, the earliest
minute, the item id). The earlier imported analysis is read the same way (it has no
`ai_assessed` gaps). A self-stated gap whose quote lies in an advisor's turn is on neither side.

- `agreement`: `match` (at least one category on both sides), `does_not_match` (both sides have
  gaps, none in common), `ai_only` (the lead side only; the advisor named none), `advisor_only`,
  or `none`.
- `lead_gaps`, `advisor_gaps`: how many gap items each side has (all of them, not one per
  category).
- `gaps`: one entry per category, and one per uncoded gap: `{category, status (match | ai_only |
  advisor_only), item, lead_item}`. On a match `item` is the advisor's gap and `lead_item` the
  lead side's beside it; otherwise `item` is that side's gap and `lead_item` is null. Each gap:
  `{item_id, source, call_id, call_started_at, minute, category, what, quote, is_primary}`.
  Order: matches, then lead side only, then advisor only; by category (uncoded last), newest call
  first.

On screen: the "Skill gaps" section of the overview labels every gap "Lead said", "AI assessed"
or "Advisor named" with its quote and call, and states the agreement in words beside its dot
("Matches", "Does not match", "Advisor named none", "Advisor only"). An AI-assessed gap says that
the lead did not say it outright. On a mismatch both sides are listed. Gaps are not shown under
"What they said". No list, filter or statistic counts skill gaps today (leadership lists and
filters use objections only), so nothing else changes.

#### Why not enrolled (`not_enrolled`)

Owner decision of 3 December 2026 (migration `20261207001300_not_enrolled`, prompt v6.2). The
model reads every call with the lead's earlier analyses and says why the lead has not enrolled so
far, from the lead's side and from the advisor's side, with its reasoning. It is an AI assessment,
grounded by code, never a fact. Every analysed lead that has not enrolled gets one, refreshed
after each analysed call. It is shown to exactly the people who can open the lead (the advisor on
their own leads, the manager on the team's, leadership on all): it is part of `open_lead` and of
nothing else.

`not_enrolled` is **null for an enrolled lead** (`lead.enrolled`, or stage `enrolled`): nothing is
shown about why a buyer "has not enrolled". Otherwise:

- `state`: `lost` when the lead's bucket is Not interested (`status_bucket` `ni`), else `open`.
  Heading on screen: "Why this lead was lost" or "What is holding this lead back".
- `assessment`: null until a read has written one (show "No assessment yet. It is written when the
  next call is analysed."), else:

| field | type | notes |
|---|---|---|
| `side` | `lead` \| `advisor` \| `both` \| `unclear` | set by code from the reasons: both present `both`, one present that side, none `unclear` (the model named no reason: the calls do not show why) |
| `lead_reason` | `{code, label}` or null | an objection category of the existing taxonomy that most stands between the lead and enrolling; `code` `none` (label null) is a reason that fits no category |
| `advisor_reason` | `{code, label}` or null | an advisor-factor category (ADV code), or `none` |
| `reasoning` | string | 2 to 4 sentences, at most 500 characters, plain text |
| `confidence` | `high` \| `medium` \| `low` | |
| `stale` | boolean | true when later calls were analysed without a new assessment (none was returned, or it failed the checks) |
| `call_id`, `call_no`, `call_started_at` | | the call whose read wrote it (not always the latest call) |
| `written_at` | timestamp | when that read ran |
| `model` | string | |
| `evidence` | `{lead, advisor}` | assembled by the database from stored rows when the lead is opened, newest call first, at most 5 each |

  `evidence.lead`: the lead's own objection items (source `stated`) in the `lead_reason` category
  (`none`: the uncoded ones): `{item_id, call_id, call_no, call_started_at, minute, speaker
  ("lead"), what, quote, outcome}`; `outcome` is the stored result of the advisor's reply
  (`advanced`, `neutral`, `pushback`, `unanswered`) or null. `evidence.advisor`: the lead's advisor
  factors in the `advisor_reason` category: `{factor_id, call_id, call_no, call_started_at, minute,
  speaker, what, quote}`.
- `advisor_factors` (up to 60, newest call first): every advisor factor of the lead, the things
  the advisor said or failed to do on a call that made enrolling less likely: `{factor_id,
  call_id, call_no, call_started_at, minute, category (ADV code or null), label, what, quote,
  quote_speaker, is_primary}`. `quote_speaker` `advisor`: the quote is the advisor's own line;
  `lead`: the quote is the lead's line that got no answer (something the advisor did not do).

How it is decided (worker, prompt v6.2):

- **Grounded by code, no reasoning without its evidence.** The model's lead reason stands only
  when the lead has at least one stated objection item of that category (`none`: an uncoded one);
  its advisor reason only when the lead has at least one advisor factor of that category,
  counting stored rows of other calls and this read's. When a reason the model named is unknown
  or does not ground, the whole note of that read is refused (its reasoning was written for that
  reason), and the previous note is kept as below. A note in which the model named no reason is
  kept, with side `unclear`. `side` is set from the reasons; every refusal and correction is
  counted in the call's `checks`.
- **Checked like the story.** The reasoning is dropped (with the note) when it is too long, fails
  masking, or names a number, date, amount word or program that is not in the calls or the
  digest that was sent.
- **The newest read wins**, as for the story: a later read of an earlier call replaces the note;
  a read that produces none (or one that is refused) keeps the previous one, marked `stale` and
  grounded again against the rows as they are now; when a re-read call took away the rows behind
  one of its reasons, the previous note is removed (no assessment is shown until a new one).
- **Advisor factors are never lead items.** They live in their own table (`private.advisor_factor`)
  and are not in `items`, the card, `call_card`, `search_leads`, `list_leads`, `persona_page`,
  `home_breakdown`, the persona rule, `persona_stat`, `approach_stat` or any export. A re-read of
  a call replaces that call's factors, as it replaces its items. The note is stored in
  `lead_insight.not_enrolled`, outside the card, so it is never searched.

On screen: the section names whose side in words beside a dot ("From the lead's side", "From
the advisor's side", "Both", "Not clear from the calls"), the reason labels, the reasoning, "AI
assessment" with the confidence in words and when it was written, then the evidence with whose
words each quote is and a link to the call. The advisor factors are listed call by call under
their own heading, "What the advisor said or did not do, by call", never under "What they said".

### `lead_activity(p_lead_id text, p_cursor text default null)`

The Activity tab after the first page. Logged, `open` limit. `{rows, next_cursor}`, 50 a page,
newest first; each row `source (transcript | salesforce | persona_hub), source_id, occurred_at,
kind (call_logged | task | email | status_change | owner_change | attempts_day |
persona_change), actor_person_id, actor_name, title, detail`.

**Day entries.** While the dials are complete (above), the page also holds one computed entry per
IST day on which the lead was dialled, from `kept_from` on, merged by time with the stored rows
in the same keyset (a cursor from before migration 20261212001900 stays valid). Such a row has
`kind` attempts_day, `source` salesforce (the CRM's call log), `source_id` `dials:YYYY-MM-DD`,
`title` null, `actor_person_id` and `actor_name` only when one advisor dialled that day, and
`detail` `{dialled, connected, first_at, last_at, pa_count, pa_unknown, pa_names}` (`pa_names`:
at most 3, by name; `pa_count` the number of known advisors; `pa_unknown` true when some dial had
no known advisor). Its `occurred_at` is the last instant of that IST day, a sort key only: show
`first_at` to `last_at` instead ("2 Dec, 09:41 to 17:45"). Read `detail` defensively: an entry
whose detail is missing or odd is shown as a plain entry. No such row is stored.

### `recent_calls(p_cursor text default null)`

Stored calls (calls that connected, by default; see "Which calls are stored" above) on leads in
scope, newest first, 50 a page. Not logged. Each row `call_id, lead_id,
call_no, started_at, duration_ms, connected, pa_person_id, pa_name, analysis_state,
state_changed_at, delayed, summary`.

### `call_card(p_call_id text)`

One call and its latest analysis. Logged, `open` limit.
`{call: {call_id, call_id_kind, lead_id, sf_record_id, call_no, started_at, duration_ms,
connected, connected_3min, pa_person_id, pa_name, analysis_state, state_changed_at}, job: {state,
next_attempt_at, created_at} | null, analysis: {version, card, persona_before, persona_after,
prompt_version, rules_version, transcript_source, timings, checks, created_at} | null}`.

`analysis_state` of a call: `logged`, `waiting_transcript`, `analysing`, `ready`,
`no_transcript`, `not_eligible`, `failed`; `delayed` true means the model is paused.

### `mark_promise(p_lead_id text, p_promise_key text, p_mark text)`

The lead's owner or the owner's manager marks an open promise `sent` or `not_needed`. Logged.
`{ok, lead_id, promise_key, mark}`. Others in scope get `not_authorised`; a closed promise
`invalid_state`; maintenance `maintenance`.

### `personas()`

The personas page. Not logged.
`{today, personas: [{pid, name, one_liner, portrait, tier, stats: {kind, as_of, stats, approved}
| null, in_scope: {placed, provisional}}], groups: [{code, leads}]}`. `stats` is the persona's
figures from `app.persona_stat` (free-form objects from the nightly job, or for the earlier
analysis's as-of day from its importer), named by the database (migration
`20261207001400_persona_figures`, `private.persona_figures`) so no reader guesses from `source`:

| `kind` | when | `as_of`, `stats` | `approved` |
|---|---|---|---|
| `"approved"` | no nightly row yet | the newest approved row | null |
| `"live"` | a nightly row exists | the newest nightly row | the newest approved row, or null on a database that never had the import |

A nightly row is one the nightly job wrote (`source: "nightly"`); every other row is the approved
analysis. `stats` is null when the persona has no row. Before that migration `stats` was
`{as_of, stats}` of the newest row whoever wrote it. On screen (owner decision): the live figure
is the main number, labelled with its date ("Live count of every lead, as of 2 December"), with one
quiet line under it, "Approved analysis, 6 October 2026: 1,200 leads"; while `kind` is
`"approved"` the approved figure is the main number with its date and nothing is shown under it.
The line about leads missing from the lead list (below) always goes with the approved row.
`in_scope` counts the caller's leads placed on the persona and provisional leads suggested for it.

The nightly job's `stats` object: `{leads, enrolled, provisional, source: "nightly",
by_method: {<method>: {leads, enrolled, provisional}}, new_method, new_method_leads}`, counted
over every lead (not the caller's scope), removed and erased leads left out; `enrolled` is
enrolled and not a prior customer; `new_method_leads` is how many of `leads` the per-call method
placed (design 7.11).

A row written by the earlier analysis's importer (`source: "earlier_run"`) has `leads, enrolled,
provisional, loaded, provisional_loaded, source, method`. `leads`, `enrolled` and `provisional`
are the owner-approved figures of that analysis, exactly as approved: they are counted from its
input, not from the leads that could be loaded, so they are not the number of rows in any list.
`loaded` and `provisional_loaded` are how many of those leads (and of the provisional leads) are
in the lead list now (stored, not removed, not erased). When `loaded < leads`, say so plainly
("1,200 leads as approved on 30 Nov; 1,150 of them are in the current lead list."); say nothing
when they are equal. Read the figures by name and ignore keys you do not know.

### `persona_page(p_pid text)`

One persona. Not logged. `p_pid` must look like `P01` (`invalid_argument`) and exist (`not_found`).

```json
{
  "persona": {"pid": "P01", "name": "...", "one_liner": "...", "portrait": "...", "rule": "...",
              "discovery_questions": ["..."], "how_to_sell": ["..."], "confirm_by_asking": "...",
              "mix_up_with": "P02", "mix_up_with_name": "...", "mix_up_note": "...", "tier": "core"},
  "stats": {"kind": "live", "as_of": "2026-12-02", "stats": {},
            "approved": {"as_of": "2026-10-06", "stats": {}}},
  "approaches_as_of": "2026-12-01",
  "approaches": [{"objection_theme": "OBJ_C01", "approach_code": "APP_C01", "leads": 40,
                  "enrolled": 10, "rate": 0.25, "rate_low": 0.12, "rate_high": 0.38,
                  "gate_passed": true,
                  "examples": [{"objection_theme": "OBJ_C01", "approach_code": "APP_C01",
                                "advisor_reply_summary": "...", "advisor_turn": "...",
                                "outcome": "advanced"}]}],
  "snippets": [{"snippet_id": 4, "pid": "P01", "trigger_kind": "objection", "trigger_code": "OBJ_C01",
                "text": "...", "fact_ids": [9], "evidence_n": 12, "evidence_enrolled": 3,
                "version": 1, "approved_at": "..."}],
  "facts": [{"fact_id": 9, "topic": "fee_plan", "text": "...", "value": null, "version": 1}],
  "in_scope": {"placed": 12, "provisional": 3}
}
```

- `approaches` come from the latest `as_of` of `app.approach_stat` for this persona. Say
  "linked to more enrolment", never "proven", and only where `gate_passed` (design 7.10);
  otherwise "not enough evidence yet (n = leads)".
- `examples`: at most three real exchanges per approach, advisor side only. No lead id, call id,
  exchange id or lead quote, and nothing from a removed or erased lead.
- `snippets`: active approved snippets for this persona and those for any persona (`pid` null).
- `facts`: the current approved program facts those snippets cite.

## Lead chat: ask the AI about one lead

A person asks a question about one lead they may open; the worker answers it from that lead's
own record and writes the checked answer back; the app polls for it. A thread is (person, lead)
and is readable only by the person who asked: a manager, leadership or an admin never sees
another person's questions or answers (the access log shows who asked about which lead and when,
never the text). Conversations are kept 30 days unless the person clears them (`keep_days`; the
worker's `HUB_CHAT_KEEP_DAYS`, 3 to 90), at most 100 turns per thread (the oldest finished turns
go first). Every function checks the lead's scope on every call, so a turn on a
lead the caller can no longer open is gone from their view at once.

### Status: is chat available now

Every chat result carries `status` = `{available, reason, until, opens_at, user_left_today,
user_day_max, typical_wait_s, pending_lead_id, transcripts}`. Not being available is a normal
answer, never an error. `transcripts` (since 20261214002100) is true when answers read the lead's
call transcripts: the flag `chat_transcripts` has `use` on and the worker's status row says
`tx_on`; an app built before it ignores the key. `reason`, first match wins:

| reason | when | extra |
|---|---|---|
| `role` | the flag `chat_roles` does not hold the caller's role (`[]` switches chat off for everyone) | show nothing of chat |
| `off` | the worker has no chat status row, or says chat is off | show nothing of chat |
| `hours` | outside the worker's working hours (IST) | `opens_at` |
| `closing` | the last minutes before the day's stop | `opens_at` (tomorrow) |
| `worker_down` | the worker's status is more than 120 seconds old | |
| `floor`, `paused`, `unread` | the weekly AI allowance is at its floor, the model asked us to slow down, or the allowance cannot be read | `until` |
| `paused` | the model pause flag is set | `until` (null: no end) |
| `day_cap` | today's answers for everyone plus open questions reached the daily cap | `opens_at` |
| `user_day_cap` | the caller's answers today plus their open question reached `user_day_max` | |
| `one_at_a_time` | the caller has an open question (on any lead, this one included) | `pending_lead_id` (null if no longer in scope) |
| `busy` | too many questions are waiting | |

`user_left_today` = `user_day_max` minus the caller's answers today and open question.
`typical_wait_s` = the median wait of today's answers once there are at least five, else null.
The caps come from the worker's status row but are never widened by it (at most 2,000 a day for
everyone, 100 a person, 100 waiting).

### `chat_open(p_lead_id text, p_before bigint default null)`

Rate `chat_read`. `not_found` for a lead out of scope or removed. Returns `{status, keep_days,
turns, more, pending}`: `turns` are the caller's own turns on this lead, newest first, 10 a page
(`p_before` = a `request_id` gives the page before it, `more` says whether one exists);
`pending` is the caller's open turn on this lead (queued or running) or null. Logged as
`chat_read` only when at least one turn is returned.

A turn: `{request_id, asked_at, question, state, progress, progress_at, progress_detail, answer,
fail_reason, finished_at, waited_s}`.

- `question` is stored masked: emails, UPI handles, card, Aadhaar and PAN numbers, phone numbers
  (also when typed in groups: 10 to 13 digits in groups joined by single spaces, hyphens or dots,
  with an optional leading plus, such as `98765 43210` or `+91 98765-43210`; a date and time such
  as `2026-12-09 14:30` stays) and runs of 8 or more digits become `[EMAIL]`, `[UPI]`, `[CARD]`,
  `[AADHAAR]`, `[PAN]`, `[PHONE]`, `[DIGITS]` before it is stored; names are masked by the worker
  before any model sees the question. A question that ended before the worker masked it reads
  `[withheld]`. Masking is pattern-based: other ways of writing a number can still get through,
  so the panel asks people not to type names, numbers or emails.
- `state`: `queued`, `running`, `done`, `failed`, `expired`, `refused`.
- `progress`: `queued`, `reading` (the record is being read), `fetching` (the lead's call
  transcripts are being fetched: the first question on a lead takes about a minute longer),
  `transcripts` (the stored transcripts are being read), `asking` (the answer is being written),
  `checking` (the answer is being checked), `finished`; `progress_detail` may carry `calls`,
  `items`, `promises`, `group_leads`, and with the transcript steps `tx_missing` (calls being
  fetched), `waiting` (true: another question is fetching this lead's transcripts), `tx_calls`
  and `tx_total` (calls with a stored transcript, of all calls). The panel shows `fetching` and
  `transcripts` as part of its reading step.
- `answer` (only when `done`): `{text, not_in_record, citations: [{ref, kind, label, call_id,
  call_no, call_started_at, why, minute}], what_worked: null | {text, basis, refs,
  playbook_snippet_ids}, next_steps, coverage (full, partial, none), confidence (high, medium,
  low), model, prompt_version, written_at, transcripts}`. Render every text as plain text. A
  citation that carries a `call_id` links to that call. A citation of kind `transcript` (ref
  `T<call>.<n>`) is a passage of a call's transcript: its label reads like "Call 3, 2 Dec, at
  minute 14" and `minute` is where the passage starts. Answers written before 20261214002100 have
  no `transcripts` and no `minute`.
- `answer.transcripts`, counts only: `{used, calls, calls_stored, calls_used, passages, missing,
  reason}`. `used` says whether the answer read stored passages; `reason` (null when used) is why
  not: `off`, `budget` (today's allowance for fetching transcripts is spent), `source` (they could
  not be fetched just now), `db_full`, `user_cap` (the person started their fetches for today),
  `busy` (another question was still fetching them), `none_stored`. `missing` counts the calls left
  out by why: `not_loaded`, `not_found`, `masking` (could not be cleaned of personal details),
  `over_cap`, `no_transcript`.
- `fail_reason` (failed, expired or refused): `timeout`, `invalid_output`, `ungrounded`,
  `ungrounded_fact`, `ungrounded_quote` (the answer put four or more words in quotation marks
  that are in no passage it was given), `unsafe_output`, `floor`, `paused`, `unread`,
  `model_unavailable`, `model_failed`, `masking_refused`, `scope_lost`, `role`, `worker_lost`,
  `expired`; treat any other code as "something went wrong".

No browser function returns transcript text: a person sees only the answer (masked again by the
worker) and the short quotes the worker has checked against the passages it sent.

### `chat_ask(p_lead_id text, p_question text, p_client_key uuid)`

Rate `chat`; refused under maintenance. The question loses control characters (newlines stay),
runs of spaces become one, more than two blank lines become one; it must then be 2 to 500
characters (`invalid_argument`, `question`). `p_client_key` is a fresh uuid per ask
(`invalid_argument`, `client_key` when missing). Asks are serialised across all users until each
commits, so the day's cap and the queue limit cannot be overshot by people asking at the same
moment. Sending the same key again returns the same
request (nothing new is asked, counted or logged), so a retried request never asks twice; the
same key on another lead is `invalid_argument` (`client_key`). Returns `{request_id, state,
position, status}`:

- queued: `request_id`, `state` `queued`, `position` = questions queued ahead of it. Logged
  `chat_ask` with `filters` `{request_id}`.
- not available: `{request_id: null, state: "refused", position: null, status}` with the reason in
  `status`. Nothing is stored but the log row (`filters` `{refused: reason}`) and the count.

### `chat_poll(p_request_id bigint)`

Rate `chat_poll`. The caller's own question only, while its lead is still in the caller's scope;
`not_found` otherwise (another person's request and a missing one look the same). Returns the turn
plus `position` (while queued, else null) and `status`. Not logged.

Earlier turns: `useChatOpen` in `web/src/api/chat.ts` pages back with `p_before` (`loadEarlier`,
`allTurns`, `hasEarlier`).

Polling: first poll 2 s after the ask, then every 2 s until 20 s, every 3 s until 60 s, every 5 s
until 180 s (240 s once the turn has shown `fetching`); then stop and offer "Check again" (one
poll per press). Stop at once on a final state
(`done`, `failed`, `expired`, `refused`), on `not_found` and on `not_authorised`; wait 30 s after
`rate_limited`; do not poll while the tab is hidden. `web/src/api/chat.ts` implements this.

### `chat_clear(p_lead_id text)`

Rate `chat_read`; refused under maintenance. `not_found` for a lead out of scope or removed.
Deletes the caller's own finished turns on this lead (never an open one, never another
person's). The daily counts and the usage ledger are not touched. Logged `chat_clear` with
`rows_returned` = the turns deleted. Returns `{ok, deleted}`.

### For the worker (not callable by the app)

Schema `worker`, executable by `hub_worker` only. Every write is fenced on the request being
`running` under the caller's worker id; a lost fence returns false (or null) and writes nothing.

| function | does |
|---|---|
| `chat_claim(p_worker_id, p_lease_s 30-600, p_queue_max_s 30-900)` | expires questions queued longer than `p_queue_max_s`, then takes the oldest queued one: `{request_id, question, question_masked}` or null (never the lead or the user) |
| `chat_set_question(p_request_id, p_worker_id, p_question)` | stores the question as the worker's masker left it (1 to 600 characters) |
| `chat_context(p_request_id, p_worker_id, p_opts {turns 0-6, default 3})` | re-checks that the asker may still open the lead and builds the context from that lead only: `{today, lead, persona, story, calls, items, promises, exchanges, not_enrolled, skill_gaps, dials, activity, playbook, turns}`; on a failed check refuses the request and returns `{refused: "scope_lost" or "role"}`; null when the fence is lost |
| `chat_group(p_request_id, p_worker_id, p_opts {min 20-500, default 30; cell 5-100, default 10})` | the figures of enrolled leads like this one, counts of leads only (null when no group of `min` peers, or nothing of at least `cell` leads); while the flag `chat_peer_replies` is true (the default), also `peer_replies`: at most six advisor reply summaries (300 characters) from enrolled peers in the same group, only for objection themes this lead raised itself and that at least `cell` peers raised, never an id, date, call number, count, lead quote or advisor turn. Switch them off at once, no deploy: `update private.app_flag set value = 'false' where name = 'chat_peer_replies';`. Since 20261214002100 the figures are cached per lead per IST day in `private.chat_group_cache` (a lead without a group too): the fence and the access re-check run before the cache is read, the flag is read on every call (off: `peer_replies` removed from what is returned), and only the day's first question about a lead computes them. Because the cached figures carry other leads' reply summaries, the whole cache is cleared whenever any lead is erased (a row in `private.erasure_suppression`), marked removed or deleted (triggers on those tables), and a row computed before the last such clear (`private.chat_group_cache_reset`) is never served |
| `chat_heartbeat(p_request_id, p_worker_id, p_lease_s, p_progress default null, p_detail default null)` | extends the lease, records the step (`reading`, `fetching`, `transcripts`, `asking`, `checking`): `{held, cancel_requested}` (`cancel_requested` is always false) |
| `chat_finish(p_request_id, p_worker_id, p_state done or failed, p_answer, p_fail_reason, p_run)` | ends the request, adds its tokens to the ledger, logs `chat_answer`. Limits, checked on the stored jsonb with `pg_column_size` (bytes, not characters of the JSON text, which is smaller): `p_answer` at most 16,384 bytes, `p_run` at most 1,024 bytes; over either, or a missing answer or reason, raises `invalid_argument` (22023) with `details` `p_answer`, `p_run` or `p_fail_reason`, and nothing is written. `ran` (and the asker's day count) is added when `run.ran_model` is true; the worker sets it whenever the model may have run (a timeout, a failed or refused CLI call), the cautious side |
| `chat_reclaim()` | running requests whose lease passed become failed (`worker_lost`); questions queued over 15 minutes expire. A lost request whose progress had reached `asking` or `checking` may have called the model, so it is also counted as `ran` in `chat_usage` and in the asker's day count, on the IST day it was asked: a run that never reported cannot slip past the caps. Returns `{failed, expired, ran}` |
| `prune_chat(p_keep_days 3-90)` | deletes finished turns asked before that many IST days ago, per-person day counts older than 35 days, ledger rows older than 400 days and group cache rows computed more than two IST days ago: `{chat_request, chat_user_day, chat_usage, chat_group_cache}` |

The worker reads chat's ledger through the view `worker.chat_usage` (one row per IST day: asked,
ran, failed, expired, refused, tokens, seconds) and publishes chat's status in `sync_state`
(`analysis` / `chat`), which `admin_ops_status` already lists. Since 20261214002100 `chat_usage`
also counts `tx_fills`, `tx_fill_failed`, `tx_bq_bytes`, `tx_handoff` (calls the analysis handed
to the store) and `tx_evicted` (leads evicted for the cap), and `chat_user_day.fills` the fetches
one person started (read them with `worker.chat_tx_stats()`; the view keeps its columns).

### Call transcripts for the chat (20261214002100)

The store keeps masked call transcripts per lead, for the chat only: `private.chat_tx_lead` (one
row per lead: stored size, last question, fill lease, the IST day of the last fetch),
`private.chat_tx_call` (one row per call: the whole masked call in compact form, one line per
speaker turn `L` the lead, `A` the advisor, `S1`, `S2` a speaker the transcript does not name,
`-` no label; passage offsets; the counted size) and `private.chat_tx_miss` (calls that cannot be
stored now, and until when). RLS on, no policies, no grant to any role; nothing in the `api`
schema reads them and they are not in `worker.export_rows`. All three cascade with the lead and
the call. The group cache (`private.chat_group_cache`, with its one-row reset time
`private.chat_group_cache_reset`) has the same protections. Only masked text is stored: the worker masks every transcript first, and the database
refuses a body its own patterns (`private.chat_mask_basic`) would change (`sql_refused`).

Switch and limits: the flag `chat_transcripts`, deployed as `{"use": false, "handoff": false,
"fill": false, "cap_mb": 12, "db_stop_mb": 455, "recent_days": 10, "unasked_days": 10,
"keep_days": 30, "lead_max_kb": 300, "user_fills_day": 10}`. `use`: answers read stored passages;
`handoff`: the call analysis hands masked transcripts to the store; `fill`: a question may fetch
missing calls from the transcript source. Each part takes effect only when the worker's
`HUB_CHAT_TX` is on too, and is read per request. A missing or malformed flag is all off;
booleans must be JSON booleans; numbers are clamped: `cap_mb` 0 to 2000 (MB of 1,048,576 bytes
counted; 0 stores nothing), `db_stop_mb` 300 to 100000 (no write while the database is at or
above it; the size is read at most once a minute), `recent_days` 0 to 30, `unasked_days` 1 to 30,
`keep_days` 7 to 90, `lead_max_kb` 50 to 1000, `user_fills_day` 0 to 50.

Isolation: every function keyed by a request is fenced (running, the caller's worker id, a live
request lease; null or false otherwise) and re-checks that the asker may still open the lead
(the rules of `chat_context`), refusing the request with `scope_lost` or `role`. The lead is
always the request's own (or, for the hand-off, the call's own), read in SQL; every write checks
that each call belongs to that lead with that transcript id, and every read joins the call again,
so a call that moved to another lead or points at a newer transcript is never read under the old
lead. Nothing searches across leads.

| function | does |
|---|---|
| `chat_tx_plan(p_request_id, p_worker_id, p_opts {masker (required), fill_max_calls 1-100, default 40})` | which of the lead's calls with a transcript are stored (this masker), missing, or held back by a live miss; with `use` on, marks the lead as asked about and decides `fill`: `none`, `off`, `busy` (another request holds the 300 s fill lease), `today` (already claimed this IST day, whatever the outcome), `later` (back-off after a failed fetch), `user_cap`, `db_full`, or `claimed` (this request now holds the lease; the day and the person's fetch are counted at the claim). Returns `{conf: {use, fill}, calls_total, stored, missing: [{call_id, transcript_id, call_no, started_at, source_call_at, approx}], skipped: {reason: n}, fill}`, plus `fill_token` and `lead_key` (the lead id, the source's key) only when `claimed`; `{refused}` or null |
| `chat_tx_put(p_request_id, p_worker_id, p_fill_token, p_calls)` | at most 10 `{call_id, transcript_id, body, starts, at_s, turns, masker}`, newest call first, under the claimed lease only (null otherwise); each call is checked (shape, the request's lead, its transcript id, lead not removed or suppressed, the SQL masking check), then the per-lead cap and the store's cap, evicting whole leads as needed; the size is counted in SQL. Returns `{stored, refused: {reason: n}, over_cap, db_full, evicted}`; reasons `invalid`, `no_call`, `other_lead`, `transcript_changed`, `lead_removed`, `sql_refused`, `lead_max`, `over_cap`, `db_full` |
| `chat_tx_fill_done(p_request_id, p_worker_id, p_fill_token, p_result)` | ends a fetch: `p_result` `{failed, bq_bytes, misses: [{call_id, transcript_id, reason}]}` (reasons `not_found` 7 days, `masking_refused` until the transcript changes, `over_query_cap`, `over_fill_cap`, `too_long` one day; only calls of the request's lead); a failed fetch sets a 30-minute back-off; releases the lease and adds to `chat_usage`. Returns whether the fence and the token held |
| `chat_transcript(p_request_id, p_worker_id, p_opts {call_nos (at most 5), max_chars 10000-200000, default 60000})` | the lead's call index (every call, oldest first: `{call_id, call_no, started_at, duration_ms, connected, stored, parts, chars, missing_reason}`) and its passages `{call_id, call_no, started_at, seq, at_s, text, rank}`, ranked by full-text search inside this lead only against the request's own stored question: named calls first, then rank, then the newer call, then position, cut at `max_chars`. Writes nothing; reads nothing stored while `use` is off. Returns `{calls, passages, stored_calls, total_calls}`; `{refused}` or null |
| `chat_tx_handoff_want(p_keys)` | at most 10 `{call_id, transcript_id, masker}` from an analysis batch: which the store wants (`handoff` on, the call has that transcript, its lead is not removed or suppressed, not stored already with that masker, no live miss, and the call started within `recent_days` or its lead already has stored calls). No text crosses. `{want: [call_id]}` |
| `chat_tx_handoff_put(p_calls)` | stores wanted calls of an analysis batch, the lead taken from each call; the checks and caps of `chat_tx_put` and the want rule again. `{stored, refused, over_cap, db_full}`; extra reasons `off`, `already_stored`, `not_wanted` |
| `prune_chat_tx(p_masker)` | nightly retention (the worker runs it whether `HUB_CHAT`, `HUB_CHAT_TX` and the flag are on or off, so stored text never outlives its retention after a switch-off): calls of leads nobody asked about whose newest stored call is older than `unasked_days`, of leads last asked about more than `keep_days` ago, rows whose call moved, changed transcript or is gone, whose lead is removed or suppressed, or of another masker version; miss rows 30 days after they lapse or whose transcript changed; lead rows with nothing left; then evicts down to 90% of the cap when over it. Returns the counts `{chat_tx_unasked, chat_tx_expired, chat_tx_stale, chat_tx_miss, chat_tx_lead, chat_tx_evicted}` |
| `chat_tx_stats()` | counts only, no id: `{leads, calls, bytes, cap_mb, cap_bytes, share, db_bytes, db_stop_mb, db_full, use, handoff, fill, misses, fills_live, today: {fills, fill_failed, bq_bytes, handoff, evicted, answers_used}}` |

Eviction (at every write, under one advisory lock so two writers cannot both pass the cap): when
the store's counted total would pass the cap, whole leads are evicted until it is at most 90% of
the cap: leads nobody asked about first (oldest newest call first), then asked leads by oldest
last question; never the lead being written, a lead asked about in the last 10 minutes, or a lead
with a live fill lease. A call that still does not fit is not stored and waits a day
(`over_fill_cap`). Deleting rows does not shrink the database files; to give the space back at
once, truncate the three tables (see the production runbook).

## Reference tables (schema `app`, select only)

Readable by any signed-in user with a role (a user without one sees no rows):

| table | what |
|---|---|
| `app.persona` | `pid, name, one_liner, rule, discovery_questions, how_to_sell, tier, portrait, confirm_by_asking, mix_up_with, mix_up_note` |
| `app.persona_stat` | `pid, as_of, stats` |
| `app.approach_stat` | `pid, objection_theme, approach_code, as_of, leads, enrolled, rate, rate_low, rate_high, gate_passed, example_exchange_ids` |
| `app.program_fact` | approved and currently valid rows only: `fact_id, topic, text, value, valid_from, valid_to, approved_by, approved_at, version` |
| `app.playbook_snippet` | active rows only (see `persona_page` for the shape) |
| `app.taxonomy_label` | `code, kind (pain, motivation, gap, outcome, objection, question, approach, other, advisor_factor), label, description, taxonomy_version` |

Persona names, definitions, labels and playbook text are private content loaded by an operator;
they reach the app only from these tables at run time.

## Admin and leadership functions

All are logged (`admin`, with `filters.fn` naming the function) and share the `admin` limit.
Writes are refused under maintenance.

### Leadership allowlist (admin, leadership)

- `admin_list_leadership()` → `[{email, added_by, added_at, note}]`
- `admin_add_leadership(p_email, p_note default null)` → `{ok, email}`; company domain only.
- `admin_remove_leadership(p_email)` → `{ok, email}`; `not_found` when absent.

### Program facts (admin, leadership)

Life cycle: a fact is a **draft** until approved; approving makes it **current** and retires
the topic's previous current fact; an approved fact is never edited in place (saving it creates
the next version as a draft); **retired** facts stay for the record. Only current facts are
visible in `app.program_fact` and `persona_page`.

- `admin_list_program_facts(p_topic default null, p_include_retired boolean default false)` →
  `[{fact_id, topic, text, value, valid_from, valid_to, approved_by, approved_at, version,
  state (draft | current | scheduled | retired)}]`, by topic, newest version first.
- `admin_save_program_fact(p_topic, p_text, p_value jsonb default null, p_fact_id default null)`
  → `{ok, fact_id, topic, version, state: "draft"}`. No `p_fact_id`: a new draft (next version of
  the topic). A draft's id: edits it. An approved fact's id: a new draft version (the topic cannot
  change). `topic` is lower snake case; `text` 1 to 4000 characters.
- `admin_set_program_fact_state(p_fact_id, p_action)` with `approve` (a draft), `retire` (a
  current fact) or `delete` (a draft) → `{ok, fact_id, state, retired_previous}`; a wrong state is
  `invalid_state`.

### Playbook snippets (admin, leadership)

Same life cycle: **draft**, **active**, **retired**. Approving activates the snippet and
deactivates the active one with the same persona and trigger. A snippet can be approved only
while every fact it cites is current.

- `admin_list_playbook_snippets(p_pid default null, p_include_retired boolean default false)` →
  `[{snippet_id, pid, trigger_kind, trigger_code, text, fact_ids, evidence_exchange_ids,
  evidence_n, evidence_enrolled, approved_by, approved_at, version, active, state}]`.
- `admin_save_playbook_snippet(p_pid, p_trigger_kind, p_trigger_code, p_text, p_fact_ids bigint[]
  default '{}', p_evidence_exchange_ids text[] default '{}', p_snippet_id default null)` →
  `{ok, snippet_id, version, state: "draft", evidence_n, evidence_enrolled}`. `p_pid` null means
  any persona; `trigger_kind` is `pain`, `objection` or `motivation`; at most 20 facts (must
  exist) and 50 evidence exchanges (must exist on a lead that is not removed). `evidence_n` and
  `evidence_enrolled` are computed from the exchanges.
- `admin_set_playbook_snippet_state(p_snippet_id, p_action)` with `approve`, `retire` or
  `delete` → `{ok, snippet_id, state, deactivated_previous}`.

### Access log (admin, leadership)

`admin_access_log(p_email default null, p_from date default null, p_to date default null,
p_action default null, p_cursor default null, p_size int default 50)` → `{rows, next_cursor}`,
newest first. Dates are IST days, inclusive. `p_action` is one of `list, search, open_lead,
lead_activity, call_card, mark_promise, export, signin, admin, chat_ask, chat_answer, chat_read,
chat_clear, lead_load`. Each row `id, at, user_id, email,
name, app_role, action, lead_id, filters, rows_returned`. Reading the log is itself logged.

### Users and people (admin)

- `admin_list_users(p_q default null, p_cursor default null)` → `{rows, next_cursor}`, 100 a page
  by email. Accounts that have signed in: `user_id, email, person_id, name, role_at_signin,
  role_now, resolved_from, resolved_at, disabled, disabled_at, created_at, last_active_at`.
  `p_q` matches email or HR name.
- `admin_set_user_disabled(p_email, p_disabled)` → `{ok, email, disabled}`; effective on that
  user's next call; an admin cannot change their own access.
- `admin_list_people(p_q default null, p_cursor default null)` → `{rows, next_cursor}`, 100 a page
  by name. People in HR: `person_id, name, email, level, role_hr, role (as resolved now; none
  when inactive), pod, manager_email, manager_name, is_active, hr_synced_at, leads, signed_in,
  disabled`, and since 20261215002200 `team_pod, team_manager_id, team_manager_name, team_from
  (hr | mapping | hr_fallback | none), mapped_pod, map_state` (the person's team for the current
  source, and how the pod mapping placed them). Also the person picker for owner aliases and pod
  leaders.
- `admin_unmatched_owners()` → `{unmatched: [{owner_name_raw, leads}], no_manager: [{person_id,
  name, email, leads}]}`.
- `admin_add_owner_alias(p_alias, p_person_id)` → `{ok, alias, person_id}`; leads move at the
  next facts sync.

### Work calendar (admin)

- `admin_list_work_days(p_from date default today - 30, p_to date default today + 365)` →
  `{from, to, days: [{day, is_working_day, weekday_default, note}]}`, only days that differ from
  Monday to Friday or carry a note. At most about three years per call.
- `admin_set_work_day(p_day, p_is_working, p_note default null)` → `{ok, day, is_working}`.

### Ops (admin)

`admin_ops_status()` returns:

- `server_time`, `today`
- `lanes`: for `facts`, `analysis`, `housekeeping`: `last_ok_at, age_minutes, last_status,
  last_started_at, last_finished_at, running`
- `runs`: the latest 30 `sync_run` rows (`error` cut to 500 characters, `duration_s`)
- `sync_state`: every watermark row (`lane, source, watermark, updated_at, age_minutes, detail`).
  The row `facts` / `db_size` is the database-size watch, written by the worker at the end of
  every facts run: `detail` = `{size_bytes, size_mb, limit_mb, warn_pct, crit_pct, pct, level
  (ok | high | critical), largest: [{table, bytes}] (the five largest tables with their indexes),
  measured_at}`, or `{error}` when the measurement failed. No row when the watch is off
  (`HUB_DB_SIZE_LIMIT_MB=0`) or nothing was measured yet. The Ops page shows it in its own
  "Database size" card. A megabyte here is 1,048,576 bytes.
  The row `facts` / `schedule` (no watermark) is the worker's facts schedule, written at start-up
  and whenever the stored copy differs: `detail` = `{facts_max_age_s, times}` (the `facts_stale`
  limit in seconds and the IST times `HH:MM`); `data_freshness` reads its limit.
  The row `facts` / `pod_mapping` (no watermark) is the pod mapping's health, written by every
  facts run when the mapping is configured; `admin_teams` reads it (see Teams and pods).
- `model`: `paused`, `paused_until` (null when not paused or paused with no end),
  `health` (`{last_ok_at, updated_at, detail}` of the model health check, or null)
- `queue`: `by_state` (queued, running, delayed, done, failed, skipped),
  `by_priority_waiting` (`"1"`, `"2"`, `"3"`), `oldest_waiting_at`, `waiting_over_2h`,
  `done_last_24h`, `failed_last_24h`
- `failed_jobs`: the latest 20 (`call_id, transcript_id, lead_id, attempts, last_error, created_at, finished_at`)
- `transcripts`: `by_state`, `seen_last_24h`, `closed_last_24h` (`[{reason, n}]`)
- `calls`: counts by `analysis_state` of the stored calls (calls that connected, by default)
- `daily`: the last 7 IST days, newest first: `day, analysed, median_minutes, p90_minutes`
  (transcript seen to analysis done) and `quote_pass_rate`

`admin_resume_queue()` → `{ok, was_paused_until, released}`: "Resume queue" (design 7.9). Clears
the model pause and puts delayed jobs back in the queue.

### Teams and pods (admin)

Admin only (not leadership); rate action `admin`; every call is logged as `admin` with `fn`.
A pod is keyed by its label in lower case with single spaces (`pod_key`).

`admin_teams()` → the whole section:

```json
{"team_source": "hr",
 "mapping": {"configured": true, "status": "ok", "reason": null, "read_at": "...",
             "last_good_at": "...", "spellings": 70, "with_pod": 69, "empty": 1,
             "conflicts": 0, "labels": 9},
 "people": {"active": 70, "placed_by_pa_name": 64, "placed_by_alias": 1, "no_row": 3,
            "empty_pod": 1, "conflict": 0, "ambiguous": 0, "not_loaded": 0,
            "pod_differs_from_hr": 50},
 "pods": [{"pod": "Pod Alpha", "pod_key": "pod alpha", "in_use": true, "active_members": 9,
           "owned_leads": 610, "decision": "undecided", "leader": null, "decided_by": null,
           "decided_at": null,
           "proposal": {"kind": "leader", "person_id": 41, "name": "...", "note": "name_in_managers_pod"},
           "warnings": ["undecided"]}],
 "unmapped_people": [{"person_id": 77, "name": "...", "map_state": "no_row", "hr_pod": "Pod Beta"}],
 "unmatched_spellings": [{"pa_name": "...", "pod": "Pod Beta", "match_state": "none"}],
 "warnings": {"pods_undecided": 2, "leaders_inactive": 0, "leaders_not_manager": 0,
              "people_unplaced": 4, "spellings_ambiguous": 0, "out_of_step": 0,
              "mapping_held": false},
 "apply": {"pending": false, "since": null, "remaining": 0},
 "preview": {"to": "pod", "leads_checked": 4000, "leads_changing": 312,
             "leads_gain_manager": 40, "leads_lose_manager": 25, "leads_move": 247,
             "leads_pod_changing": 1800, "people_changing": 11,
             "managers": [{"person_id": 41, "name": "...", "is_active": true, "signed_in": true,
                           "leads_now": 2100, "leads_after": 2290, "leads_in": 210, "leads_out": 20}]}}
```

- `mapping`: from the facts run's health row; `configured` false and `status` `off` when there is
  none. `status` `held` (the last read was empty, shrank or had too many pods) or `error` (it
  could not be read, or the row is damaged) means the stored mapping of `last_good_at` is still
  used. Damaged numbers or times are null, never an error.
- `pods`: every pod in use (the team pod of an active person or of the owner of a lead that is
  not removed) and every decided pod (`in_use` false when nobody is in it now), by `pod_key`.
  `decision` is `leader`, `no_leader` or `undecided`; `leader` is `{person_id, name, is_active,
  role}` with the role as resolved now. A leader who is no longer active, or no longer a manager,
  leadership or admin, manages nobody (warnings `leader_inactive`, `leader_not_manager`). `warnings`: `undecided` (in use, no decision),
  `leader_inactive`, `leader_not_manager`.
- `proposal` (never adopted by itself): `no_leader` with note `configured_no_leader` for the pods
  the worker's source file lists as leaderless; else `leader` with note `name_in_managers_pod`
  when exactly one active person of the managers' pod (anyone active when it is not set) has the
  pod's label as a whole word of their HR name or PA name; else `none` with `no_candidate` or
  `several_candidates`.
- `unmapped_people`: active people the mapping does not place (`map_state` `no_row`,
  `empty_pod`, `conflict`, `ambiguous`, or `not_loaded`), at most 200, by name; empty while the
  mapping is not configured. Their HR pod is used. `unmatched_spellings`: names in the mapping with
  a pod that match nobody or more than one person, at most 200.
- `preview`: towards the other source: every lead that is not removed, its manager now against
  the manager it would have. `managers`: at most 100, most changed first; `leads_now` and
  `leads_after` count leads they manage (never their own). `leads_pod_changing` is null towards
  HR. `warnings.out_of_step` is the same comparison for the current source: 0 unless an apply is
  under way (`apply.pending`), else a fault to report.

`admin_decide_pod(p_pod text, p_decision text, p_person_id bigint default null)` →
`{ok, pod, decision, person_id, team_source, people_changed, leads_changed, applied, remaining}`.
`p_decision` is `leader` (then `p_person_id` is required: active in HR and a manager, leadership
or admin, else `invalid_argument` detail `leader_not_manager`; unknown: `not_found`),
`no_leader` or `undecided` (the decision is removed). Other refusals (`invalid_argument`): detail
`pod` (empty, or over 100 characters once spaces are single), `decision`, `person_id` (given when
not `leader`, or missing for `leader`). In HR mode no lead ever changes (`applied` and
`leads_changed` 0); `remaining` is how many leads are out of step and would move with an explicit
`admin_apply_teams` (0 in a healthy state). In pod mode the pod's people get their new manager at
once and the first 5,000 leads move in this call; `remaining` leads move with `admin_apply_teams`.

`admin_set_team_source(p_source text, p_expect_leads integer, p_batch integer default 5000)` →
`{ok, changed, from, source, team_source, people_changed, leads_changing, applied, remaining}`.
`p_source` is `hr` or `pod`; `p_expect_leads` is the preview's `leads_changing` the admin read;
`p_batch` is clamped to 500 to 20,000. The same source again returns `changed: false` and writes
nothing. Refused with `invalid_state` and a detail:

| detail | when |
|---|---|
| `mapping_not_loaded` | to `pod`: no good mapping has been read yet |
| `pods_undecided` | to `pod`: a pod in use has no decision |
| `preview_stale` | the preview no longer gives `p_expect_leads` |
| `admin_busy` | another admin's team change is running (also for the other two writes) |
| `sync_running` | a facts run holds the teams lock, for its whole write transaction (also for the other two writes) |
| `preview_mismatch` | after the people's teams, the leads to move differ from the preview (rolled back; never expected) |

In one transaction: the switch, every person's team, and the first batch of leads.

`admin_apply_teams(p_batch integer default 5000)` → `{ok, team_source, people_changed, applied,
remaining}`: moves the next batch of leads, in `lead_id` order, to their team manager. Idempotent;
the Admin page calls it until `remaining` is 0 after a flip or a pod-mode decision, continues after
a reload while `apply.pending` is true (an admin call moved a batch in the last 30 minutes), and
otherwise only when an admin presses "Apply now". Each call reads the leads once; on 76,000 invented
leads every team call took under 0.7 s.

For the worker (not callable by the app): `worker.lock_teams()` (the facts run's first statement
in its write transaction: waits for the teams lock, so an admin change never runs beside a run;
admin calls only try it and answer `sync_running`) and `worker.apply_person_teams()` →
`{team_source, people_changed}` (every person's `team_pod`, `team_manager_id` and `team_from` for
the current switch; the run then writes each lead's manager as its owner's `team_manager_id`).
The worker writes the stored mapping through `worker.pod_member` and `worker.person.mapped_pod`
and `map_state`; it has no view on the pod decisions or on the switch. In pod mode a trigger on
the lead table gives any lead written with another manager its owner's team manager. The nightly
`worker.access_check()` writes the pod rule out again in pod mode.

## Export to Excel (20261219002600)

The browser builds the workbook; the database hands it the data through the functions below, with
the same scope and filters as every other read. A file never exists on any server.

**Who may export.** The flag `export_roles` (default `["pa", "manager", "leadership", "admin"]`)
names the roles that may; `[]` switches export off for everyone at once. It is read on every call,
pages included: a role taken out of it mid-export gets `not_authorised` on its next page. Each
caller exports only their own scope.

**Cap.** The flag `export_max_rows` (default 100000; a missing or malformed value counts as the
default) is the most leads one leads export may hold. Above it the export does not start; a run
keeps the cap it started with and never sends more leads than that.

**Audit.** One access-log row per export, action `export`, written at the start (so a cancelled or
failed export is still on record): for a leads export `lead_id` null, `rows_returned` the leads
counted at the start and `filters` `{kind: "leads", export_id, filters, sort, today, total, cap}`
(`cap` is the most the run can ever send); for a lead export `lead_id` set, `rows_returned` 1 and
`filters` `{kind: "lead", export_id}`. Pages write no log row, with one exception: when a leads run
ends having sent a different number of leads than it counted at the start, a closing row records
the final count. Closing row: action `export`, `lead_id` null, `rows_returned` the leads sent,
`filters` `{kind: "leads", export_id, stage, sent, planned, cap, more_exist}` with the start row's
`export_id`. `stage` is `finished` when the page that ends the run writes it, or `expired` for a run
that stopped early (cancelled, closed tab): such a run is settled once its 30 minutes are over, by
the next export start of anyone, and always before the run is deleted; until then the run holds the
count, and nothing more can leave an expired run (a page still running when it was settled is
refused). Asking for the finished run's last page again writes another `finished` row only when it
raises the count; the latest closing row of a run holds its count. No closing row when the count
is unchanged.

What the count guarantees: it is the number of leads the caller's file holds when every answer
arrived, and never less than that. A page asked for again adds only the leads beyond the lost
answer's count, so in one rare case the log counts fewer leads than were served: a lead in that
page's range stopped matching while another started, in the seconds between the lost answer and
the repeat; both were served and they are counted once. Both are leads of the caller's scope that
`list_leads` would show the caller. A lead export's row is never merged with any other row (the once-a-day merging of the call
list's rows applies to `list` rows only); the lead export's data then comes from `open_lead` and
`lead_activity`, which write their own rows as always. The admin access log shows `export` rows as
"Exported".

**Runs.** A start opens a run (`private.export_run`, not readable by the app): who, the filters as
sent (checked again on every page) and the sort, the IST day at start, the leads counted
(`planned`) and the cap. Each start deletes every run older than 2 days, anyone's. A run is the
caller's own: another user's run, or an unknown
id, is `not_found`. It expires 30 minutes after its start (`invalid_state`, detail
`export_expired`: say "The export took too long and stopped. Export again.").

### `export_leads_start(p_filters jsonb default '{}', p_sort text default 'priority')`

Rate `export`. Filters and sort exactly as `list_leads` (the same keys, including the formatted-date
keys, and the same `invalid_filter` details and `invalid_sort`); `null` means the default.

- Within the cap: `{ok: true, export_id, total, cap, today, generated_at, page_size: 2000}`.
  `today` is the IST day the run is pinned to: every page computes the to-do state and the
  formatted-date months with it, so an export that runs past midnight (or past the 1st of a month)
  keeps the window and stages it started with. `generated_at` is the server's time of the start
  (use it as "Exported at", never the browser clock).
- Over the cap: `{ok: false, reason: "too_many_rows", total, cap, today}`; no run, no log row.
  Tell the user the count and the cap and to narrow the filters; do not offer a retry.

### `export_leads_page(p_export_id uuid, p_after text default null)`

Rate `list`. The run's next page: at most 2,000 leads, **in lead-id order** (not the chosen sort),
read with the run's stored filters and day, and the caller's scope and access as they are now
(checked on every page: a user disabled mid-export gets `not_authorised`; a lead that left the
caller's scope since the start is simply not sent).

- `p_after` is `null` for the first page, then the previous page's `next_after`. Sending the
  previous page's `p_after` again (its answer was lost) returns that page's whole lead-id range again
  (`repeated: true`): every lead in it that matches now, up to and including the page's last lead,
  so a lead that started to match inside the range is in the repeat and none of the page's leads is
  skipped. Use the repeat's rows in place of the lost answer. `sent` grows by the leads beyond the
  lost answer's count and never goes down; its `next_after` continues the run after the same lead
  (unless the cap cut the range: then the run is done with `more_exist`). The page that finished
  the run is served again the same way (its whole range, bounded by the cap); the run stays
  finished and `next_after` stays null. The last page may be asked for again as often as the `list`
  rate allows. Anything else is `invalid_cursor`: a run moves forward only.
- Returns `{rows, next_after, sent, planned, cap, more_exist, repeated}`. `next_after` is null when
  the run is done; after that every page is empty. `sent` is the leads this run has sent so far
  (the server's own count, the one the audit records; count the file's leads from the rows), `planned` the leads counted at start, `cap` the run's cap. A run goes on
  until no matching lead is left, so `sent` can end above `planned` (leads that started to match
  during the export, after the position reached) or below it (leads that left the caller's scope
  or the filters); state both numbers in the file. A lead that starts to match before the position
  already reached is not sent (the run moves forward only). `more_exist` is true only when the cap
  stopped the run while more leads matched (a page with no room left under the cap returns no rows
  and says so): the file then lacks the last ones by lead id; say so and
  suggest narrowing the filters.
- Each row: `lead_id, entry_date, role_domain, experience_band, city, persona_code,
  persona_suggested, lead_status, status_bucket, enrolled, prior_customer, todo_state,
  promise_due, followup_on, last_call_at, calls, connected_calls, owner_name, pod, sort_key`.
  Every field except `sort_key` has the meaning and value it has in a `list_leads` row (computed
  with the run's day; `promise_due` is set only while `todo_state` is a promise stage). `sort_key`
  is the key `list_leads` orders by for the run's sort, whose ties `list_leads` breaks by `lead_id`
  in the database's collation. The pages arrive in exactly that lead-id order, so keep the rows in
  arrival order and sort them by `sort_key` alone with a stable sort to get the table's order; never
  compare lead ids in the browser (its string order is not the database's collation). Like `list_leads`, no column is
  withheld by role; the browser applies the table's column rule (no PA or pod for an advisor, PA
  for a manager, both for leadership and admin). No quotes, no lead names or contacts.

### `export_lead_start(p_lead_id text)`

Rate `export`. A lead outside the caller's scope (or unknown, or removed) is `not_found`; a
malformed id `invalid_argument` (`lead_id`). Returns `{export_id, today, generated_at}`. The lead's
data then comes from `open_lead` and every page of `lead_activity`.

### Deploy and rollback

Database first, then the web (its buttons call these functions). Roll back the web first, then the
down migration, which drops the functions, the run table, the two flags and the rate action and keeps
the access-log rows. Export can be switched off at once, without a deploy, by setting `export_roles` to `[]`.

## Load this lead (20261225003200)

A lead the nightly step removed can be asked for again by its exact id. The worker looks it up,
stores it with its whole call history and puts saved analysis back (never a model run). Off while
the flag `lead_load_roles` is `[]` or the worker runs without `HUB_LEAD_LOAD=on`.

**Every negative is the same answer.** An id the dashboard never held, an erased id, someone else's
stored lead and someone else's removed lead all end `not_available`, never before the request's
release time, so neither the answer nor its timing says that a lead exists. `ready` is decided at
read time by the rule of `open_lead`. **What was typed is kept only when the dashboard holds that
id**: otherwise the request and the access log hold no id.

### `lead_load_status()`

`{available, reason, opens_at}`. `reason`: `role`, `off` (hide the offer for both), `limit` (the
day's loads or lookup allowance are spent), `user_day_cap`, `busy` (too many open requests), `hours`
(outside working hours: accepted, loads after `opens_at`), `worker_down` (accepted), or null. Not
logged.

### `lead_load_ask(p_lead_id text, p_client_key uuid)`

`p_lead_id`: 7 to 12 digits, else `invalid_argument` and nothing is stored. Refused while writes are
paused. Returns `{request_id, state, status}`:

- `queued`: poll `request_id`. A retry with the same client key returns the same request;
- `ready`: the caller can open the lead now (`request_id` null);
- `refused`: see `status.reason` (`request_id` null).

Logged as `lead_load` with `{request_id}`, `{ready: true}` or `{refused: reason}`.

### `lead_load_poll(p_request_id bigint)`

The caller's own request, else `not_found`. `{state, analysis?, opens_at?}`:

| state | meaning | poll again |
|---|---|---|
| `loading`, `slow` | waiting or being loaded; `slow` from 3 minutes after the ask | yes |
| `paused` | the worker is not running in working hours | yes, slowly |
| `asleep` | outside working hours; `opens_at` | no |
| `limit` | the day's limit is reached; the request waits until `opens_at` or runs out after 14 hours | no |
| `ready` | open the lead; `analysis` is `restored`, `partial`, `restoring`, `none` (never analysed) or null | no |
| `not_available` | no lead with this id that the caller can open | no |
| `failed`, `expired` | ask again | no |

A loaded lead is kept `HUB_LEAD_LOAD_KEEP_DAYS` (14), then the nightly step may remove it again unless
it became active.

An asker who may not open a lead loaded for someone else in the same batch is answered before that
lead is stored. A lead put under erasure keeps no id in its requests: they read exactly as an id
never held (a request being loaded is answered `not_available` at once, still released at its
release time), so they end the keep reason and still count in the asker's day.

### The worker's functions

`lead_load_claim`, `lead_load_scope`, `lead_load_extend(p_worker_id, p_lead_id or null for all,
p_lease_s 60-1800)` (renews this worker's lease before each lookup, store and restore; 0 means a
reclaim took the requests back and the lead is left), `lead_load_decline` (the askers out of scope of
a lead about to be loaded), `lead_load_mark_loaded` (in the store's transaction: 0 rolls the store
back), `lead_load_finish`, `lead_load_fail`, `lead_load_reclaim`, `lead_load_counts`,
`prune_lead_load`. Each lookup and the restore's archive read wait at most 120 s a call.

### Deploy and rollback

Database, then worker, then web. To switch it off at once:
`update private.app_flag set value = '[]' where name = 'lead_load_roles';`. Run the down migration
before the one of 20261219002600. Leads already loaded stay ordinary stored leads. The down migration
puts the access-log action check back NOT VALID, so the `lead_load` rows already written stay.

## Not built yet

The nightly job fills `app.persona_stat` and `app.approach_stat` (in the dev
stack the seed fills them with invented numbers); `approach_stat` stays empty until the analysis
writes approach codes.

The nightly access check's result is in `sync_state` (`housekeeping` / `access_check`: `status`
ok, failed or error, `users_checked`, `differences`, `users` as opaque keys with two counts) and
in the housekeeping run's `rows.steps.access_check`; both already reach `admin_ops_status`
(`sync_state`, `runs`), whose shape is unchanged.

## Today's call list and the pre-call brief (20261216002300)

Computed when read, from stored rows; no model runs. Rate limits: `call_list` and
`call_list_team` count against `list`, `lead_brief` against `open` (shared with `open_lead`),
`call_list_mark` against `mark`; every call counts.

Access log. The app re-reads the lists in the background every few minutes, so `call_list` and
`call_list_team` write at most ONE `list` row per user, function and target per IST day:
`filters` `{fn: "call_list", pa}` (the advisor whose list it is: the caller's own, or the one
named) or `{fn: "call_list_team", pod}`, `rows_returned` the rows of the first read that day. A
later read finds that row with the user's own rows since the start of today
(`access_log_user_at_idx`) and writes nothing. `lead_brief` writes `open_lead` for the lead with
`filters` `{view: "brief"}` on every read, and `call_list_mark` writes `list` for the lead with
`filters` `{fn: "call_list_mark", done}` on every call: each is about one lead.

Expected volume, 200 advisors and 10 managers, 30 briefs and 30 ticks per advisor per day: about
200 own-list rows, at most about 200 manager rows (their table and each advisor's list they
open) and a few leadership pod rows, so about 400 list rows a day (under 0.1 MB a day at about
180 bytes a row with its index entries) instead of one row per background read (about 14,000 a
day); plus about 6,000 brief rows and 6,000 tick rows a day (about 2 MB a day, about 200 MB over
the default 90-day retention of `HUB_ACCESS_LOG_KEEP_DAYS`), which is the price of logging every
lead read.

**Which number backs which figure ("calls to make today").** Two rules exist on purpose for now:

| Figure | Function and field | Rule |
|---|---|---|
| Home tile "Calls to make today" (advisor) and "called so far" | `call_list.total`, `call_list.called_today` | this list's rules (below) |
| The list under the tile | `call_list.rows` | the same call: the tile and the list never disagree |
| "Today's calls by advisor" and its "Team: N to call today" (managers, leadership per pod) | `call_list_team.rows[].to_call`, `totals.to_call` | this list's rules |
| Leadership's "Today's work" line, and every other "calls today" count | `home_counts.calls_today` | the older to-do rule (`private.lead_state`) over every lead in scope |
| Leads page filter "Calls to make today" | `list_leads` with `{todo: "today"}` (`todo_reason`) | the older to-do rule |

The older rule has no cap, no callback date the lead asked for, no discount ask, no CRM Lost or
Archived exclusion, no tick, and counts leads quiet for any number of days, so its figure is
usually higher. `home_counts` is unchanged: its `calls_today` is a plain count, so the app may
label it differently (for example "Calls due (Leads filter)") or link it to the Leads filter
without any change here; a link from the call list's tile should go to the list, not to that
filter.

### Who is on the list, and in what order

Today is the IST day. On an advisor's list: the leads in the caller's scope that the advisor owns,
with status bucket `dcd`, `fu` or `int`, not enrolled, CRM stage not `lost`, `archived` or
`enrolled`, not `later` with a re-contact date after today; not connected today
(`last_connected_at`, IST day) and not ticked "Called" today by the advisor. The first rule that
fits gives the group and the reason:

| # | group | reason codes | rule | order inside the group |
|---|---|---|---|---|
| 1 | `promise` | `promise_mine_overdue`, `promise_mine_today`, `promise_theirs_due` | the open, unmarked promise due first (its date, else 2 working days after it was made) is due today or earlier | oldest due first; the advisor's own before the lead's on the same day |
| 2 | `callback` | `callback_asked`, `followup_date`, `recontact_date` | the callback date the lead asked for on the latest analysed call is today or in the last 7 days; or the CRM follow-up date, or a `later` lead's re-contact date, is today or in the last 14 days; each only while no call has connected on or after that date (the earliest date that still counts is the reason) | earliest date first |
| 3 | `signal` | `ready_to_enrol`, `discount_asked` | CRM stage `rte`; or a discount asked for on the latest analysed call, in the last 7 days | most recent call first |
| 4 | `new` | `new_lead` | never dialled (`n_attempts` 0) | newest entry date first, none last |
| 5 | `cold` | `cold` | last connected call 3 to 14 days ago, stage not `later` | `int`, then `fu`, then `dcd`; fewest days first |

A CRM date older than 14 days, or one a connected call has answered, no longer counts; the lead
falls through to the later rules (for example going cold) or leaves the list. Inside every group
a lead dialled today without connecting goes to the bottom (its `facts.tried_at` is set); remaining
ties break on the lead id. Anything else is not on the list (for example a lead quiet for more
than 14 days, or dialled and never reached). The callback date and the discount ask come from
`private.lead_signal`, which a trigger fills from each call analysis (only the newest analysed
call of a lead counts; cards before prompt v6 give none; a call whose start time is corrected
later is re-keyed only when it is analysed again).

Facts per reason (a key with no value is left out): promise `{what (cut at a word to 120
characters), due, made_by, days (days overdue, 0 today)}`; callback, follow-up and re-contact
`{on}`; `discount_asked` `{on}` (the call's day); `ready_to_enrol` `{}`; `new_lead` `{on}` (the
entry date); `cold` `{days}` (since the last connected call); any row dialled today also
`tried_at`.

### `call_list(p_pa bigint default null, p_all boolean default false)`

One advisor's list as the caller sees it. `p_pa` null is the caller's own (a manager's own leads;
leadership without leads gets an empty list). An advisor may pass only their own id; a manager
someone who owns a lead in their scope (the same people the filter options and the home
breakdown list for them, in either team mode); leadership and admin any person. Anything else
`not_found`. `p_all` returns up to 200 rows from rank 1 instead of the first 12.

`{today, cap (12), total (every lead on the list), shown (rows sent), called_today (the advisor's
leads in scope that connected today or that the advisor ticked today), next_refresh_at (the next
time of the worker's recorded facts schedule, `sync_state` facts / schedule, after now: today or
else tomorrow's first, a full timestamp; null without one), rows: [{rank, lead_id, group, reason,
facts, persona_code, persona_suggested, status_bucket, last_connected_at, owner_person_id}]}`.

A manager or leadership opening an advisor's list sees that advisor's ticks (read only: only the
owner can tick).

### `call_list_team(p_pod text default null)`

One row per advisor in scope: the owners of the leads in the caller's scope (an advisor: only
themselves). A manager's rows count each advisor's list exactly as `call_list(p_pa)` returns it to
them. Leadership and admin must name a pod (`p_pod`, the leads' pod): the owners of that pod's
leads, each counted over their leads OF THAT POD only (an advisor with leads in two pods appears
in both pods' tables with each pod's share; opening their list with `call_list(p_pa)` shows all
of it). For anyone else a pod is refused. Both refusals are `invalid_argument` (detail `pod`).

`{today, pod, totals: {to_call, overdue_promises, buying_signals, connected_today, called_today},
rows: [{person_id, name, to_call, overdue_promises (rows in the promise group due before today),
buying_signals (rows in the signal group), connected_today, called_today, top: {group, reason,
facts, status_bucket} or null}]}`, rows by `to_call` descending, then name.

A PA who leads a pod gets only their own row here and their own list from `call_list`; the app
offers them nothing more.

### `lead_brief(p_lead_id text)`

The five lines of the pre-call brief for one lead in scope (`not_found` otherwise, as `open_lead`).
Under 2 KB.

`{today, lead_id, persona_code, persona_suggested, status_bucket, lead_status, analysed (any call
analysed), last_call, promise, words, expect, worked}`:

- `last_call`: `{at, duration_ms, summary, summary_at}` for the latest connected call; the
  summary is that call's line in the lead card, else its analysis summary, else the latest earlier
  call's (`summary_at` says which call); cut at a word to 140 characters. Null without a connected
  call.
- `promise`: the open, unmarked promise due first: `{made_by, what (120 characters), due,
  days_overdue (negative: not yet due), more (other open promises)}`, or null.
- `words`: up to two of the lead's own pain or motivation quotes (`source` stated), each 90
  characters or less and never cut: primary first, then the newest call.
- `expect`: `{theme, label, quote, basis}`: the last objection that met `pushback` (basis
  `pushback`) or got no answer (`no_answer`); else the lead's reason in "why not enrolled" with
  high or medium confidence (`not_enrolled`); else the theme the lead raised most
  (`most_raised`). `quote` is the lead's own words on that theme, 90 characters or less, or null.
  Null when the lead raised no objection.
- `worked`: `{theme (the expect theme), playbook, counts}`, plus `summary` only while the flag
  `brief_peer_replies` is JSON true. `playbook`: the newest active, approved playbook line for the
  lead's persona (a provisional lead's suggested persona) and that theme, 140 characters.
  `counts` `{raised, enrolled}` when there is no playbook line and no summary: of the enrolled
  leads of the same persona (at least 30), how many raised the theme (at least 10); else null.
  From other leads the brief returns nothing but these: never an id, a date, a quote or an
  advisor's turn.

**The reply summary is OFF and must stay off for now.** The flag is seeded `false`, and with it
off `worked` has no `summary` key at all. When on, `summary` is at most one advisor reply summary
from an enrolled lead like this one, chosen as the lead chat chooses its peer replies (the same
group of enrolled leads, `private.brief_group` = `private.chat_basis` and
`private.chat_peer_ids`, at least 30; a theme this lead raised and at least 10 of the group raised;
outcome `advanced`; newest first; 140 characters), and never one that contains a digit, a percent
sign, a currency sign or word, an amount word, a spelled-out number, an ordinal word, a month or
weekday name (full or short), today, tomorrow, yesterday or tonight, an `@`, or a link
(`private.brief_summary_ok`). **SQL does not find names of people or places**: the lead chat runs
every summary through the worker's masker, which the database cannot. Switch the flag on only
after summaries are vetted by that masker (a later change). Off again at once, no deploy:
`update private.app_flag set value = 'false' where name = 'brief_peer_replies';`

The group of enrolled leads is computed in one pass over the enrolled leads only, through the
partial index `lead_enrolled_idx` this migration adds.

### `call_list_mark(p_lead_id text, p_done boolean)`

Sets (`true`) or clears (`false`) the caller's "Called" tick for today (IST) on a lead the caller
OWNS; any other lead, in scope or not, is `not_found` (a tick is the owner's: one by a manager or
leadership would never be read). Refused under maintenance. A ticked lead leaves the owner's list
at once and comes back the next day if the rules still put it there. Returns `{ok, lead_id, done,
day, called_today}` (`called_today` of the caller's own list).

### For the worker

`worker.prune_call_list()` (`hub_worker` only) deletes ticks of IST days more than 7 days before
today: `{call_list_done}`. The worker's nightly prune calls it last, after the chat's steps and
whatever the chat switches say, recorded as `call_list_prune`: `ok` (with `call_list_done`, the
rows deleted), `absent` (the function is not installed) or `failed` (logged; the other prunes are
not affected).

### Deploy and rollback

Database first, then the web, then the worker; roll back the web first, then the down migration.
See `docs/runbooks/production-migration.md`, "Today's call list".
