"""Quality tooling (design 7.8): the pre-launch gate and the weekly audit after launch.

The gate measures what the production method changes against the earlier, owner-approved
analysis (the baseline in the database): `python -m hub_worker.quality` picks the sample, reads
the sampled leads call by call through the production pipeline without writing to the live
tables, compares, and writes a report and hand-check sheets into a private run folder. The
weekly audit re-reads a few analysed calls at high effort as a nightly housekeeping step and
records only codes and counts in `private.quality_audit`.

Modules:
  settings      pass marks, sheet sizes, the gate's efforts and night window, the audit's settings
  folder        the run folder under the private directory and its files
  sample        stratified, repeatable picking by a hash of the id with a seed
  baseline      reading the baseline and a lead's calls and transcript keys (read only)
  replay        a lead's stored state kept in memory between per-call reads
  shadow        one lead read call by call through `analysis.pipeline.analyse_batch`
  run           the shadow run of one arm: bounded, resumable, stops on a usage limit
  measures      the measures code can compute, on plain data
  report        the markdown and JSON report
  sheets        the hand-check sheets and their scoring
  masking_audit the masking audit sample and its scoring
  audit         the weekly audit step
"""
