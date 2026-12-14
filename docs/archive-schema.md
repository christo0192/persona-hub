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

## What a row is

A **snapshot** of one lead's analysis as the database held it when the night's load job was
built. A lead gets a new row only when its analysis changed (a new call read, a persona change,
a promise mark); an unchanged lead is never sent again. The first rows of each lead are marked
`backfill`, later ones `mirror`.

The archive holds nothing the database does not: no lead names, phones or emails, no transcripts
and no lead facts (owner, status, course, city) beyond the lead id the database keys on. The text
fields are the already-masked analysis text. Category, persona and approach columns carry the
**codes** as stored; their meanings are not part of this interface.

## Columns

Times are UTC. `*_json` columns hold a JSON value as canonical text (sorted keys, compact);
query them with `JSON_VALUE` / `JSON_QUERY`.

| Column | Type | What |
|---|---|---|
| `snapshot_id` | STRING, required | SHA-256 of `lead_id:content_digest`: the same lead and content always get the same id, so a resent row is a duplicate of the same id |
| `lead_id` | STRING, required | the CRM lead id |
| `archived_at` | TIMESTAMP, required | when the load job was built; the table is partitioned by `DATE(archived_at)` |
| `reason` | STRING, required | `backfill` (the lead's first snapshot), `mirror` (its analysis changed); `retire` is reserved |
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
| `promises` | ARRAY<STRUCT> | by `promise_key`: `made_by`, `what`, `quote`, `call_id`, `call_no`, `minute`, `made_on`, `due_on` (DATE), `due_source`, `resolved_by_call_id`, `state`, and `mark` (`mark`, `marked_at`, `marked_by`, an app-user id; null when unmarked) |

The erased-ids table has `lead_id` (STRING, required) and `erased_at` (TIMESTAMP, required). An id
may appear more than once.

## Versions

- `schema_version` is the row layout. Changes are additive only: a new nullable column, and the
  version goes up. Old rows keep their version.
- A change that is not additive makes a new table (`..._v2`); the old one stays, read-only.
- The model, prompt, taxonomy and rules versions are copied from the database rows as they were;
  leads not re-read since a prompt or taxonomy change carry the older versions.

## Duplicates and the latest view

A load job that the warehouse accepted but whose marks the database never wrote (a crash in
between) is sent again the next night with the same `snapshot_id`s. The view picks one row per
lead, so reusers should query the view:

```sql
CREATE VIEW `{latest_view}` AS
SELECT s.* FROM `{archive_table}` s
WHERE s.lead_id NOT IN (SELECT e.lead_id FROM `{erased_table}` e)
QUALIFY ROW_NUMBER() OVER (PARTITION BY s.lead_id ORDER BY s.archived_at DESC, s.snapshot_id) = 1
```

On the table itself, `SELECT DISTINCT snapshot_id` removes duplicates.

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
