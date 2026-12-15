"""`python -m hub_worker.captions`: read-only evidence before switching the caption transcripts on,
and the way back for calls a caption refusal left unread.

  --check [--days 14] [--limit 40] [--write-masked N]
      One detect over the last --days of partitions (dry run first, counted on the BigQuery day
      account's transcripts allowance), the newest --limit completed rows without a transcript id,
      one bounded text fetch through the caption reader (converted and scrubbed in memory) and the
      full masker with its gate. Prints counts only: formats, the roles outcome per code, fallbacks
      to another staff member, speakers per call, unlabelled-speech bands, converted sizes, turns,
      names scrubbed, gate passes and refusals, too short and too long. Never prints text, a label
      or an id. Works in any HUB_CAPTIONS_MODE (it reads; it records and queues nothing).
      --write-masked N writes N masked converted texts that passed the gate to the private
      directory (`gate/captions-check/masked/`, gitignored) for a person to read the masking.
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
import os
import sys
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg

from hub_worker.captions import convert as conv
from hub_worker.captions.ids import is_caption_id
from hub_worker.captions.reader import CaptionReader, DbPeople
from hub_worker.captions.settings import CaptionSettings, load_caption_settings
from hub_worker.config import ConfigError, Settings, load_settings
from hub_worker.db import connect_from, load_db_settings, transaction
from hub_worker.logs import configure_logging
from hub_worker.masking import MaskingGateError, check_sendable, load_spacy
from hub_worker.private_content import PrivateContentError
from hub_worker.sources.transcripts import TranscriptKey, fetch_window

EXIT_CONFIG = 2
EXIT_UNREACHABLE = 3
CHECK_RUN = "captions-check"
# codes a skipped caption job can carry (captions_off delays, captions_error retries: never skipped)
REQUEUE_CODES = tuple(c for c in conv.REFUSALS if c not in (conv.OFF, conv.ERROR))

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
    p.add_argument("--days", type=int, default=14, help="days of partitions the check reads (default 14)")
    p.add_argument("--limit", type=int, default=40, help="newest caption rows the check reads (default 40)")
    p.add_argument("--write-masked", type=int, default=0, metavar="N",
                   help="write N masked converted texts to the private directory")  # fmt: skip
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
    nlp_loader: Callable[[str], tuple[Any, str]] = load_spacy,
    now: datetime | None = None,
) -> int:
    """The read-only check (module text). Counts only."""
    from hub_worker.masking import MaskWords
    from hub_worker.quality.__main__ import build_masker
    from hub_worker.quality.folder import RunFolder, write_text

    if not 1 <= days <= 120 or not 1 <= limit <= 500 or not 0 <= write_masked <= 50:
        out("captions check: --days must be 1 to 120, --limit 1 to 500, --write-masked 0 to 50")
        return EXIT_CONFIG
    if hasattr(source, "captions_mode"):
        source.captions_mode = "dry_run"  # synthetic ids for this read only; nothing is recorded
    now = now or datetime.now(UTC)
    rows = source.detect(call_window_start=now - timedelta(days=days), processed_after=None)
    no_id = dict(getattr(source, "last_detect_counts", {}) or {})
    caption = [r for r in rows if is_caption_id(r.transcript_id) and r.hubspot_id and r.source_call_at]
    caption.sort(key=lambda r: (r.processing_timestamp or r.source_call_at, r.call_id), reverse=True)
    picked = caption[:limit]
    out(
        f"captions check: {days} days, mode {captions.mode}; rows without a transcript id: "
        f"{no_id.get('no_id_completed', 0)} completed, {no_id.get('no_id_other', 0)} other; "
        f"{len(caption)} usable, {len(picked)} read"
    )
    if not picked:
        return 0
    keys = [TranscriptKey(r.call_id, r.transcript_id, str(r.hubspot_id), r.source_call_at) for r in picked]
    keep = MaskWords.load(settings.private_dir).keep
    people = DbPeople(connect, lambda: keep)
    reader = CaptionReader(source, replace(captions, mode="on"), people, lambda: keep)
    start, end = fetch_window(keys)
    texts, stats = reader.fetch_text_report(keys, call_window_start=start, call_window_end=end)
    out(f"texts: {len(texts)} of {len(keys)} found")
    out(_line("formats", Counter(s.fmt for s in stats)))
    out(_line("outcomes", Counter(s.code or "converted" for s in stats)))
    out(
        f"roles: the lead's owner taken as the advisor {sum(s.owner_fallback for s in stats)}, "
        f"weak advisor match {sum(s.weak_advisor for s in stats)}, "
        f"calls with more staff {sum(1 for s in stats if s.staff)}"
    )
    out(_line("speakers per call", Counter(s.speakers for s in stats)))
    out(_line("unlabelled speech", Counter(_band(s.unlabelled_share) for s in stats)))
    sizes = [s.chars_out for s in stats if s.code is None]
    turns = [s.turns for s in stats if s.code is None]
    out(
        f"converted size (characters): p50 {_pct(sizes, 0.5):,}, p90 {_pct(sizes, 0.9):,}, "
        f"max {max(sizes, default=0):,}; turns p50 {_pct(turns, 0.5)}; "
        f"names scrubbed {sum(s.names_scrubbed for s in stats)}"
    )
    with connect() as conn:
        masker = build_masker(conn, settings, nlp_loader)
    gate: Counter[str] = Counter()
    written = 0
    folder = RunFolder(settings.private_dir, CHECK_RUN).root / "masked"
    for k in keys:
        t = texts.pop((k.call_id, k.transcript_id), None)
        if t is None or t.refused is not None:
            continue
        masked = masker.mask(t.text).masked
        del t
        if len(masked.text.strip()) < settings.min_transcript_chars:
            gate["under_min_chars"] += 1
            continue
        try:
            check_sendable(masked, settings.mask_require_ner)
        except MaskingGateError:
            gate["refused"] += 1
            continue
        gate["passed"] += 1
        if written < write_masked:
            written += 1
            write_text(folder / f"c{written:03d}.txt", masked.text)
    texts.clear()
    out(_line("masking gate", gate) + f"; too long {sum(1 for s in stats if s.code == conv.TOO_LONG)}")
    if write_masked:
        out(f"written: {written} masked texts in the private directory (gate/{CHECK_RUN}/masked)")
    return 0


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
            source=source, connect=connect, nlp_loader=nlp_loader, now=now,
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
