"""Import of the earlier, owner-approved analysis (design 4.4 steps 5 and 6) and of the reference
content it rests on. Not the facts backfill (`python -m hub_worker --backfill-facts`), which loads
people, leads and calls from BigQuery; this package reads local files of an analysis that already
ran and writes its results in the shapes the live analysis job writes.

    python -m hub_worker.analysis_import reference [--dry-run] [--admin-url URL]
    python -m hub_worker.analysis_import leads [--dry-run] [--limit N] [--batch-size N]
    python -m hub_worker.analysis_import pull-leads [--dry-run]

Modules: `config` (the private configuration and expected totals), `inputs` (reading the files
through field allowlists), `privacy` (the checks every text passes), `mapping` (one lead -> rows),
`reconcile` (totals compared with the approved figures), `reference` (persona definitions and
taxonomy labels), `writer` (batched, keyed, resumable writes as the worker role, and the as-of
day's `persona_stat` with the approved figures), `pull` (the skipped leads, loaded through one
facts run).
"""
