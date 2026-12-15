# Runbook: the analysis archive

The nightly housekeeping step `archive_mirror` appends every changed lead analysis to a warehouse
table with load jobs (no query text). It is off until `HUB_ARCHIVE_MODE` is set, and with `on` it
does nothing ("not configured") until it has a key and the `archive` object of the private
`sources.json`. The table's columns are documented in [../archive-schema.md](../archive-schema.md).
Names below are placeholders: `{project}` (the job project, `HUB_BQ_PROJECT`), `{archive_dataset}`,
`{archive_table}`, `{erased_table}`, `{latest_view}`, `{read_sa}` and `{writer_sa}` (service
account emails). Real names go only into the private files and secrets.

## 1. What the owner provides, in order

1. **A dataset of its own** for the archive, in the same location as the sources (US): not the
   results dataset, so it can be shared read-only with analysts without the app export's emails
   and access log.
2. **Write access for one key**, either of:
   - *Recommended (two keys):* a writer service account `{writer_sa}` with a custom role holding
     `bigquery.tables.get` and `bigquery.tables.updateData` on `{archive_dataset}` only, and
     BigQuery Job User (`bigquery.jobs.create`) on `{project}`. It can append to the archive and
     run jobs, nothing else: it cannot create, delete or overwrite tables, so the owner creates
     them from the template (step 6), and the read key stays read-only.
   - *Simpler (one key):* BigQuery Data Editor on `{archive_dataset}` only, for the existing read
     service account `{read_sa}`. Be plain about what that means: the read key could then also
     delete or overwrite the archive's tables, not only append to them (the worker's code never
     does, but the key would allow it if it leaked). That key can create the tables itself
     (step 6); afterwards the grant can be narrowed again to the two append permissions above,
     because the nightly step needs no creation rights.
3. **Read access for the read key**, only if its data access is granted per dataset: BigQuery
   Data Viewer on `{archive_dataset}` for `{read_sa}` (the read-back queries run as it: the proof
   before an analysed lead is removed and the restore's fetch, section 6).
4. **The key setting**, one of:
   - the read key: `HUB_BQ_ARCHIVE_CREDENTIALS=/run/hub/bq-key.json` (a plain setting, the file is
     already written by the entrypoint);
   - a separate writer key: the Fly secret `HUB_BQ_ARCHIVE_KEY_JSON_B64` (the key file, base64);
     the entrypoint writes it to `/run/hub/bq-archive-key.json`, readable by the worker only, and
     points `HUB_BQ_ARCHIVE_CREDENTIALS` at it.
5. **The `archive` object** in the private `sources.json` on the volume:

   ```json
   "archive": {
     "table": "{project}.{archive_dataset}.{archive_table}",
     "erased": "{project}.{archive_dataset}.{erased_table}",
     "latest": "{project}.{archive_dataset}.{latest_view}"
   }
   ```

   All three in one dataset, all different; `latest` may be left out (it then defaults to the
   table's name followed by `_latest`). `worker/private.example/sources.json` shows the shape with
   invented names.
6. **The tables and the view**, either:
   - `hub-run python -m hub_worker --archive-init` (from `fly ssh console`): creates whatever is
     missing from the worker's schema, does nothing when all exist, and when the key may not
     create tables says so (exit 1) without changing anything (creation rights given only for this
     can be taken away again afterwards); or
   - the owner runs [../archive/lead_analysis_v1.sql.template](../archive/lead_analysis_v1.sql.template)
     once, with the three placeholders replaced by the names of step 5.
7. **The database migration** `20261223003000_analysis_archive` (the marks table and four worker
   functions), applied before the worker version that has this step.

## 2. Switching it on

1. `hub-run python -m hub_worker --check` prints `archive: configured (mode ...)` or
   `archive: not configured (...)` with what is missing; never a table name.
2. Set `HUB_ARCHIVE_MODE=dry_run` for one night. The night's run row (`sync_run`, lane
   `housekeeping`, step `archive_mirror`) shows `would_send`, `backfill`, `unchanged`, `bytes` and
   `erased_pending`; nothing is sent or written to the database.
3. Set `HUB_ARCHIVE_MODE=on`. The first nights send every analysed lead as `backfill`, at most
   `HUB_ARCHIVE_NIGHT_MAX` (5000) a night in load jobs of `HUB_ARCHIVE_BATCH` (200), within
   `HUB_ARCHIVE_MINUTES` (20); then only changed leads, normally a few hundred a night. Every night
   the full check also compares one slice of all analysed leads with the archive (each lead once
   every `HUB_ARCHIVE_SWEEP_DAYS`, 7, nights) and sends what differs as `sweep`. The database does
   the comparing itself, so only leads that differ are downloaded (`docs_read`); the check runs
   first, with at most half the time budget, and a slice cut short resumes where it stopped. The
   step's counts are in the night's run row (`sent`, `backfill`, `mirror`, `sweep`, `unchanged`,
   `docs_read`, `invalid`, `invalid_codes`, `sweep_checked`, `sweep_stale`, `sweep_finished`,
   `sweep_overdue`, `out_of_time`, `load_jobs`, `erased_sent`, `finished`) and in `sync_state` `housekeeping` / `archive_mirror` (`night`, with the kept
   position).
4. Keep one night's partition below the read side's per-query cap
   (`HUB_BQ_ARCHIVE_QUERY_MAX_BYTES`, 2 GB): a read-back query reads whole day partitions, so the
   night's load (`bytes` in the run row) times the nights a query spans must stay under it. Lower
   `HUB_ARCHIVE_NIGHT_MAX` during the backfill if a night comes near it.

To stop it, set `HUB_ARCHIVE_MODE=off`: nothing is read or sent from the next night. Switch
`HUB_RETENTION_ANALYSED_MODE` to `off` first (the worker refuses to start with it `on` and the mirror
off). Leads already removed with their analysis are still restored when they come back: the restore
reads the archive whenever `sources.json` names it, whatever `HUB_ARCHIVE_MODE` says.

## 3. When the step fails

| What the run row or log says | Cause and fix |
|---|---|
| `skipped: not configured` | `on` without `HUB_BQ_ARCHIVE_CREDENTIALS` or without the `archive` object; see section 1 |
| `failed: ArchiveNotReady` | a table is missing or lacks a column this code writes; run `--archive-init`, or compare the table with the template. Nothing was sent |
| `failed: ArchiveLoadFailed` (with `failed_job` and `failed_reasons`) | a load job failed, timed out or reported row errors (permissions, a changed table); look the job up by its id in the warehouse's job history. Nothing of that page was marked; the next night sends it again (a job that finished after the worker stopped waiting leaves duplicate rows, which the view hides). Pages sent before it stay sent and marked |
| `failed: ArchiveForbidden` / `ArchiveMissing` / `ArchiveCallFailed` | the key lost its grant, the dataset or table is gone, or a call failed or timed out (only the error's class name is logged) |
| `failed: MirrorFailed`, `invalid` above 0 | a lead's document could not be built or turned into a row (bad data, or a code and schema mismatch); the rest of its page was sent and the position moved on. The full check tries the lead again within `HUB_ARCHIVE_SWEEP_DAYS` nights, so once the data or the code is fixed it goes without anyone naming it |
| `sweep_overdue` above 0 (a warning line) | some slices of the full check were not completed within twice `HUB_ARCHIVE_SWEEP_DAYS` days: the budget or the night's limit is too tight for the backlog; raise `HUB_ARCHIVE_MINUTES` or `HUB_ARCHIVE_NIGHT_MAX` for a while. The step does not fail for it |
| `out_of_time: true` | the time budget ran out; the step stopped after the page it was on, and the next night carries on |
| a database error | the migration is missing, or the database was busy; the next night retries from the kept position |

Duplicates from a crash between a load and its marks are expected and harmless: they carry the
same `snapshot_id`, and the latest view picks one.

## 4. Rotating the writer key

1. Create a new key for the service account that writes (the read SA or `{writer_sa}`).
2. Put it in place: for the read key, the usual read-key rotation
   ([rotate-secrets.md](rotate-secrets.md)); for a separate key, `fly secrets set
   HUB_BQ_ARCHIVE_KEY_JSON_B64=...` (from a local file, never pasted into a shell history).
3. Run `--check`, then let one night run (or `hub-run python -m hub_worker --housekeeping` at
   night) and confirm `archive_mirror` sent or skipped without `failed`.
4. Delete the old key in the cloud console.

## 5. Purging erased leads (owner, later)

The worker never deletes from the archive (with the recommended writer key it cannot; with the
single-key option it could but never does). Erased leads are hidden by the view at once; their rows
are removed by an owner-owned scheduled query, monthly, in the archive's location:

```sql
DELETE FROM `{project}.{archive_dataset}.{archive_table}` s
WHERE s.lead_id IN (SELECT lead_id FROM `{project}.{archive_dataset}.{erased_table}`)
```

Only erased leads' rows, for now: older snapshots are kept, because a removal record may point at a
row that is not a lead's newest (a later load that landed after its job was reported failed), and
the restore fetches exactly that row. It is not needed to start. The erased-ids table itself is
kept: it is what keeps an id hidden.

The snapshot table must have **no table expiration and no partition expiration** (create it with
`partition_expiration_days` and `expiration_timestamp` left unset, and check the dataset's
defaults): an expiring partition would take rows a restore needs. The mirror and the removal of
analysed leads refuse to run while the table reports either (`failed: ArchiveExpiring` in the run
row, one error line; `--archive-init` and `--check` say it too).

## 6. Removing analysed leads, and their restore

Needs the migration `20261224003100_retire_analysed`, the mirror `on` and having mirrored cleanly
for a while (every analysed lead marked).

**Removal** (the last part of the nightly `retire_leads`, `HUB_RETENTION_ANALYSED_MODE`):
1. `dry_run` for one night. The run row's `retire_leads.analysed` shows `candidates`, `checked`,
   `proven`, `changed` (the document changed since its mark: the next mirror sends it), `unmarked`,
   `unproven` (with `too_large` and `proof_errors` by error class) and `stopped`; `proof: not
   configured` when `sources.json` has no `archive` object. Nothing is deleted. The proof query reads
   two narrow columns and the document of ONE day partition (a scalar time range on the partition
   column), one query per mark day and at most 1000 leads, the night's time budget checked between
   queries, on the day account's `archive` allowance. A query refused for size is not split (its
   estimate covers the whole day partition): that day's leads stay unproven (`too_large`) and
   `/healthz` warns `archive_query_cap_low`. The mirror keeps each UTC day's documents under a
   quarter of `HUB_BQ_ARCHIVE_QUERY_MAX_BYTES` (it sends the leads of a page that still fit, in
   order, and stops for the night just behind the last one sent: `stopped: day_bytes`, the rest goes
   the next night; the first document of a UTC day always goes, even one above the limit, counted
   `oversize`), so this should not happen. **The night's proofs
   use at most half of that allowance** (`HUB_BQ_DAY_ARCHIVE_MAX_BYTES`): the other half is kept
   for the day's restores (`stopped: restore_reserve` when the proofs reach it). A proof read that
   fails is counted and the night goes on; the India-id prune runs whatever the analysed part did.
2. `on` with `HUB_RETENTION_NIGHT_MAX_ANALYSED=200` for the first night. Take a screenshot of one
   such lead's page first; the next day pull it back (`analysis_import pull-leads`), let the facts
   run restore it and compare the page.
3. Then the default 1500 a night.

A lead is removed only when, in the same database call, a warehouse row written with its mark's
digest hashes to that digest AND the mark's database digest is the digest of its document now
(`worker.retire_analysed`). That call first locks the lead and every row its document is built
from, so no write (a promise mark, a new card, a call's transcript) can commit between the check and
the delete: such a write waits and then finds the lead gone, and a lead with a row another write
holds is left (`locked_elsewhere`). Then the rule and every keep reason are checked again, and the
delete itself asserts the digest once more. Anything else is counted and left. `retention_hold` stops
these deletes like the others. Each removed lead keeps a removal record (the mark, the persona and
enrolment for the nightly figures, text-free exchanges for the approach figures) until it is
restored or erased; the nightly figures count a record only while its lead is not stored. A lead
whose record is pending or failed is never removed again (keep reason `restore`), so such a record
is never overwritten.

**Restore** (after every facts run, `HUB_RESTORE_MODE`): a removed lead the facts sync stores again
is marked pending; its transcripts wait (`pending_lead`, `restore_pending`). Up to
`HUB_RESTORE_BATCH` records a pass, fewest tries first, then oldest asked, for at most 3 minutes (the
pass holds the facts lock); one archive read per mark day and 1000 leads fetches exactly the row
each record points to (lead and digest). A read error, or a read refused for size
(`read_too_large`), counts a try and the record STAYS pending, its transcripts held, until
`HUB_RESTORE_WAIT_HOURS` run out. So do answers an operator can repair: no row
(`archive_row_missing`: check the `archive` object and the table), a schema version this code does
not read (`schema_unknown`: a rollback), a row the database refuses (`rejected`); `/healthz` warns
`restore_pending_long` at the first of these. Only `conflict` and a stored text that does not match
its digest fail at once. When the wait runs out, one last read is made (if the allowance and the
pass's time allow) before the record is marked `wait_expired`. The expiry runs only after a good
facts run: while facts runs keep failing, held transcripts stay held. The row is checked (digest, bytes, schema
version) and `worker.restore_lead_analysis` checks the text's digest again before it puts every
analysis row back in one transaction. A call that a newer transcript or state moved on is left as
it is. A restore that is not exact (calls missing, events skipped, calls left) keeps its record as
`partial` with what was left out: it is counted on Ops, not re-tried, and replaced when the lead is
removed again with a new proof. Counts in
`sync_state` `facts` / `restore` and the facts run's log. Not restored, on purpose: older versions
of a call's analysis, the card history, CRM activity (it reloads from the source for the activity
window). The restore never runs a model and never reads a transcript.

| What you see | Cause and fix |
|---|---|
| `/healthz` `restore_pending_long` | restores pending with 2 tries or more, or for over 6 hours: `HUB_RESTORE_MODE=hold`, the archive allowance used up (`stopped: bq_day_spent`: the leads wait, no try is counted), the warehouse not answering (`restore_error: read_error`, `restore_tries` rising) or the archive not configured. It is retried after every facts run; after `HUB_RESTORE_WAIT_HOURS` it fails as `wait_expired` and the lead's new calls are analysed without it. Fix the cause before the wait runs out |
| `/healthz` `archive_query_cap_low` | a read-back query was refused for size (`restore_error: read_too_large`, or the night's `too_large`): `HUB_BQ_ARCHIVE_QUERY_MAX_BYTES` is too low for that day's partition. Raise it (and the day allowance if needed) before the wait runs out |
| `/healthz` `restore_failed` / `restore_partial` (with counts) | records a person must look at: `--restore-lead <id>` tries a failed one again while the lead has no analysis; `--restore-drop <id>` gives up a failed or partial one |
| `partial` (Ops count) | restored, but calls were missing, events skipped or calls had moved on (`restore_calls_missing`, `restore_events_skipped`); the rows that could be put back are in place. Nothing to do: `--restore-lead` does nothing for it |
| `/healthz` `restore_row_missing` | the archive no longer holds the snapshot the removal was proven against (a table recreated, rows deleted by hand). Find out why before removing more (`HUB_RETENTION_ANALYSED_MODE=dry_run`). If the row comes back, `--restore-lead` restores it |
| `failed` `digest_mismatch` / `corrupt` / `schema_unknown` | the row is not the one proven, its bytes changed, or it is of a newer schema than this code (a rollback): deploy the right code, then `--restore-lead` |
| `failed` `conflict` | the lead already had analysis (a new call was analysed after the wait ran out); nothing was written. Merging is not supported: the old analysis stays in the archive |
| `failed` `rejected` | the database refused a row of the document (a constraint changed since): fix and `--restore-lead` |

`hub-run python -m hub_worker --restore-lead <id>` restores one stored lead whose restore is pending
or failed, while it has no analysis row; for a `partial` record it does nothing (exit 0, and says
so). It counts its archive bytes per process and prints codes and counts only.

`hub-run python -m hub_worker --restore-drop <id>` gives up a failed or partial restore of a lead
that is stored: it first prints what is given up (state, reason, tries, calls missing, events
skipped, exchanges, archive day; never text or the id), then deletes the removal record and its
text-free exchanges. A `wait_expired` record of a lead that still has no analysis can still be
restored with `--restore-lead`: try that first. The
archive row stays. It refuses any other record (pending, or a lead that is not stored). Use it once
the lead's old analysis is not wanted back (for example after a `conflict`): the warning clears and
the lead may later be removed again like any other.

While a lead is back and its restore is pending or failed, the nightly persona and approach figures
count it from its removal record (until it has live rows); after `--restore-drop` it counts only
from its live rows, or not at all until it is analysed again.

The down migration of `20261224003100_retire_analysed` refuses while any analysed removal record
exists: those records are the only list of archived leads that need a restore. **Do not roll the
worker back to a version without the restore while analysed removal records exist**: it would
neither hold a returning lead's transcripts nor mark its restore, so the lead would be analysed
against an empty state and its later restore would fail as `conflict`. Switch
`HUB_RETENTION_ANALYSED_MODE` to `off` and keep this version instead.
