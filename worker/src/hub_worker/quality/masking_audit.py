"""The masking audit sample (design 7.5): calls picked by a hash of the call id, masked in memory
with the production masker, written as masked text only, for a person to mark names left.

Candidates are the calls the stored read covered, of every baseline lead (not only the gate's
sample), that are loaded in `worker.call`. In hash order, their transcripts are fetched through
the `TranscriptSource`, masked, and kept when the masked text is long enough to be analysed and
the masking gate would release it; a call whose masked text still holds structured personal data
(an email, a phone number) would never be sent, so its text is not written either: it is counted.
The original text is never written.

Written to `masking/` in the run folder: calls/mNNN.txt (masked text), sheet.csv (one row per
call: reference, call and lead id, length, masking counts per tag, the file, and an empty
`names_left` column for the person: the number of names left in the call, 0 when none) and
sample.json (seed, counts). `sheets.score_masking` scores the filled sheet.
"""

from __future__ import annotations

import csv
from collections import Counter
from collections.abc import Sequence
from typing import Any

import psycopg

from hub_worker.db.connection import transaction
from hub_worker.masking import Masker
from hub_worker.quality.baseline import BaselineLead, detect_keys, fetch_window, seen_keys
from hub_worker.quality.folder import RunFolder, write_json, write_text
from hub_worker.quality.sample import ordered
from hub_worker.sources.transcripts import TranscriptKey, TranscriptSource

CHUNK = 50
_CALL_STARTS = "select call_id, lead_id, started_at from worker.call where call_id = any(%s)"


class MaskingSampleExists(RuntimeError):
    """The run folder already holds a masking sample (it may hold a person's marks)."""


def masking_sample(
    folder: RunFolder,
    conn: psycopg.Connection,
    source: TranscriptSource,
    masker: Masker,
    leads: Sequence[BaselineLead],
    *,
    calls: int,
    seed: str,
    min_chars: int,
) -> dict[str, Any]:
    sheet_path = folder.masking_dir / "sheet.csv"
    if sheet_path.exists():
        raise MaskingSampleExists("masking/sheet.csv already exists; it is never overwritten")
    lead_of = {c: b.lead_id for b in leads for c in b.loaded_calls}
    order = ordered(f"{seed}|masking", lead_of)
    counts: Counter[str] = Counter()
    tags: set[str] = set()
    rows: list[dict[str, Any]] = []
    for i in range(0, len(order), CHUNK):
        if len(rows) >= calls:
            break
        chunk = order[i : i + CHUNK]
        with transaction(conn):
            starts = {r[0]: r[2] for r in conn.execute(_CALL_STARTS, [chunk]).fetchall()}
        keys: dict[str, TranscriptKey] = {
            cid: k for cid, k in seen_keys(conn, chunk).items() if k.hubspot_id == lead_of[cid]
        }
        missing = {cid: (lead_of[cid], starts[cid]) for cid in chunk if cid not in keys and cid in starts}
        keys.update(detect_keys(source, missing))
        counts["no_transcript_key"] += sum(1 for cid in chunk if cid not in keys)
        if not keys:
            continue
        got = source.fetch_text(
            list(keys.values()), call_window_start=fetch_window(list(keys.values()), starts)
        )
        for cid in chunk:
            if len(rows) >= calls:
                break
            key = keys.get(cid)
            if key is None:
                continue
            found = got.get((cid, key.transcript_id))
            if found is not None and found.refused is not None:
                counts["captions_refused"] += 1
                continue
            if found is None or not found.text.strip():
                counts["no_text"] += 1
                continue
            masked = masker.mask(found.text).masked
            if len(masked.text.strip()) < min_chars:
                counts["under_min_chars"] += 1
                continue
            if masked.leaks:
                counts["refused_structured_data_left"] += 1
                continue
            ref = f"m{len(rows) + 1:03d}"
            write_text(folder.masking_dir / "calls" / f"{ref}.txt", masked.text)
            tags |= set(masked.counts)
            rows.append(
                {
                    "ref": ref,
                    "call_id": cid,
                    "lead_id": lead_of[cid],
                    "chars": len(masked.text),
                    "counts": dict(masked.counts),
                    "file": f"calls/{ref}.txt",
                }
            )
        got.clear()
    columns = ["ref", "call_id", "lead_id", "chars", *sorted(tags), "file", "names_left", "notes"]
    sheet_path.parent.mkdir(parents=True, exist_ok=True)
    with open(sheet_path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=columns, lineterminator="\n")
        w.writeheader()
        for r in rows:
            w.writerow(
                {
                    "ref": r["ref"],
                    "call_id": r["call_id"],
                    "lead_id": r["lead_id"],
                    "chars": r["chars"],
                    **{t: r["counts"].get(t, 0) for t in sorted(tags)},
                    "file": r["file"],
                }
            )
    summary = {
        "seed": seed,
        "wanted": calls,
        "written": len(rows),
        "candidates": len(order),
        "left_out": dict(sorted(counts.items())),
        "ner_applied": masker.ner_available,
    }
    write_json(folder.masking_dir / "sample.json", summary)
    return summary
