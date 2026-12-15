# The analysis archive: schema v1

The worker mirrors every finished lead analysis into one append-only warehouse table each night
(housekeeping step `archive_mirror`, `HUB_ARCHIVE_MODE`). This page is the interface for anyone
who queries it. The real project, dataset and table names live only in the private
`sources.json`; below they are placeholders:

| Placeholder | What |
|---|---|
| `{archive_table}` | the snapshot table, one row per lead and change |
| `{erased_table}` | the ids of leads erased from the archive |
| `{latest_view}` | the latest snapshot of every lead that is not erased |

The statements that create them are in [archive/lead_analysis_v1.sql.template](archive/lead_analysis_v1.sql.template),
rendered from the worker's one definition (`hub_worker/archive/schema.py`); a test keeps the two
equal.

The worker itself reads the table back in two places only, and only `lead_id`, `content_digest`,
`archived_at`, `snapshot_id`, `schema_version` and `doc_json`: the proof that a quiet analysed lead's
current document is held (its `doc_json` hashes to its digest) before the lead is removed from the
database, and the restore of such a lead's analysis from `doc_json` when it comes back. A row a
removed lead's restore needs must therefore never be changed or deleted by hand; the monthly purge
(see the runbook) only removes erased leads' rows. Both reads read one day partition at a time
(`archived_at` in one UTC day), and the restore fetches exactly the row a removal record points to
(its lead id and `content_digest`). The table must have no table or partition expiration.

## What a row is

A **snapshot** of one lead's analysis as the database held it when the night's load job was
built. A lead gets a new row only when its analysis changed; an unchanged lead is never sent
again. The first row of each lead is marked `backfill`; a change found through the leads' change
times (a new call read, a persona change, a promise mark) is `mirror`; a change found by the
nightly full check, which compares a slice of every analysed lead with what the archive holds so
that each lead is checked at least once every `HUB_ARCHIVE_SWEEP_DAYS` nights, is `sweep`.

The archive holds nothing the database does not: no lead names, phones or emails, no user ids, no
transcripts and no lead facts (owner, status, course, city) beyond the lead id the database keys
on. Of a call it holds two facts: its start time and its transcript id (with the call's id). The
text fields are the already-masked analysis text. Category, persona and approach columns carry
the **codes** as stored; their meanings are not part of this interface.

## What the archive does not hold

A restore from the archive cannot rebuild these, because they are not in it:

- older versions of a call's analysis (only the latest version of each call is kept);
- the history of the lead card (earlier cards the database keeps for a while after a re-read);
- CRM activity (tasks, emails, status and owner changes, dial counts) and the lead's facts; only
  the persona changes the analysis itself wrote are kept (`persona_events`);
- who marked a promise (the mark's value and time are kept);
- transcripts.

## Columns

Times are UTC. `*_json` columns hold a JSON value as canonical text (sorted keys, compact);
query them with `JSON_VALUE` / `JSON_QUERY`.

| Column | Type | What |
|---|---|---|
| `snapshot_id` | STRING, required | SHA-256 of `lead_id:content_digest`: the same lead and content always get the same id, so a resent row is a duplicate of the same id |
| `lead_id` | STRING, required | the CRM lead id |
| `archived_at` | TIMESTAMP, required | when the load job was built; the table is partitioned by `DATE(archived_at)` |
| `reason` | STRING, required | `backfill` (the lead's first snapshot), `mirror` (its analysis changed, found by its change times), `sweep` (changed, found by the nightly full check); `retire` is reserved |
| `schema_version` | INT64, required | the row layout, 1 |
| `content_digest` | STRING, required | SHA-256 (hex) of `doc_json`'s bytes |
| `doc_json` | STRING, required | the whole document as canonical JSON text: the exact source of every typed column below |
| `analysed_at`, `analysed_through` | TIMESTAMP | the lead card's analysis time and the latest call it covers (null: no card) |
| `model`, `prompt_version`, `taxonomy_version`, `rules_version` | STRING | the versions the card was built with |
| `source_calls` | ARRAY<STRING> | the calls the card was built from, as stored |
| `card_json`, `placement_json`, `not_enrolled_json` | STRING | the lead card, its placement, the "why not enrolled" note |
| `persona` | STRUCT | `code`, `suggested`, `placement_json`, `qualified_at`, `method`, `rules_version`, `changed_at` (null: no persona row) |
| `calls` | ARRAY<STRUCT> | the latest analysis of each call, by `call_id`: `transcript_id`, `started_at` (null when the call row is not stored), `version`, `card_json`, `persona_before`, `persona_after`, `model`, `prompt_version`, `rules_version`, `transcript_source`, `timings_json`, `checks_json`, `created_at` |
| `items` | ARRAY<STRUCT> | by `item_id`: `call_id`, `call_started_at`, `kind`, `category`, `quote`, `minute` (NUMERIC), `is_primary`, `method`, `provisional`, `what`, `source`, `detail_json` |
| `exchanges` | ARRAY<STRUCT> | objection exchanges, by `exchange_id`: `call_id`, `persona_code`, `objection_theme`, `lead_quote`, `advisor_reply_summary`, `advisor_turn`, `outcome`, `approach_code`, `before_sale`, `lead_enrolled` |
| `factors` | ARRAY<STRUCT> | advisor factors, by `factor_id`: `call_id`, `call_started_at`, `category`, `what`, `quote`, `quote_speaker`, `minute`, `is_primary` |
| `promises` | ARRAY<STRUCT> | by `promise_key`: `made_by`, `what`, `quote`, `call_id`, `call_no`, `minute`, `made_on`, `due_on` (DATE), `due_source`, `resolved_by_call_id`, `state`, and `mark` (`mark`, `marked_at`; null when unmarked; never who marked it) |
| `persona_events` | ARRAY<STRUCT> | the persona changes the analysis wrote to the lead's timeline, by `occurred_at` then `source_id`: `source_id`, `occurred_at`, `title`, `detail_json` |

The erased-ids table has `lead_id` (STRING, required) and `erased_at` (TIMESTAMP, required). An id
may appear more than once.

## Versions

- `schema_version` is the row layout. Changes are additive only: a new nullable column, and the
  version goes up. Old rows keep their version.
- A change that is not additive makes a new table (`..._v2`); the old one stays, read-only.
- When the table gains a column, the worker version that writes it is deployed first and the
  table is altered after: a load job may leave out a nullable column the table has, but may not
  carry one the table lacks (the worker then stops the night with "lacks ... columns" and sends
  nothing).
- The model, prompt, taxonomy and rules versions are copied from the database rows as they were;
  leads not re-read since a prompt or taxonomy change carry the older versions.

## Duplicates and the latest view

A load job that the warehouse accepted but whose marks the database never wrote (a crash in
between, or a job that finished after the worker stopped waiting) is sent again the next night:
the table then holds two identical rows with the same `snapshot_id`. The view picks exactly one
row per lead, so reusers should query the view:

```sql
CREATE VIEW `{latest_view}` AS
SELECT s.* FROM `{archive_table}` s
WHERE s.lead_id NOT IN (SELECT e.lead_id FROM `{erased_table}` e)
QUALIFY ROW_NUMBER() OVER (PARTITION BY s.lead_id ORDER BY s.archived_at DESC, s.snapshot_id) = 1
```

When reading the table itself, de-duplicate the same way, by `ROW_NUMBER() OVER (PARTITION BY
snapshot_id ...) = 1` or `QUALIFY` as in the view; selecting distinct ids alone does not remove the
duplicate rows.

## Erasure

When a lead is erased in the app, the database deletes its rows at once and the next nightly
mirror appends its id to `{erased_table}`; the view hides it from then on. The rows themselves are
removed from the table by the owner's periodic purge (see [runbooks/archive.md](runbooks/archive.md)).

## Example queries

Persona mix of the latest snapshots:

```sql
SELECT persona.code, COUNT(*) AS leads
FROM `{latest_view}`
GROUP BY 1 ORDER BY 2 DESC
```

Pain categories across leads (one row per item):

```sql
SELECT i.category, COUNT(DISTINCT v.lead_id) AS leads
FROM `{latest_view}` v, UNNEST(v.items) i
WHERE i.kind = 'pain'
GROUP BY 1 ORDER BY 2 DESC
```

Objection themes and outcomes:

```sql
SELECT e.objection_theme, e.outcome, COUNT(*) AS exchanges
FROM `{latest_view}` v, UNNEST(v.exchanges) e
GROUP BY 1, 2
```

A field of the lead card:

```sql
SELECT lead_id, JSON_VALUE(card_json, '$.summary') AS summary
FROM `{latest_view}`
WHERE analysed_at >= TIMESTAMP '2026-01-01'
```

How one lead's analysis changed over time (all its snapshots):

```sql
SELECT archived_at, reason, persona.code, ARRAY_LENGTH(items) AS items
FROM `{archive_table}`
WHERE lead_id = @lead_id
ORDER BY archived_at
```

Filter on `DATE(archived_at)` when reading the table rather than the view: it is partitioned by
that day, and each query bills only the partitions it reads.
