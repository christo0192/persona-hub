"""`python -m hub_worker.captions`: read-only evidence before switching the caption transcripts on,
and the way back for calls a caption refusal left unread.

  --check [--days 60] [--limit 500] [--write-masked N] [--suggest-staff]
      Measures the caption calls the worker would really queue. One detect over the last --days of
      partitions (dry run first, counted on the BigQuery day account's transcripts allowance, the
      rows given their synthetic id and nothing recorded); one caption row per call (the greatest
      by `ids.rank`, the others counted as duplicates); then the poller's own decision, read only
      (`sync.poller.would_queue`): the rows it would queue are eligible, the others are counted by
      the decision's reason. When more are eligible than --limit, an even spread over the window
      (sorted by source call time, positions round(i * n / limit)), never the newest. The texts are
      fetched in slices of at most 7 days and 50 keys, each dry run first, every query under the
      per-query cap and inside what the day's allowance leaves above the poll reserve; when a slice
      does not fit the check stops and prints how many calls were not read and why. Each slice is
      converted through the caption reader, masked with the full masker and its gate, counted, and
      dropped before the next, so the texts of the whole window are never held at once.
      Prints counts and fixed codes only: the rows left out by reason, the sample, the bytes read,
      the outcome per code, the ROLES UNCLEAR share (advisor_not_found, advisor_ambiguous,
      advisor_weak and lead_ambiguous over every text read; also with single_speaker and
      lead_not_found added), the staff list's counts, roles, speakers, unlabelled speech, sizes,
      the masking gate, and a census of names left in the masked texts that passed the gate:
      label words (a call's own label words the scrub treats as names) and roster words (4+
      letters of staff names, aliases and the staff list, written with a capital), found by
      splitting the text into letter runs, not by the scrub's or the masker's matching. Never
      prints text, a label, a name or an id. Works in any HUB_CAPTIONS_MODE; records and queues
      nothing.
      --write-masked N writes masked texts that passed the gate to the private directory
      (`gate/captions-check/masked/`): every call with a listed stand-in first (`a-standin-*`,
      outside N, for a person to read every one before the captions are switched on), then at
      most N: texts with a census hit (`b-flagged-*`), then a spread of clean ones (`c-clean-*`).
      A hit is printed as the file and line, never the word. Not covered by the census: a name
      only spoken that is no label and no staff name (the name model and a person reading the
      written texts cover those). A check stopped by a byte limit says that its ROLES UNCLEAR
      share is of the part read only.
      --suggest-staff writes `gate/captions-check/staff-candidates.csv`: every named label not on
      the staff list that was heard in calls of 3 or more different leads and never matched those
      calls' advisor, with the number of different leads, calls, different advisors, calls with
      the advisor present, the median share of speech and whether it is on the roster. Only its
      count is printed. The owner confirms the people before any of them goes into the staff list.
      Both files are owner-readable only; nothing else keeps a label after the process ends.
  --requeue CODE [--yes]
      Caption jobs skipped with refusal CODE (for example captions_lead_ambiguous) go back to the
      queue, so a refusal is not for ever once the rules improve. Without --yes it only counts them;
      with --yes it puts back at most HUB_CAPTIONS_CATCHUP_PER_NIGHT of them, newest first, as fresh
      jobs (no attempts counted) and marks their calls analysing.

Exit codes: 0 done, 2 a setting or an argument is wrong, 3 the database or the source cannot be
reached.
"""

from __future__ import annotations

import argparse
import csv
import io
import os
import statistics
import sys
import unicodedata
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg

from hub_worker.captions import convert as conv
from hub_worker.captions import roles as roles_mod
from hub_worker.captions.ids import is_caption_id, rank
from hub_worker.captions.reader import CaptionReader, CaptionReport, DbPeople, staff_file
from hub_worker.captions.settings import CaptionSettings, load_caption_settings
from hub_worker.config import ConfigError, Settings, load_settings
from hub_worker.db import connect_from, load_db_settings, transaction
from hub_worker.logs import configure_logging
from hub_worker.masking import STOP, MaskingGateError, check_sendable, load_spacy
from hub_worker.private_content import PrivateContentError
from hub_worker.sources.bq_runner import BytesCapExceeded, TotalBytesCapExceeded
from hub_worker.sources.transcripts import TranscriptKey, TranscriptRow, fetch_window
from hub_worker.sync.poller import would_queue
from hub_worker.sync.settings import PollerSettings, load_poller_settings

EXIT_CONFIG = 2
EXIT_UNREACHABLE = 3
CHECK_RUN = "captions-check"
CANDIDATES = "staff-candidates.csv"
# codes a skipped caption job can carry (captions_off delays, captions_error retries: never skipped)
REQUEUE_CODES = tuple(c for c in conv.REFUSALS if c not in (conv.OFF, conv.ERROR))
# the share the owner's bar is about, and the two other role refusals printed beside it
UNCLEAR = (
    roles_mod.REFUSE_ADVISOR_NOT_FOUND, roles_mod.REFUSE_ADVISOR_AMBIGUOUS, roles_mod.REFUSE_ADVISOR_WEAK,
    roles_mod.REFUSE_LEAD_AMBIGUOUS,
)  # fmt: skip
NO_LEAD = (roles_mod.REFUSE_SINGLE_SPEAKER, roles_mod.REFUSE_LEAD_NOT_FOUND)
SLICE_DAYS = 7
SLICE_KEYS = 50
CANDIDATE_LEADS = 3  # different leads a label must be heard with to be suggested
STANDIN_MAX = 200  # listed stand-in calls written at most (every one, in practice)
HIT_LINES_MAX = 200  # census hit lines printed (file and line only)

Out = Callable[[str], None]
SourceFactory = Callable[[Mapping[str, str]], Any]

_REFUSED_COUNT = """
select count(*) from worker.analysis_job j
 where j.state = 'skipped' and j.last_error = %s and j.transcript_id like %s
"""

_REQUEUE = """
with picked as (
  select j.call_id, j.transcript_id from worker.analysis_job j
   where j.state = 'skipped' and j.last_error = %s and j.transcript_id like %s
   order by j.finished_at desc nulls last, j.call_id
   limit %s
   for update
)
update worker.analysis_job j
   set state = 'queued', next_attempt_at = now(), finished_at = null, attempts = 0, last_error = null,
       lease_until = null, worker_id = null, batch_id = null, retry_alone = false
  from picked p
 where j.call_id = p.call_id and j.transcript_id = p.transcript_id
returning j.call_id, j.transcript_id
"""

_CALLS_ANALYSING = """
update worker.call c
   set analysis_state = 'analysing', state_changed_at = now()
 where (c.call_id, c.transcript_id) in (select u.c, u.t from unnest(%s::text[], %s::text[]) as u (c, t))
"""


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="hub_worker.captions", description="Caption transcripts: check and requeue"
    )
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="read-only evidence (counts only)")
    mode.add_argument(
        "--requeue", metavar="CODE", default=None, help="put caption jobs refused with CODE back"
    )
    p.add_argument("--days", type=int, default=60, help="days of partitions the check reads (default 60)")
    p.add_argument("--limit", type=int, default=500,
                   help="eligible calls the check reads at most (default 500, 1 to 1000)")  # fmt: skip
    p.add_argument("--write-masked", type=int, default=0, metavar="N",
                   help="write N masked converted texts to the private directory")  # fmt: skip
    p.add_argument("--suggest-staff", action="store_true",
                   help="with --check: write staff label candidates to the private directory")  # fmt: skip
    p.add_argument("--yes", action="store_true", help="with --requeue: act (default: count only)")
    return p


def default_source(env: Mapping[str, str]) -> Any:
    """The transcript source on the day account's transcripts allowance, as the worker reads it."""
    from hub_worker.__main__ import build_day_account, build_transcript_source

    return build_transcript_source(env, build_day_account(env))


def _pct(values: Sequence[int], share: float) -> int:
    if not values:
        return 0
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(share * len(ordered)))]


def _band(share: float) -> str:
    if share <= 0:
        return "none"
    if share < 0.05:
        return "under 5%"
    if share <= conv.UNLABELLED_MAX_SHARE:
        return "5 to 20%"
    return "over 20%"


def _line(title: str, counts: Mapping[Any, int]) -> str:
    return f"{title}: " + (", ".join(f"{k} {v}" for k, v in sorted(counts.items(), key=str)) or "none")


def _ratio(part: int, whole: int) -> str:
    return f"{part:,} of {whole:,} read = {100 * part / whole:.1f}%" if whole else f"{part} of 0 read"


# ------------------------------------------------------------------ the population


def one_per_call(rows: Sequence[TranscriptRow]) -> tuple[dict[str, TranscriptRow], int]:
    """The caption row of each call that the poller would take (the greatest by `ids.rank`), and
    how many other caption rows of the same calls were dropped."""
    best: dict[str, TranscriptRow] = {}
    total = 0
    for r in rows:
        if not is_caption_id(r.transcript_id):
            continue
        total += 1
        have = best.get(r.call_id)
        if have is None or rank(r.transcript_id, r.processing_timestamp) > rank(
            have.transcript_id, have.processing_timestamp
        ):
            best[r.call_id] = r
    return best, total - len(best)


def spread(rows: Sequence[TranscriptRow], limit: int) -> list[TranscriptRow]:
    """All rows when they are no more than `limit`; else an even spread over the window: sorted by
    source call time, the rows at positions round(i * n / limit). Deterministic."""
    ordered = sorted(rows, key=lambda r: (r.source_call_at or datetime.min.replace(tzinfo=UTC), r.call_id))
    n = len(ordered)
    if n <= limit:
        return ordered
    return [ordered[round(i * n / limit)] for i in range(limit)]


def slices(keys: Sequence[TranscriptKey]) -> Iterator[list[TranscriptKey]]:
    """`keys` (sorted by source call time) in slices of at most `SLICE_KEYS` keys spanning at most
    `SLICE_DAYS` days of source call time."""
    part: list[TranscriptKey] = []
    for k in keys:
        first = part[0].source_call_at if part else None
        if part and (
            len(part) >= SLICE_KEYS
            or (first is not None and k.source_call_at is not None
                and k.source_call_at - first > timedelta(days=SLICE_DAYS))
        ):  # fmt: skip
            yield part
            part = []
        part.append(k)
    if part:
        yield part


# ------------------------------------------------------------------ the names census


_JOINERS = frozenset(("\u200c", "\u200d"))  # zero-width non-joiner and joiner, inside a word


def _in_word(c: str) -> bool:
    """A letter, a mark (a vowel sign, an accent) or a zero-width joiner: part of a word."""
    return c.isalpha() or unicodedata.category(c).startswith("M") or c in _JOINERS


def letter_runs(text: str) -> Iterator[tuple[int, str]]:
    """(line number, run) for every run of letters of `text`, with the marks and joiners inside
    a word (so a name in an Indian script stays one run), skipping placeholders such as [NAME] or
    [PA_NAME]. Character by character: shares no pattern with the scrub or the masker."""
    line = 1
    run: list[str] = []
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c == "[":
            end = text.find("]", i + 1, i + 40)
            inner = text[i + 1 : end] if end != -1 else ""
            if inner and all(ch.isupper() or ch == "_" for ch in inner):
                if run:
                    yield line, "".join(run)
                    run = []
                i = end + 1
                continue
        if _in_word(c):
            run.append(c)
        else:
            if run:
                yield line, "".join(run)
                run = []
            if c == "\n":
                line += 1
        i += 1
    if run:
        yield line, "".join(run)


def census(
    text: str, words: frozenset[str], capital: frozenset[str], roster: frozenset[str]
) -> list[tuple[int, str]]:
    """(line, kind) of every name left: a label word in any case, a capital-only label word or a
    roster word written with a capital."""
    hits: list[tuple[int, str]] = []
    for line, run in letter_runs(text):
        word = conv.census_fold(run)
        upper = not run[0].islower()  # a script without case counts as written with a capital
        if word in words or (upper and word in capital):
            hits.append((line, "label word"))
        elif upper and word in roster:
            hits.append((line, "roster word"))
    return hits


def roster_words(roster: roles_mod.Roster, keep: frozenset[str]) -> frozenset[str]:
    """Words of 4+ letters (after `census_fold`) of every roster name, PA name, alias and listed
    label (an email's local part only), split as the census splits a text and as the roster
    splits a name, without common, keep, device, room and generic words."""
    words = set(roster.name_words())
    texts = roster.name_texts()
    for label in roster.staff.label_texts():
        words.update(roles_mod.label_info(label, keep).tokens)
        texts.append(label.split("@", 1)[0] if "@" in label else label)
    words.update(run for text in texts for _, run in letter_runs(text))
    block = {conv.census_fold(w) for w in STOP | keep | roles_mod.NOT_PERSON}
    folded = (conv.census_fold(w) for w in words)
    return frozenset(w for w in folded if len(w) >= 4 and w not in block)


# ------------------------------------------------------------------ private files


def write_private(path: Path, text: str) -> None:
    """Write `text` readable by the owner only (0600, the folder 0700), replacing the file whole."""
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _cell(value: str) -> str:
    """A spreadsheet cell that is never a formula."""
    return "'" + value if value[:1] in ("=", "+", "-", "@", "\t", "\r") else value


@dataclass
class _Candidate:
    label: str
    leads: set[str] = field(default_factory=set)
    calls: int = 0
    advisors: set[int | None] = field(default_factory=set)
    with_advisor: int = 0
    shares: list[float] = field(default_factory=list)
    on_roster: bool = False
    matched_advisor: bool = False


class Candidates:
    """Named labels not on the staff list, per normalised key, over the calls read (memory only)."""

    def __init__(self) -> None:
        self._by_key: dict[tuple[str, ...], _Candidate] = {}

    def add(self, lead: str, detail: conv.CallDetail) -> None:
        present = any(s.advisor == "strong" for s in detail.speakers)
        for s in detail.speakers:
            if s.kind != "named" or s.listed:
                continue
            c = self._by_key.setdefault(s.key, _Candidate(" ".join(roles_mod.clean(s.label).split())))
            c.leads.add(lead)
            c.calls += 1
            c.advisors.add(detail.advisor)
            c.with_advisor += int(present)
            c.shares.append(s.share)
            c.on_roster |= s.on_roster
            c.matched_advisor |= s.advisor is not None

    def picked(self) -> list[_Candidate]:
        out = [c for c in self._by_key.values() if len(c.leads) >= CANDIDATE_LEADS and not c.matched_advisor]
        return sorted(out, key=lambda c: (-len(c.leads), -c.calls, c.label))

    def csv_text(self) -> str:
        buf = io.StringIO()
        w = csv.writer(buf, lineterminator="\n")
        w.writerow(["label", "different_leads", "calls", "different_advisors", "calls_with_advisor_present",
                    "median_share_of_speech", "on_roster"])  # fmt: skip
        for c in self.picked():
            w.writerow([_cell(c.label), len(c.leads), c.calls, len(c.advisors), c.with_advisor,
                        f"{statistics.median(c.shares):.3f}", "yes" if c.on_roster else "no"])  # fmt: skip
        return buf.getvalue()


# ------------------------------------------------------------------ the check


@dataclass
class _Tally:
    stats: list[conv.ConvertStats] = field(default_factory=list)
    gate: Counter[str] = field(default_factory=Counter)
    census_texts: int = 0
    label_hits: int = 0
    label_texts: int = 0
    roster_hits: int = 0
    roster_texts: int = 0
    written: int = 0
    standin: int = 0  # converted calls with a listed stand-in
    standin_written: int = 0
    flagged_written: int = 0
    clean_written: int = 0
    hit_lines: list[str] = field(default_factory=list)


def check(
    settings: Settings,
    captions: CaptionSettings,
    env: Mapping[str, str],
    out: Out,
    *,
    days: int,
    limit: int,
    write_masked: int,
    source: Any,
    connect: Callable[[], psycopg.Connection],
    suggest_staff: bool = False,
    nlp_loader: Callable[[str], tuple[Any, str]] = load_spacy,
    now: datetime | None = None,
    poller_settings: PollerSettings | None = None,
) -> int:
    """The read-only check (module text). Counts only."""
    from hub_worker.masking import MaskWords
    from hub_worker.quality.__main__ import build_masker

    if not 1 <= days <= 120 or not 1 <= limit <= 1000 or not 0 <= write_masked <= 50:
        out("captions check: --days must be 1 to 120, --limit 1 to 1000, --write-masked 0 to 50")
        return EXIT_CONFIG
    poller_settings = poller_settings or PollerSettings()
    if hasattr(source, "captions_mode"):
        source.captions_mode = "dry_run"  # synthetic ids for this read only; nothing is recorded
    runner = getattr(source, "runner", None)
    if runner is not None and hasattr(runner, "take_stats"):
        runner.keep_stats = True  # this process's own runner: count the bytes of this check
        runner.take_stats()
    now = now or datetime.now(UTC)
    rows = source.detect(call_window_start=now - timedelta(days=days), processed_after=None)
    no_id = dict(getattr(source, "last_detect_counts", {}) or {})
    best, duplicates = one_per_call(rows)
    context = [r for r in rows if not is_caption_id(r.transcript_id) and r.call_id in best]
    del rows
    with connect() as conn:
        queue = would_queue(conn, list(best.values()), now, poller_settings, context=context)
    left_out = Counter(queue.left_out)
    if duplicates:
        left_out["duplicate_caption_row"] = duplicates
    eligible = [r for r in queue.queued if r.source_call_at is not None]
    if len(eligible) < len(queue.queued):
        left_out["no_call_time"] += len(queue.queued) - len(eligible)
    minutes = poller_settings.qualify_ms / 60_000
    out(
        f"captions check: {days} days, mode {captions.mode}; rows without a transcript id: "
        f"{no_id.get('no_id_completed', 0):,} completed, {no_id.get('no_id_other', 0):,} other; "
        f"caption rows {len(best) + duplicates:,}; one per call {len(best):,}"
    )
    out(
        "  " + _line("left out", left_out)
        + f"; eligible {len(eligible):,} (not over {minutes:g} minutes {queue.short:,})"
    )  # fmt: skip
    sample = spread(eligible, limit)
    how = "all" if len(sample) == len(eligible) else "spread over the window"
    keys = [TranscriptKey(r.call_id, r.transcript_id, str(r.hubspot_id), r.source_call_at) for r in sample]
    n_eligible = len(eligible)
    del best, context, queue, eligible
    if not keys:
        out("sample: 0 eligible calls; nothing read")
        return 0

    keep = MaskWords.load(settings.private_dir).keep
    people = DbPeople(connect, lambda: keep, staff_file(settings.private_dir))
    reader = CaptionReader(source, replace(captions, mode="on"), people, lambda: keep)
    with connect() as conn:
        masker = build_masker(conn, settings, nlp_loader)
    roster = people.roster()
    staff = roster.staff
    known_words = roster_words(roster, keep)
    folder = Path(settings.private_dir) / "gate" / CHECK_RUN
    clean_at = [round(i * len(keys) / write_masked) for i in range(write_masked)] if write_masked else []
    candidates = Candidates() if suggest_staff else None
    tally = _Tally()
    found = 0
    not_read = 0
    why = ""
    position = 0
    for part in slices(keys):
        start, end = fetch_window(part)
        try:
            probe = getattr(reader, "probe_text", None)
            if probe is not None and runner is not None:
                dry = probe(part, call_window_start=start, call_window_end=end)
                if dry > runner.room(keep=reader.poll_reserve_bytes):
                    raise TotalBytesCapExceeded("no room")
            texts, reports = reader.fetch_text_checked(part, call_window_start=start, call_window_end=end)
        except BytesCapExceeded:
            not_read, why = len(keys) - position, "a slice over the per-query cap"
            break
        except TotalBytesCapExceeded:
            not_read, why = len(keys) - position, "the day's allowance above the poll reserve"
            break
        found += len(reports)
        for report in reports:
            _one(report, texts, position + part.index(report.key), masker, settings, tally, candidates,
                 known_words, folder, write_masked, clean_at)  # fmt: skip
        texts.clear()
        position += len(part)
    _report(out, tally, staff, found, len(keys), n_eligible, how, runner, not_read, why, write_masked)
    if candidates is not None:
        picked = candidates.picked()
        write_private(folder / CANDIDATES, candidates.csv_text())
        where = f"gate/{CHECK_RUN}/{CANDIDATES}"
        out(f"staff candidates: {len(picked)} written to the private directory ({where})")
    return 0


def _one(
    report: CaptionReport,
    texts: dict[tuple[str, str], Any],
    index: int,
    masker: Any,
    settings: Settings,
    tally: _Tally,
    candidates: Candidates | None,
    known_words: frozenset[str],
    folder: Path,
    write_masked: int,
    clean_at: Sequence[int],
) -> None:
    """Count one converted text, mask it, run the gate and the census, maybe write it; drop it."""
    tally.stats.append(report.stats)
    standin = report.stats.code is None and report.stats.listed_advisor
    tally.standin += int(standin)
    if candidates is not None and report.detail is not None:
        candidates.add(report.key.hubspot_id, report.detail)
    t = texts.pop((report.key.call_id, report.key.transcript_id), None)
    if t is None or t.refused is not None:
        return
    masked = masker.mask(t.text).masked
    del t
    if len(masked.text.strip()) < settings.min_transcript_chars:
        tally.gate["under_min_chars"] += 1
        return
    try:
        check_sendable(masked, settings.mask_require_ner)
    except MaskingGateError:
        tally.gate["refused"] += 1
        return
    tally.gate["passed"] += 1
    detail = report.detail
    words = detail.words if detail is not None else frozenset()
    capital = detail.capital if detail is not None else frozenset()
    hits = census(masked.text, words, capital, known_words)
    tally.census_texts += 1
    labels = sum(1 for _, kind in hits if kind == "label word")
    tally.label_hits += labels
    tally.label_texts += int(labels > 0)
    tally.roster_hits += len(hits) - labels
    tally.roster_texts += int(len(hits) > labels)
    if not write_masked:
        return
    # a call with a listed stand-in is always written (outside N), for a person to read every one
    if standin and tally.standin_written < STANDIN_MAX:
        tally.standin_written += 1
        name = f"a-standin-{tally.standin_written:03d}.txt"
    elif tally.written >= write_masked:
        return
    elif hits:
        tally.flagged_written += 1
        tally.written += 1
        name = f"b-flagged-{tally.flagged_written:03d}.txt"
    elif tally.clean_written < len(clean_at) and index >= clean_at[tally.clean_written]:
        tally.clean_written += 1
        tally.written += 1
        name = f"c-clean-{tally.clean_written:03d}.txt"
    else:
        return
    write_private(folder / "masked" / name, masked.text)
    for line, kind in hits:
        if len(tally.hit_lines) < HIT_LINES_MAX:
            tally.hit_lines.append(f"  {name} line {line} ({kind})")


def _report(
    out: Out,
    tally: _Tally,
    staff: roles_mod.StaffList,
    found: int,
    keys: int,
    eligible: int,
    how: str,
    runner: Any,
    not_read: int,
    why: str,
    write_masked: int,
) -> None:
    stats = tally.stats
    used = queries = 0
    if runner is not None and hasattr(runner, "take_stats"):
        ran = [s for s in runner.take_stats() if s.ran]
        used = sum(max(s.bytes_processed, s.bytes_billed) for s in ran)
        queries = len(ran)
    out(
        f"sample: {keys:,} of {eligible:,} eligible ({how}); texts {found:,} found; "
        f"bytes read {used / 1e6:,.1f} MB in {queries} queries; not read for byte limits: {not_read:,}"
        + (f" ({why})" if why else "")
    )
    codes = Counter(s.code or "converted" for s in stats)
    out(_line("outcomes", codes))
    unclear = sum(codes[c] for c in UNCLEAR)
    no_lead = sum(codes[c] for c in NO_LEAD)
    # stopped on a byte limit: the share is of the part read only (the oldest part of the window)
    part = f" (only the part read: {found:,} of {keys:,} calls)" if not_read else ""
    out(f"ROLES UNCLEAR (advisor_not_found + advisor_ambiguous + advisor_weak + lead_ambiguous): "
        f"{_ratio(unclear, len(stats))}{part}")  # fmt: skip
    out(f"  with single_speaker and lead_not_found added: {_ratio(unclear + no_lead, len(stats))}{part}")
    if staff.state == "read":
        out(f"staff list: {staff.people} people, {staff.labels} labels in use, {staff.ignored} ignored")
    elif staff.state == "unusable":
        out(f"staff list: not usable ({staff.error}); decided without it")
    else:
        out("staff list: none")
    out(
        f"roles: the lead's owner taken as the advisor {sum(s.owner_fallback for s in stats)}, "
        f"weak advisor match {sum(s.weak_advisor for s in stats)}, "
        f"calls with more staff {sum(1 for s in stats if s.staff)}, "
        f"calls with listed staff {sum(1 for s in stats if s.listed_staff)}, "
        f"listed stand-in {sum(s.listed_advisor for s in stats)}"
    )
    out(_line("formats", Counter(s.fmt for s in stats)))
    out(_line("speakers per call", Counter(s.speakers for s in stats)))
    out(_line("unlabelled speech", Counter(_band(s.unlabelled_share) for s in stats)))
    sizes = [s.chars_out for s in stats if s.code is None]
    turns = [s.turns for s in stats if s.code is None]
    out(
        f"converted size (characters): p50 {_pct(sizes, 0.5):,}, p90 {_pct(sizes, 0.9):,}, "
        f"max {max(sizes, default=0):,}; turns p50 {_pct(turns, 0.5)}; "
        f"names scrubbed {sum(s.names_scrubbed for s in stats)}"
    )
    out(_line("masking gate", tally.gate) + f"; too long {sum(1 for s in stats if s.code == conv.TOO_LONG)}")
    out(
        f"names census on {tally.census_texts:,} masked texts: label words left {tally.label_hits} "
        f"(in {tally.label_texts} texts); roster words left {tally.roster_hits} "
        f"(in {tally.roster_texts} texts)"
    )
    for line in tally.hit_lines:
        out(line)
    out(f"listed stand-in calls: {tally.standin} converted, {tally.standin_written} written to be read")
    if write_masked:
        out(f"written: {tally.written + tally.standin_written} masked texts in the private directory "
            f"(gate/{CHECK_RUN}/masked): {tally.standin_written} with a listed stand-in, "
            f"{tally.flagged_written} with a census hit, {tally.clean_written} clean")  # fmt: skip


def requeue(
    code: str, captions: CaptionSettings, out: Out, *, yes: bool, connect: Callable[[], psycopg.Connection]
) -> int:
    """`--requeue CODE` (module text). Counts and codes only."""
    if code not in REQUEUE_CODES:
        out(f"captions requeue: CODE must be one of {', '.join(REQUEUE_CODES)}")
        return EXIT_CONFIG
    with connect() as conn, transaction(conn):
        n = int(conn.execute(_REFUSED_COUNT, [code, "vtt-%"]).fetchone()[0])  # type: ignore[index]
    if not yes:
        out(f"captions requeue: {n} caption jobs skipped as {code}; nothing changed (add --yes to put "
            f"back at most {captions.catchup_per_night})")  # fmt: skip
        return 0
    with connect() as conn, transaction(conn):
        back = conn.execute(_REQUEUE, [code, "vtt-%", captions.catchup_per_night]).fetchall()
        if back:
            conn.execute(_CALLS_ANALYSING, [[r[0] for r in back], [r[1] for r in back]])
    out(f"captions requeue: {len(back)} of {n} caption jobs skipped as {code} put back in the queue")
    return 0


def main(
    argv: Sequence[str] | None = None,
    env: Mapping[str, str] | None = None,
    out: Out = print,
    *,
    source_factory: SourceFactory = default_source,
    nlp_loader: Callable[[str], tuple[Any, str]] = load_spacy,
    now: datetime | None = None,
) -> int:
    args = _parser().parse_args(argv)
    env = os.environ if env is None else env
    try:
        settings = load_settings(env)
        configure_logging(settings.log_level, settings.log_salt)
        captions = load_caption_settings(env)
        db = load_db_settings(env)

        def connect() -> psycopg.Connection:
            return connect_from(db)

        if args.requeue is not None:
            return requeue(args.requeue, captions, out, yes=args.yes, connect=connect)
        poller_settings = load_poller_settings(env)
        source = source_factory(env)
    except (ConfigError, PrivateContentError) as e:
        out(f"captions: {e}")
        return EXIT_CONFIG
    except psycopg.OperationalError as e:
        out(f"captions: the database cannot be reached ({type(e).__name__})")
        return EXIT_UNREACHABLE
    try:
        return check(
            settings, captions, env, out, days=args.days, limit=args.limit, write_masked=args.write_masked,
            suggest_staff=args.suggest_staff, source=source, connect=connect, nlp_loader=nlp_loader, now=now,
            poller_settings=poller_settings,
        )  # fmt: skip
    except (ConfigError, PrivateContentError) as e:
        out(f"captions: {e}")
        return EXIT_CONFIG
    except psycopg.OperationalError as e:
        out(f"captions: the database cannot be reached ({type(e).__name__})")
        return EXIT_UNREACHABLE
    except Exception as e:  # the source's message may name the table: the type only
        out(f"captions check FAILED ({type(e).__name__}); nothing was recorded or queued")
        return EXIT_UNREACHABLE


if __name__ == "__main__":
    sys.exit(main())
