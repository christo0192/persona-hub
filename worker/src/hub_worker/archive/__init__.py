"""The warehouse archive of finished analysis: one append-only table of per-lead snapshots.

- `schema`: the one definition of the table (load-job schema, DDL template, field checks);
- `doc`: the canonical document text, its digest and the table row built from it;
- `config`: the archive's table names from the private sources file;
- `writer`: load jobs into the archive (no query text) and the one-off table creation;
- `reader`: the read-back queries through the read-only query runner;
- `mirror`: the nightly housekeeping step `archive_mirror`;
- `restore`: putting a returning lead's archived analysis back after a facts run, and the manual
  `--restore-lead` command.
"""
