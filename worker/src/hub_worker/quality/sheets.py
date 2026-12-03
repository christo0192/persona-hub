"""Hand-check sheets for the measures a person must judge (design 7.8), and their scoring.

`write_sheets` writes one CSV per measure into `sheets/` of the run folder, from arm A's results:
rows picked by a hash of the row's key with the sample's seed, at most the design's number of
rows, each with the masked evidence a checker needs and empty verdict columns. A sheet that
already exists is never overwritten (it may hold a person's verdicts).

| Sheet | Rows | Verdict columns (y or n; empty = not checked yet) |
|---|---|---|
| promises.csv | promises found | is_promise; due_date_right (n/a when no date was stated) |
| promise_updates.csv | updates of earlier promises | right_promise_and_status |
| speakers.csv | quoted lines given as the lead's (stated items, AI-assessed gaps) | said_by_lead |
| confirmed_summaries.csv | lead-confirmed advisor summaries | genuinely_confirmed |
| stories.csv | stories of leads with 3+ analysed calls | no_unsupported_statement; what_changed_right |

`score_sheets` reads the filled sheets back (and the masking audit sheet, when there is one),
counts y and n per verdict column, and writes sheets/scores.json; the report then adds those
measures. A value that is not y, n, yes, no, 1, 0 or n/a stops the scoring and names the sheet,
row and column.
"""

from __future__ import annotations

import csv
import re
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from hub_worker.quality.folder import RunFolder, write_json
from hub_worker.quality.measures import rate, ready_calls
from hub_worker.quality.sample import rank
from hub_worker.quality.settings import SheetSizes

EVIDENCE_CHARS = 600  # masked text kept on each side of a quote
# item sources whose quote is given as the lead's line (speakers.csv): the lead's own words, and
# skill gaps the model assessed from one line of the lead's
SPEAKER_SOURCES = ("stated", "ai_assessed")
# stories.csv lists every item; a gap the model assessed is marked so it is not read as said
ASSESSED_MARK = " (AI assessed)"
YES = {"y", "yes", "1", "true"}
NO = {"n", "no", "0", "false"}
NOT_APPLICABLE = {"na", "n/a", "-"}

SHEETS: dict[str, tuple[str, ...]] = {
    "promises": ("is_promise", "due_date_right"),
    "promise_updates": ("right_promise_and_status",),
    "speakers": ("said_by_lead",),
    "confirmed_summaries": ("genuinely_confirmed",),
    "stories": ("no_unsupported_statement", "what_changed_right"),
}
# measure key -> (sheet, verdict column)
MEASURES = {
    "promise_precision": ("promises", "is_promise"),
    "promise_due_date": ("promises", "due_date_right"),
    "promise_updates": ("promise_updates", "right_promise_and_status"),
    "speaker": ("speakers", "said_by_lead"),
    "confirmed_summaries": ("confirmed_summaries", "genuinely_confirmed"),
    "story_supported": ("stories", "no_unsupported_statement"),
    "story_what_changed": ("stories", "what_changed_right"),
}


class SheetError(ValueError):
    """A filled sheet holds a value that is not a verdict."""


def evidence(masked_text: str | None, quote: str | None) -> str:
    """The masked text around the quote (case and spacing ignored to find it), or the start of
    the call when the quote is not found."""
    if not masked_text:
        return ""
    text = masked_text
    q = " ".join((quote or "").split()).lower()
    flat = " ".join(text.split()).lower()
    pos = flat.find(q) if q else -1
    if pos < 0 and len(q) > 40:
        pos = flat.find(q[:40])
    if pos < 0:
        return text[: 2 * EVIDENCE_CHARS]
    # map the position in the flattened text back to the original (whitespace runs are 1 char)
    flat_i = orig_i = 0
    while orig_i < len(text) and flat_i < pos:
        if text[orig_i].isspace():
            while orig_i < len(text) and text[orig_i].isspace():
                orig_i += 1
            flat_i += 1
        else:
            orig_i += 1
            flat_i += 1
    start = max(0, orig_i - EVIDENCE_CHARS)
    end = min(len(text), orig_i + len(quote or "") + EVIDENCE_CHARS)
    return ("..." if start else "") + text[start:end] + ("..." if end < len(text) else "")


def _pick(seed: str, rows: Sequence[dict[str, Any]], n: int) -> list[dict[str, Any]]:
    return sorted(rows, key=lambda r: (rank(seed, r["row_key"]), r["row_key"]))[:n]


def _calls_by_id(record: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    return {c["call_id"]: c for c in record.get("calls", [])}


def promise_rows(records: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for r in records:
        for c in ready_calls(r):
            for p in c.get("promises", []):
                out.append(
                    {
                        "row_key": f"{r['lead_id']}|{p['promise_key']}",
                        "lead_id": r["lead_id"],
                        "call_id": c["call_id"],
                        "call_no": c.get("call_no"),
                        "call_started_at": c.get("started_at"),
                        "made_by": p.get("made_by"),
                        "what": p.get("what"),
                        "quote": p.get("quote"),
                        "minute": p.get("minute"),
                        "due_on": p.get("due_on"),
                        "due_source": p.get("due_source"),
                        "evidence": evidence(c.get("masked_text"), p.get("quote")),
                    }
                )
    return out


def update_rows(records: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for r in records:
        calls = _calls_by_id(r)
        promises = {p["promise_key"]: (c, p) for c in ready_calls(r) for p in c.get("promises", [])}
        for c in ready_calls(r):
            for u in (c.get("card") or {}).get("promise_updates", []):
                made = promises.get(u.get("promise_key"))
                origin_call, origin = made if made else ({}, {})
                out.append(
                    {
                        "row_key": f"{r['lead_id']}|{c['call_id']}|{u.get('promise_key')}",
                        "lead_id": r["lead_id"],
                        "call_id": c["call_id"],
                        "call_no": c.get("call_no"),
                        "status": u.get("status"),
                        "update_quote": u.get("quote"),
                        "promise_made_on_call_no": origin_call.get("call_no"),
                        "promise_made_by": origin.get("made_by"),
                        "promise_what": origin.get("what"),
                        "promise_quote": origin.get("quote"),
                        "evidence": evidence(calls[c["call_id"]].get("masked_text"), u.get("quote")),
                    }
                )
    return out


def speaker_rows(records: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for r in records:
        for c in ready_calls(r):
            for it in c.get("items", []):
                # a gap the model assessed also rests on one line it gives as the lead's
                speaker = (it.get("detail") or {}).get("speaker")
                if it.get("source") not in SPEAKER_SOURCES or speaker != "lead":
                    continue
                out.append(
                    {
                        "row_key": f"{r['lead_id']}|{it['item_id']}",
                        "lead_id": r["lead_id"],
                        "call_id": c["call_id"],
                        "call_no": c.get("call_no"),
                        "kind": it.get("kind"),
                        "source": it.get("source"),
                        "category": it.get("category"),
                        "quote": it.get("quote"),
                        "minute": it.get("minute"),
                        "evidence": evidence(c.get("masked_text"), it.get("quote")),
                    }
                )
    return out


def confirmed_rows(records: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for r in records:
        for c in ready_calls(r):
            for it in c.get("items", []):
                if it.get("source") != "confirmed_summary":
                    continue
                out.append(
                    {
                        "row_key": f"{r['lead_id']}|{it['item_id']}",
                        "lead_id": r["lead_id"],
                        "call_id": c["call_id"],
                        "call_no": c.get("call_no"),
                        "kind": it.get("kind"),
                        "category": it.get("category"),
                        "advisor_quote": it.get("quote"),
                        "lead_quote": (it.get("detail") or {}).get("lead_quote"),
                        "minute": it.get("minute"),
                        "evidence": evidence(c.get("masked_text"), it.get("quote")),
                    }
                )
    return out


def _kind_label(item: Mapping[str, Any]) -> str:
    return f"{item.get('kind')}{ASSESSED_MARK if item.get('source') == 'ai_assessed' else ''}"


def story_rows(records: Iterable[Mapping[str, Any]], min_calls: int) -> list[dict[str, Any]]:
    out = []
    for r in records:
        story = r.get("story") or {}
        ready = ready_calls(r)
        if len(ready) < min_calls or not story.get("text"):
            continue
        as_of = next((c for c in ready if c["call_id"] == story.get("as_of_call_id")), None)
        summaries = "\n".join(
            f"call {c.get('call_no')} ({str(c.get('started_at'))[:10]}):"
            f" {(c.get('card') or {}).get('summary')}"
            for c in ready
        )
        items = "\n".join(
            f"call {c.get('call_no')} {_kind_label(it)} {it.get('category') or '-'}: {it.get('what')} "
            f'| "{it.get("quote")}"'
            for c in ready
            for it in c.get("items", [])
        )
        out.append(
            {
                "row_key": r["lead_id"],
                "lead_id": r["lead_id"],
                "analysed_calls": len(ready),
                "story_after_call_no": None if as_of is None else as_of.get("call_no"),
                "stale": story.get("stale"),
                "story": story.get("text"),
                "what_changed": story.get("what_changed"),
                "call_summaries": summaries,
                "items": items,
            }
        )
    return out


def _write_csv(path: Path, rows: Sequence[Mapping[str, Any]], verdicts: Sequence[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    columns = ["row"] + [k for k in (rows[0] if rows else {"row_key": ""}) if k != "row_key"]
    columns += [*verdicts, "notes"]
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=columns, lineterminator="\n", extrasaction="ignore")
        w.writeheader()
        for i, row in enumerate(rows, start=1):
            w.writerow({**{k: ("" if v is None else v) for k, v in row.items()}, "row": i})
    tmp.replace(path)


def write_sheets(folder: RunFolder, sizes: SheetSizes) -> dict[str, int]:
    """Write the sheets that do not exist yet. Returns rows written per sheet (existing sheets: -1)."""
    seed = str(folder.sample()["spec"]["seed"])
    records = list(folder.lead_results("A"))
    candidates = {
        "promises": (promise_rows(records), sizes.promises),
        "promise_updates": (update_rows(records), sizes.promise_updates),
        "speakers": (speaker_rows(records), sizes.speakers),
        "confirmed_summaries": (confirmed_rows(records), sizes.confirmed_summaries),
        "stories": (story_rows(records, sizes.story_min_calls), sizes.stories),
    }
    out: dict[str, int] = {}
    for name, (rows, n) in candidates.items():
        path = folder.sheets_dir / f"{name}.csv"
        if path.exists():
            out[name] = -1
            continue
        picked = _pick(f"{seed}|sheet|{name}", rows, n)
        _write_csv(path, picked, SHEETS[name])
        out[name] = len(picked)
    return out


def verdict(value: str | None, *, where: str) -> bool | None:
    v = (value or "").strip().lower()
    if v == "" or v in NOT_APPLICABLE:
        return None
    if v in YES:
        return True
    if v in NO:
        return False
    raise SheetError(f"{where}: {value!r} is not a verdict (use y or n; leave empty or n/a to skip)")


def read_sheet(path: Path) -> list[dict[str, str]]:
    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def score_column(rows: Sequence[Mapping[str, str]], column: str, sheet: str) -> dict[str, Any]:
    yes = no = unchecked = 0
    for i, row in enumerate(rows, start=1):
        v = verdict(row.get(column), where=f"{sheet}.csv row {row.get('row') or i}, column {column}")
        if v is None:
            unchecked += 1
        elif v:
            yes += 1
        else:
            no += 1
    return {
        "rows": len(rows),
        "checked": yes + no,
        "yes": yes,
        "no": no,
        "unchecked": unchecked,
        "value": rate(yes, yes + no),
    }


_INT = re.compile(r"\d{1,4}")


def score_masking(path: Path) -> dict[str, Any]:
    """The masking audit sheet: `names_left` is the number of names a person found left in the
    call (0 when none); empty = not checked yet. The value is the share of checked calls with a
    name left."""
    rows = read_sheet(path)
    checked = with_names = unchecked = 0
    for i, row in enumerate(rows, start=1):
        raw = (row.get("names_left") or "").strip()
        if raw == "":
            unchecked += 1
            continue
        if not _INT.fullmatch(raw):
            raise SheetError(f"masking sheet row {row.get('ref') or i}: names_left must be a whole number")
        checked += 1
        with_names += int(raw) > 0
    return {
        "rows": len(rows),
        "checked": checked,
        "calls_with_a_name_left": with_names,
        "unchecked": unchecked,
        "value": rate(with_names, checked),
    }


def score_sheets(folder: RunFolder) -> dict[str, Any]:
    scores: dict[str, Any] = {}
    loaded: dict[str, list[dict[str, str]]] = {}
    for measure, (sheet, column) in MEASURES.items():
        path = folder.sheets_dir / f"{sheet}.csv"
        if not path.is_file():
            continue
        if sheet not in loaded:
            loaded[sheet] = read_sheet(path)
        scores[measure] = score_column(loaded[sheet], column, sheet)
    masking = folder.masking_dir / "sheet.csv"
    if masking.is_file():
        scores["masking_names_left"] = score_masking(masking)
    write_json(folder.sheets_dir / "scores.json", scores)
    return scores
