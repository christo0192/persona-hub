"""Checks a chat answer before it is stored (the first failure ends it; codes in brackets).

1. One JSON object with exactly the seven keys of `chat.prompt.SCHEMA`, the right types, lengths
   and counts (invalid_output).
2. The run used no tool: any item type other than `agent_message` and `reasoning` refuses the
   answer (unsafe_output, counted as tool_used). With HUB_CHAT_TOOL_ITEMS=count the types are
   only recorded (`tool_items`).
3. Refs: a citation whose ref is unknown, or a group/playbook ref, is dropped; a what-worked ref
   that is not a known group/playbook ref is dropped (counted). No evidence citation left while
   `not_in_record` is false: ungrounded. `not_in_record` true turns coverage `full` into `none`.
4. `what_worked` when the context had no group and no playbook, or with no ref left: set to null
   (counted).
5b. Quotes, only when call transcripts were sent (prompt v2): every quoted span in the answer,
   the next steps, the what-worked text and the citation reasons is checked against everything
   that was sent (the record, the group and playbook lines, the transcript passages, the
   question) and the program names. Quote marks: straight and curly double quotes, low-9 quotes,
   guillemets, and straight or curly single quotes that open and close a span (an apostrophe
   inside a word is not one). A mark that cannot open a span (it follows a letter or digit, as in
   a size in inches) does not. A span may run over line breaks. An ellipsis splits a span into
   separate pieces. Both sides are compared as word sequences: lower case, every run of
   whitespace one space, punctuation and dashes dropped. A piece of 4 or more words that is not
   found refuses the answer (ungrounded_quote); shorter pieces are counted only (loose_quotes).
   A transcript ref (T<call>.<n>) is evidence only when its passage was sent.
5. Facts: a money amount, a percentage or a program name in the answer, the next steps or a
   citation reason must be in this lead's record, the question, or the approved playbook content
   (B lines: persona guidance, approved snippets, approved program facts); group figures and
   other leads' reply summaries (W lines) ground only the what-worked text. Otherwise the answer
   is refused (ungrounded_fact). Other numbers and date words that were not sent are counted
   only (loose_numbers, loose_dates): ordinary advice such as "call again in 2 days" must pass.
6. Secrets (every text, citation reasons included): a run of 24 or more key-like characters,
   or a token, key or path marker (unsafe_output).
7. Masking: every text (citation reasons included) is masked again, grouped phone numbers
   first (chat.phone); a change is kept and counted (masked_in_answer); structured personal data
   left after masking refuses the answer (unsafe_output).
Any exception inside the checks refuses the answer as invalid_output.
Then each kept ref is resolved from the renderer's ref table (call ids come from there, never
from the model) into the stored answer.
"""

from __future__ import annotations

import contextlib
import re
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from hub_worker.chat.context import Rendered
from hub_worker.chat.phone import grouped_phones, mask_grouped_phones
from hub_worker.extraction.transcript import norm
from hub_worker.extraction.validate import parse_json_answer
from hub_worker.masking import Masker

KEYS = ("answer", "not_in_record", "citations", "what_worked", "next_steps", "coverage", "confidence")
COVERAGE = ("full", "partial", "none")
CONFIDENCE = ("high", "medium", "low")
ANSWER_MAX = 1200
WHY_MAX = 120
STEP_MAX = 160
WORKED_MAX = 600
MAX_CITATIONS = 8
MAX_WORKED_REFS = 6
MAX_STEPS = 3
ALLOWED_ITEMS = frozenset(("agent_message", "reasoning"))

_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")
_MONTHS = [
    "january",
    "february",
    "march",
    "april",
    "june",
    "july",
    "august",
    "september",
    "october",
    "november",
    "december",
    "jan",
    "feb",
    "mar",
    "apr",
    "jun",
    "jul",
    "aug",
    "sep",
    "sept",
    "oct",
    "nov",
    "dec",
]
_DATE_WORDS = frozenset(
    [*_MONTHS, "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
)
_NUM = r"\d+(?:[.,]\d+)*"
# a money amount: a currency sign or word before the number, or an amount word or currency after it
_MONEY = re.compile(
    rf"(?:₹|\brs\.?|\binr\b|\$|\busd\b)\s*({_NUM})\s*(k|lakhs?|lacs?|crores?|cr)?\b"
    rf"|\b({_NUM})\s*(k|lakhs?|lacs?|crores?|cr|lpa|rupees?|inr|rs)\b",
    re.IGNORECASE,
)
_PERCENT = re.compile(rf"({_NUM})\s*(?:%|percent\b|per cent\b)", re.IGNORECASE)
_SECRETS = (
    re.compile(r"[A-Za-z0-9_+/=-]{24,}"),
    re.compile(r"\beyJ"),
    re.compile(r"BEGIN "),
    re.compile(r"auth\.json", re.IGNORECASE),
    re.compile(r"/data/"),
    re.compile(r"/run/"),
    re.compile(r"HUB_"),
    re.compile(r"\bsk-[A-Za-z0-9]"),
)
_ELLIPSIS = re.compile(r"\.{3,}|…")
_WORDS = re.compile(r"[^\W_]+")
QUOTE_MIN_WORDS = 4
QUOTE_MAX_CHARS = 2000
# quote marks by family: (opening marks, closing marks); straight marks are both, by position
_FAMILIES = {
    "double": ('"“„', '"”“'),
    "single": ("'‘‚", "'’‘"),
    "angle": ("«‹", "»›"),
}
_FAMILY_OF = {ch: name for name, (opens, closes) in _FAMILIES.items() for ch in opens + closes}
_OPEN_BEFORE = set("([{—–-/:")
_MULT = {"k": 1_000, "lakh": 100_000, "lakhs": 100_000, "lac": 100_000, "lacs": 100_000, "crore": 10_000_000,
         "crores": 10_000_000, "cr": 10_000_000}  # fmt: skip


@dataclass
class Checked:
    ok: bool
    code: str | None  # the failure code when not ok
    answer: dict[str, Any] | None  # the stored answer when ok
    checks: Counter[str] = field(default_factory=Counter)
    tool_items: dict[str, int] = field(default_factory=dict)


def _fail(code: str, checks: Counter[str], tool_items: dict[str, int] | None = None) -> Checked:
    checks[code] += 1
    return Checked(False, code, None, checks, tool_items or {})


def _str(v: object, lo: int, hi: int) -> bool:
    return isinstance(v, str) and lo <= len(v.strip()) and len(v) <= hi


def _shape_ok(obj: object) -> bool:
    if not isinstance(obj, dict) or set(obj) != set(KEYS):
        return False
    if not _str(obj["answer"], 1, ANSWER_MAX) or not isinstance(obj["not_in_record"], bool):
        return False
    cites = obj["citations"]
    if not isinstance(cites, list) or len(cites) > MAX_CITATIONS:
        return False
    for c in cites:
        if not isinstance(c, dict) or not set(c) <= {"ref", "why"} or not _str(c.get("ref"), 1, 10):
            return False
        if "why" in c and c["why"] is not None and not _str(c["why"], 0, WHY_MAX):
            return False
    ww = obj["what_worked"]
    if ww is not None:
        if not isinstance(ww, dict) or set(ww) != {"text", "refs"} or not _str(ww["text"], 1, WORKED_MAX):
            return False
        refs = ww["refs"]
        if not isinstance(refs, list) or len(refs) > MAX_WORKED_REFS or not all(_str(r, 1, 10) for r in refs):
            return False
    steps = obj["next_steps"]
    if not isinstance(steps, list) or len(steps) > MAX_STEPS or not all(_str(s, 1, STEP_MAX) for s in steps):
        return False
    return obj["coverage"] in COVERAGE and obj["confidence"] in CONFIDENCE


def _plain(numbers: Iterable[str]) -> set[str]:
    out = set()
    for n in numbers:
        out.add(n)
        out.add(n.replace(",", ""))
    return out


def _amount_grounded(num: str, mult: str | None, said: set[str], hay: str) -> bool:
    """An amount is grounded when the record holds its value (as written, without commas, or
    multiplied out), and, for an amount with a multiplier word ("2 lakh"), only when the record
    holds the multiplied value or the same number with an amount word: a bare "2" (a call number,
    a date) never vouches for "2 lakh"."""
    plain = num.replace(",", "")
    factor = _MULT.get((mult or "").lower())
    if not factor:
        return bool({num, plain} & said)
    with contextlib.suppress(ValueError, OverflowError):  # a huge digit run is never grounded
        if str(round(float(plain) * factor)) in said:
            return True
    unit = re.escape(num) + r"\s*(?:k|lakhs?|lacs?|crores?|cr)\b"
    return re.search(r"(?<![\d.,])" + unit, hay) is not None


def facts_check(
    texts: Iterable[str], hay: str, program_names: Iterable[str]
) -> tuple[str | None, Counter[str]]:
    """(failure code or None, counts). `hay` is the normalised text that was sent."""
    said = _plain(_NUMBER.findall(hay))
    hay_words = set(re.findall(r"[a-z]+", hay))
    counts: Counter[str] = Counter()
    names = [norm(n) for n in program_names if n.strip()]
    for text in texts:
        low = text.lower()
        for m in _MONEY.finditer(text):
            num, mult = (m.group(1), m.group(2)) if m.group(1) else (m.group(3), m.group(4))
            if not _amount_grounded(num, mult, said, hay):
                counts["ungrounded_money"] += 1
        for m in _PERCENT.finditer(text):
            # a percentage must have been sent as one ("50%", "50 percent"), not as any number
            pct = r"(?<![\d.,])" + re.escape(m.group(1)) + r"\s*(?:%|percent\b|per cent\b)"
            if re.search(pct, hay) is None:
                counts["ungrounded_percent"] += 1
        n_low = norm(text)
        for name in names:
            if name in n_low and name not in hay:
                counts["ungrounded_program"] += 1
        for num in _NUMBER.findall(text):
            if num not in said and num.replace(",", "") not in said:
                counts["loose_numbers"] += 1
        for w in set(re.findall(r"[a-z]+", low)) & _DATE_WORDS:
            if w not in hay_words:
                counts["loose_dates"] += 1
    refused = any(counts[k] for k in ("ungrounded_money", "ungrounded_percent", "ungrounded_program"))
    return ("ungrounded_fact" if refused else None), counts


_DATE_NUMERIC = re.compile(r"\b\d{1,4}[/-]\d{1,2}[/-]\d{1,4}\b|\b\d{1,2}(?:st|nd|rd|th)\b", re.IGNORECASE)


def fact_like(text: str) -> bool:
    """True when `text` holds a money amount, a percentage or a date (a month or weekday word, or
    a numeric date): what another lead's reply summary must not carry into a prompt."""
    if _MONEY.search(text) or _PERCENT.search(text) or _DATE_NUMERIC.search(text):
        return True
    return bool(set(re.findall(r"[a-z]+", text.lower())) & _DATE_WORDS)


def quote_norm(text: str) -> str:
    """The quote check's normalisation: the words in order, lower case, single spaces; every
    punctuation mark, dash and quote mark dropped."""
    return " ".join(_WORDS.findall(text.lower()))


def _can_open(ch: str, prev: str, nxt: str) -> bool:
    if ch in "\"'":  # straight marks open after a space, a line start or an opening bracket
        return (prev.isspace() or prev in _OPEN_BEFORE or prev == "") and not nxt.isspace() and nxt != ""
    return ch in "“„«‹‘‚"


def _can_close(ch: str, prev: str, nxt: str) -> bool:
    if ch in "\"'":
        return prev != "" and not prev.isspace() and not nxt.isalnum()
    return ch in "”“»›’‘"


def quoted_spans(text: str) -> list[tuple[str, str]]:
    """(family, text) of each quoted span (see check 5b), outermost only."""
    spans: list[tuple[str, str]] = []
    family: str | None = None
    start = 0
    for i, ch in enumerate(text):
        fam = _FAMILY_OF.get(ch)
        if fam is None:
            continue
        prev = text[i - 1] if i > 0 else ""
        nxt = text[i + 1] if i + 1 < len(text) else ""
        if fam == "single" and prev.isalnum() and nxt.isalnum():
            continue  # an apostrophe inside a word
        if family is None:
            if _can_open(ch, prev, nxt):
                family, start = fam, i + 1
        elif fam == family and _can_close(ch, prev, nxt) and i > start:
            spans.append((family, text[start:i][:QUOTE_MAX_CHARS]))
            family = None
    return spans


def quotes_check(texts: Iterable[str], sources: Iterable[str]) -> tuple[str | None, Counter[str]]:
    """(ungrounded_quote or None, counts): see check 5b. `sources` are the texts that were sent
    (each searched on its own, as a word sequence)."""
    hay = [f" {quote_norm(x)} " for x in sources if x]
    counts: Counter[str] = Counter()
    for text in texts:
        for family, span in quoted_spans(text):
            for piece in _ELLIPSIS.split(span):
                q = quote_norm(piece)
                words = len(q.split())
                if not words:
                    continue
                if words < QUOTE_MIN_WORDS:
                    if family != "single":  # a short single-quoted span is no quote at all
                        counts["loose_quotes"] += 1
                elif not any(f" {q} " in h for h in hay):
                    counts["ungrounded_quote"] += 1
    return ("ungrounded_quote" if counts["ungrounded_quote"] else None), counts


def secret_found(text: str) -> bool:
    return any(p.search(text) for p in _SECRETS)


def validate(*args: Any, **kwargs: Any) -> Checked:
    """`_validate`, with any exception of the checks themselves turned into a refused answer
    (invalid_output): an answer that cannot be checked is never stored."""
    try:
        return _validate(*args, **kwargs)
    except Exception:
        return _fail("invalid_output", Counter({"check_error": 1}))


def _validate(
    raw: str | None,
    rendered: Rendered,
    *,
    items: Mapping[str, int],
    masker: Masker,
    program_names: Iterable[str] = (),
    tool_items: str = "refuse",
    model: str = "",
    prompt_version: str = "",
    now: datetime | None = None,
) -> Checked:
    checks: Counter[str] = Counter()
    # 1. shape
    obj = parse_json_answer(raw)
    if not _shape_ok(obj):
        return _fail("invalid_output", checks)
    assert isinstance(obj, dict)
    # 2. no tool use
    tools = {t: n for t, n in items.items() if t not in ALLOWED_ITEMS and n}
    if tools:
        if tool_items != "count":
            checks["tool_used"] += sum(tools.values())
            return _fail("unsafe_output", checks, tools)
        checks["tool_items"] += sum(tools.values())
    # 3. refs
    refs = rendered.refs
    kept: list[tuple[str, str | None]] = []
    for c in obj["citations"]:
        ref = c["ref"].strip()
        r = refs.get(ref)
        if r is None or not r.evidence:
            checks["refs_dropped"] += 1
            continue
        if ref in (k for k, _ in kept):
            continue
        why = c.get("why")
        kept.append((ref, why.strip() if isinstance(why, str) and why.strip() else None))
    not_in_record = obj["not_in_record"]
    if not not_in_record and not kept:
        return _fail("ungrounded", checks, tools)
    coverage = obj["coverage"]
    if not_in_record and coverage == "full":
        coverage = "none"
        checks["coverage_forced"] += 1
    # 4. what worked
    ww = obj["what_worked"]
    ww_refs: list[str] = []
    if ww is not None:
        if not (rendered.has_group or rendered.has_playbook):
            checks["what_worked_dropped"] += 1
            ww = None
        else:
            for ref in ww["refs"]:
                r = refs.get(ref.strip())
                if r is None or r.evidence:
                    checks["refs_dropped"] += 1
                elif r.ref not in ww_refs:
                    ww_refs.append(r.ref)
            if not ww_refs:
                checks["what_worked_dropped"] += 1
                ww = None
    # The texts this lead's record (or approved playbook content) must ground: the answer, the
    # next steps and every citation reason. Only the what-worked text may rest on group lines.
    whys = [why for _, why in kept if why]
    record_texts = [obj["answer"], *obj["next_steps"], *whys]
    group_texts = [ww["text"]] if ww else []
    texts = [*record_texts, *group_texts]
    # 5b. quotes (only with call transcripts in the prompt)
    if rendered.tx is not None:
        sent = [rendered.parts.get(k, "") for k in ("RECORD", "GROUP", "PLAYBOOK", "TRANSCRIPTS", "QUESTION")]
        code, quote_counts = quotes_check(texts, [*sent, *rendered.tx.sent, *program_names])
        checks.update(quote_counts)
        if code:
            return _fail(code, checks, tools)
    # 5. facts
    grounded = (
        rendered.hay + " " + rendered.hay_playbook
    )  # this lead's record, the question, approved content
    code, fact_counts = facts_check(record_texts, grounded, program_names)
    checks.update(fact_counts)
    if code is None and group_texts:
        both = grounded + " " + rendered.hay_group
        code, group_counts = facts_check(group_texts, both, program_names)
        checks.update(group_counts)
    if code:
        return _fail(code, checks, tools)
    # 6. secrets
    if any(secret_found(t) for t in texts):
        checks["secret"] += 1
        return _fail("unsafe_output", checks, tools)
    # 7. masking: grouped phone numbers first (chat.phone), then the full masker
    masked_by_text: dict[str, str] = {}
    for t in texts:
        if t in masked_by_text:
            continue
        grouped, _ = mask_grouped_phones(t)
        m = masker.mask(grouped).masked
        if m.leaks or grouped_phones(m.text):
            checks["leak"] += 1
            return _fail("unsafe_output", checks, tools)
        if m.text != t:
            checks["masked_in_answer"] += 1
        masked_by_text[t] = m.text
    answer_text = masked_by_text[obj["answer"]]
    steps = [masked_by_text[t] for t in obj["next_steps"]]
    ww_text = masked_by_text[ww["text"]] if ww else None
    citations = []
    for ref, why in kept:
        r = refs[ref]
        citation = {
            "ref": r.ref, "kind": r.kind, "label": r.label, "call_id": r.call_id, "call_no": r.call_no,
            "call_started_at": r.call_started_at, "why": masked_by_text[why] if why else None,
        }  # fmt: skip
        if r.kind == "transcript":
            citation["minute"] = r.minute
        citations.append(citation)
    what_worked = None
    if ww is not None:
        what_worked = {
            "text": ww_text,
            "basis": rendered.basis,
            "refs": ww_refs,
            "playbook_snippet_ids": sorted(
                {refs[r].snippet_id for r in ww_refs if refs[r].snippet_id is not None}  # type: ignore[misc]
            ),
        }
    answer = {
        "text": answer_text,
        "not_in_record": not_in_record,
        "citations": citations,
        "what_worked": what_worked,
        "next_steps": steps,
        "coverage": coverage,
        "confidence": obj["confidence"],
        "model": model,
        "prompt_version": prompt_version,
        "written_at": (now or datetime.now(UTC)).isoformat(),
    }
    return Checked(True, None, answer, checks, tools)
