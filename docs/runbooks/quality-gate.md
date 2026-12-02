# The quality gate (before launch)

**Use it when:** once, before launch: the facts backfill and the import of the earlier analysis
have run against the production database, and the worker does not analyse live calls yet. It
takes several nights, because every sampled call is read by the model.

The gate answers one question: how different are the results of the production method (each
call read once, at low effort, one model) from the earlier, approved analysis (whole leads, high
effort, a second model)? It separates the two changes: reading call by call (arm B, high effort)
and the lower effort (arm A against arm B). It never writes to the database. Everything it
produces goes to a private run folder on the machine that runs it.

## Before you start

- Run it on a machine set up like the worker: the private directory (`HUB_PRIVATE_DIR`, with
  `analysis_import.json` from the import), the worker's database connection (`HUB_DATABASE_URL`,
  read only is enough), the transcript source settings (`HUB_BQ_*`), the model CLI logged in
  (`docs/runbooks/model-cli-login.md`) and the name model installed (`HUB_MASK_REQUIRE_NER=true`).
- It uses the same model subscription as production. Run it at night (it starts no new lead
  outside `HUB_GATE_WINDOW`, 22:30 to 07:30 IST by default) and keep each night's share small
  enough that the subscription is not locked by morning.
- The run folder, `<HUB_PRIVATE_DIR>/gate/<run>/`, holds lead ids and masked call text. Keep it on
  that machine. Never copy it into the repository, a chat, an issue or an email.

## Steps

1. Check the worker's settings: `cd worker; .venv\Scripts\python -m hub_worker --check`. Fix
   anything it names before going on.
2. Pick the sample (one name for the whole gate, here `gate1`; it is also the hash seed):

   ```powershell
   .venv\Scripts\python -m hub_worker.quality sample --run gate1
   ```

   It prints, per persona and group, how many leads were available and picked, and `SHORT` where a
   stratum has fewer leads than its quota; then the model runs each arm needs. A short stratum is
   reported, not filled from elsewhere: accept it, or pick again with other quotas
   (`--persona-quota`, `--arm-b-quota`, `--group-total`, `--replace`). A gold set of leads that were
   checked by hand earlier can be put first with `--gold <file of lead ids>`. Running the same
   command on the same data gives the same sample.
3. The masking audit, before anything is sent to the model:

   ```powershell
   .venv\Scripts\python -m hub_worker.quality masking-sample --run gate1
   ```

   A person opens `masking\sheet.csv` and, for each row, the file in `masking\calls\`, reads the
   masked call and writes in `names_left` how many names of people are still in it (0 when none).
   Leave a row empty if it was not read. Then run step 8's `score-sheets` and look at "Masking
   audit" in `report.md`. **If it fails, stop here**: masking must be fixed and audited again (with
   a new run name) before any call goes to the model.
4. Arm A, night after night, the same command each night:

   ```powershell
   .venv\Scripts\python -m hub_worker.quality run --run gate1 --arm A --max-calls 150
   ```

   It reads leads until the window closes, the call cap is reached, or the arm is done, and prints
   why it stopped and the tokens it used (also in `arm_A\runs.jsonl`). A lead that was finished is
   never read again, so a stopped run loses nothing. Choose `--max-calls` from what one night of
   the subscription carries; lower it if a night ends with a limit.
   - `stopped (paused)`: the model reported a usage limit, a lock or a login problem. The lead in
     hand was dropped and is read again later. No run of the arm starts before the time printed;
     for a login problem follow `model-cli-login.md`, for a lock `model-subscription-locked.md`.
   - `stopped (transcript_source_unavailable)`: BigQuery could not be reached; run again later.
   - `stopped (done)`: the arm is finished.
5. Arm B the same way (`--arm B`; high effort, so fewer calls per night), then the batch run
   (`--arm batch`; up to 3 calls of a lead per model run).
6. Write the report and the hand-check sheets:

   ```powershell
   .venv\Scripts\python -m hub_worker.quality report --run gate1
   ```

   It prints each measure with its count and result and writes `report.md`, `report.json` and the
   sheets in `sheets\`. Running it again refreshes the report and never overwrites a sheet.
7. The hand checks. In each sheet, read the `evidence` column (the masked call around the quote)
   and write `y` or `n` in the verdict columns; leave a row empty if it was not checked.
   - `promises.csv`: `is_promise`: was something really promised on the call? `due_date_right`:
     is the due date right (`n/a` when the call stated none)?
   - `promise_updates.csv`: `right_promise_and_status`: does the later call really deliver, replace
     or keep open that earlier promise, as the status says?
   - `speakers.csv`: `said_by_lead`: was the quoted line said by the lead, not the advisor?
   - `confirmed_summaries.csv`: `genuinely_confirmed`: did the lead really confirm the advisor's
     summary of their situation?
   - `stories.csv`: `no_unsupported_statement`: does the story say only what the calls (summaries
     and items given in the row) support? `what_changed_right`: is "what changed" right for the
     call named?
8. Score the sheets into the report:

   ```powershell
   .venv\Scripts\python -m hub_worker.quality score-sheets --run gate1
   ```

   A value that is not a verdict stops it with the sheet, row and column; fix it and run again.
9. Read `report.md` with the owner. Each measure has its count, its pass mark, pass or fail and
   what failing it switches off (table below). The lists of leads whose persona changed (arm A
   against the stored persona, arm B against it, A against B) are there to look at a few calls by
   hand.
10. The owner decides: whether arm A's persona agreement allows launch; if it does not, whether
    reading call by call or the low effort is the cause (arm B tells which); the persona rule
    question for leads that used to need a second reader; for every failing measure, whether to
    accept what it switches off or hold the launch; whether batching may be switched on. Write the
    decisions down where the owner keeps project decisions, not in the run folder.
11. Keep the run folder privately until the launch decision is final, then delete it.

## What a failing measure switches off

| Measure that fails | What advisors and managers see after launch |
|---|---|
| Arm A persona same as stored | Launch waits. If arm B also fails, the per-call way of reading is the cause and the owner decides the persona rules first; if arm B passes, arm A is read again at medium effort |
| Quotes verbatim after the check | Nothing new: failing quotes are never shown. Fewer quotes reach the lead page, so the reading is looked at again before launch |
| Objections found per call (recall or precision) | The objections list is never presented as complete, and the app never says "no objections raised" |
| Objection outcome label | The outcome label next to an objection is hidden |
| Promises (real promise, due date) | Promises show as "possible promise, check the call" and stay off the to-do list |
| Promise updates on later calls | A promise closes only when the advisor marks it sent, never because a later call mentioned it |
| Speaker of quoted lead lines | Quotes carry "speaker not certain" |
| Lead-confirmed summaries | The owner is not offered the option of placing a persona on a summary the lead confirmed |
| Lead story | The lead page shows the call-by-call timeline instead of the story; a separate run that writes the story from stored facts is tested before the story comes back |
| Batches of calls against single calls | Calls stay one per model run (`HUB_BATCH_MAX_CALLS=1`) |
| Masking audit | Nothing goes to the model until masking is fixed and a new audit passes |

## How to know it worked

`report.md` lists every measure with a result. Only measures whose sheet was not filled, or a
batch row when the batch run did not run, say "not measured". The database is unchanged by the
gate (it only reads), and the model's token use per night is in each arm's `runs.jsonl`.

## After launch

The weekly audit (`HUB_QUALITY_AUDIT=true` on the worker, off by default because it spends model
capacity) re-reads a few analysed calls each week at high effort and warns on `/healthz` when the
persona agreement or the objection recall drifts under its limit (`alerts.md`).
