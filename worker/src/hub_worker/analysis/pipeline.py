"""The per-call analysis pipeline as a pure function (design 7.4 to 7.8 and 7.12).

`analyse_batch(calls, lead, deps)` takes 1 to 3 calls of ONE lead and returns a `PipelineResult`:
one outcome per call and a `WriteSet` for a later step to apply in one transaction. It opens no
database connection and no network connection; the model runs through the injected runner.

Steps, per call and then for the batch:
 1. gate: no text -> NO_TRANSCRIPT; call after the lead's sale date -> NOT_ELIGIBLE; mask in
    memory; under `min_chars` characters after masking -> NOT_ELIGIBLE; the masking gate
    refuses -> MASKING_REFUSED; the call cannot be put into a prompt -> FAILED.
 2. lead context per call (design 7.6): the current persona and anchor (only an approved persona
    code is passed), the open promises made on calls that started before this call (keys PR-1,
    PR-2 ... mapped back to the stored keys), and the call's number among the lead's calls.
    Then the lead digest, built once per prompt from stored rows only (all masked; no earlier
    transcript): the one-line summaries of the lead's other analysed calls (earlier or later; the
    latest 8 and a count of older ones), its stored items by kind (at most 30, newest first), and
    the current story, or the stored situation paragraph when there is no story. The prompt places
    it in the latest call's block and asks that call's section for the lead story.
    Context and digest text that would fail the prompt's own checks is left out and counted.
 3. one model run for the calls that passed, through the runner; limit, lock, login and missing
    CLI -> PAUSE for every call in the prompt; any other failure -> RETRY (FAILED once the job's
    attempts are used up).
 4. strict validation of the answer (`extraction.validate`): a rejected call section -> RETRY on
    its own (FAILED once attempts are used up). The runner's `record_job_success()` is called
    only when at least one call's answer validated.
 5. rows for each accepted call: items, promises (due date stored only when stated, design 5.6),
    resolutions of earlier promises by key, objection exchanges, the call's analysis card.
 6. the persona rule (R-call, options off) over all of the lead's items, old and new, where a
    re-read call's old items are replaced by its new ones; a change of persona from a stored one
    writes an activity event. Skill gaps the model assessed (`ai_assessed`) are left out: they
    are stored with their own source and never feed the rule, the lead digest or the card's
    item lists (the lead page compares them with the advisor's gaps, migration 20261206001200).
 7. the lead card rebuilt from all items, call summaries and pay quotes, with the lead story: the
    new one when the asked section returned one that passed every check (the validator's, then
    the masking check here: masking the story again must change nothing), else the previous one
    marked stale. The story is display only: nothing in steps 5 and 6 reads it.
 8. advisor factors and why the lead has not enrolled (prompt v6.2, owner decision of 3 December
    2026). Each accepted call's advisor factors become `advisor_factor` rows (a re-read call's old
    ones are replaced, as its items are); they are never items of the lead and never reach steps
    5 to 7. The note (`lead_insight.not_enrolled`) is grounded by code, never by trust: its lead
    reason must be the category of at least one of the lead's stated objection items, its advisor
    reason the category of at least one of the lead's advisor factors (stored ones of other calls
    and this run's; "none" is grounded by an uncoded one). No reasoning without its evidence: a
    note with a given reason that does not ground is refused whole and counted; a note whose
    reasons are both null is kept as "unclear". `side` is set from the reasons (lead, advisor,
    both, unclear), each correction counted. Like the story, the stored note is the one from the
    newest read that produced one that passed; a read that produces none (or a refused one) keeps
    the previous note, marked stale and grounded again against the rows as they now are, and
    removes it when one of its reasons no longer grounds.

Raw transcript text stays inside step 1: only masked text goes to the model, and only quotes and
cut advisor turns (masked) reach the rows. Logs carry keyed references and counts only.
"""

from __future__ import annotations

import hashlib
import re
import textwrap
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, Protocol

from hub_worker.analysis.card import CallSummary, PayQuote, build_lead_card
from hub_worker.analysis.rows import (
    AI_ASSESSED,
    EVENT_KIND_PERSONA_CHANGE,
    EVENT_SOURCE,
    TRANSCRIPT_SOURCE,
    ActivityEventRow,
    AdvisorFactorRow,
    CallAnalysisRow,
    CallStateRow,
    LeadInsightRow,
    LeadItemRow,
    LeadPersonaRow,
    ObjectionExchangeRow,
    PromiseResolution,
    PromiseRow,
    WriteSet,
)
from hub_worker.analysis.types import (
    CallOutcome,
    CallToAnalyse,
    LeadState,
    Outcome,
    PipelineResult,
    PriorCall,
    RunSummary,
    StoredPromise,
)
from hub_worker.config import Settings
from hub_worker.extraction.prompt import (
    DIGEST_KINDS,
    CallInput,
    DigestCall,
    DigestFactor,
    DigestItem,
    LeadContext,
    LeadDigest,
    OpenPromise,
    PromptBuilder,
    PromptError,
)
from hub_worker.extraction.prompt import MARKER as PROMPT_MARKER
from hub_worker.extraction.schema import CATEGORY_RE, MAX_STORY
from hub_worker.extraction.taxonomy import SummaryTerms, Taxonomy
from hub_worker.extraction.transcript import norm
from hub_worker.extraction.validate import (
    AdvisorFactor,
    CallAnalysis,
    ExtractedItem,
    LeadStory,
    NotEnrolled,
    validate_answer,
)
from hub_worker.logs import get_logger, ref
from hub_worker.masking import MaskedTranscript, MaskingGateError, MaskResult, check_sendable, leak_scan
from hub_worker.model_runner import RunResult, RunStatus
from hub_worker.persona import (
    HINT_NONE,
    CallSignal,
    Item,
    PersonaRules,
    Placement,
    RuleOptions,
    assign_persona,
)
from hub_worker.workdays import ist_date

log = get_logger(__name__)

# the prompt's own context limits (extraction.prompt): one line, 200 characters, no personal data
MAX_CONTEXT_TEXT = 200
_TEMPLATE_TOKEN = re.compile(r"\{\{[A-Z_]+\}\}")
_CATEGORY = re.compile(CATEGORY_RE)
_CODE = re.compile(r"[A-Z]{2,6}_[A-Z][0-9]{2}")
# the answer schema allows at most 20 promise updates per call; offer no more open promises
MAX_OPEN_PROMISES = 20
PERSONA_RULE_METHOD = "r_call"
# the lead digest (design 7.6)
DIGEST_CALLS = 8  # other calls' summaries in full; older ones are counted
DIGEST_ITEMS = 30  # stored items, newest first
DIGEST_FACTORS = 10  # stored advisor factors, newest first
STORY_PREFIX = 2  # story lines are sent as "| <line>"
# why the lead has not enrolled: the side follows from which grounded reasons are present
SIDE_OF = {(True, True): "both", (True, False): "lead", (False, True): "advisor", (False, False): "unclear"}


class Masking(Protocol):
    def mask(self, text: str) -> MaskResult: ...


class Runner(Protocol):
    def run(self, prompt: str) -> RunResult: ...

    def record_job_success(self) -> None: ...


class PipelineError(RuntimeError):
    """A fault inside the pipeline. The message names the stage only, never data."""


def utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class Deps:
    masker: Masking
    runner: Runner
    prompts: PromptBuilder
    rules: PersonaRules
    taxonomy: Taxonomy
    terms: SummaryTerms
    model: str
    item_method: str
    require_ner: bool = True
    min_chars: int = 300
    max_attempts: int = 3
    clock: Callable[[], datetime] = field(default=utc_now)

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        masker: Masking,
        runner: Runner,
        clock: Callable[[], datetime] = utc_now,
    ) -> Deps:
        return cls(
            masker=masker,
            runner=runner,
            prompts=PromptBuilder.load(settings),
            rules=PersonaRules.load(settings.private_dir),
            taxonomy=Taxonomy.load(settings.private_dir),
            terms=SummaryTerms.load(settings.private_dir),
            model=settings.model,
            item_method=settings.item_method,
            require_ner=settings.mask_require_ner,
            min_chars=settings.min_transcript_chars,
            max_attempts=settings.analysis_max_attempts,
            clock=clock,
        )


@dataclass
class _Prepared:
    call: CallToAnalyse
    inp: CallInput
    keymap: dict[str, str]  # PR-n -> stored promise key
    context_dropped: int


@dataclass(frozen=True)
class _Accepted:
    call: CallToAnalyse
    analysis: CallAnalysis
    items: tuple[LeadItemRow, ...]
    objections: tuple[tuple[LeadItemRow, ExtractedItem], ...]  # stated objection rows and their source
    promises: tuple[PromiseRow, ...]
    updates: tuple[dict[str, Any], ...]  # validated updates with stored keys, for the call card
    pay_quotes: tuple[dict[str, Any], ...]
    counts: Counter[str]
    story: LeadStory | None = None  # the lead story, after every check (display only)
    factors: tuple[AdvisorFactorRow, ...] = ()  # advisor factors (never items of the lead)
    note: NotEnrolled | None = None  # why the lead has not enrolled, before grounding


def _hash(*parts: str, n: int) -> str:
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()[:n]


def _minute(value: float | None) -> float | None:
    return None if value is None else round(float(value), 1)


def _iso(value: Any) -> Any:
    return value.isoformat() if hasattr(value, "isoformat") else value


def _safe_text(text: str | None, limit: int = MAX_CONTEXT_TEXT) -> str | None:
    """Context text the prompt will accept, cut to `limit` characters, or None (counted by the
    caller) when it would not be accepted."""
    t = " ".join((text or "").split())[: max(limit, 0)]
    if not t:
        return None
    if leak_scan(t) or _TEMPLATE_TOKEN.search(t) or PROMPT_MARKER in t:
        return None
    return t


def _call_key(c: CallToAnalyse | PriorCall) -> tuple[datetime, str]:
    return (c.started_at, c.call_id)


# ------------------------------------------------------------------ step 2: lead context
def _offered(p: StoredPromise, call: CallToAnalyse) -> bool:
    """Only promises made before this call can be updated by it."""
    if p.call_started_at is not None:
        return p.call_started_at < call.started_at
    return p.made_on < ist_date(call.started_at)


def _context(call: CallToAnalyse, lead: LeadState, deps: Deps) -> tuple[LeadContext, dict[str, str], int]:
    dropped = 0
    persona = lead.persona_code if lead.persona_code in deps.rules.personas else None
    anchor = None
    if persona is not None and lead.anchor_category and _CATEGORY.fullmatch(lead.anchor_category):
        anchor = lead.anchor_category

    floor = datetime.min.replace(tzinfo=UTC)
    offered = sorted(
        (p for p in lead.open_promises if _offered(p, call)),
        key=lambda p: (p.made_on, p.call_started_at or floor, p.promise_key),
    )
    if len(offered) > MAX_OPEN_PROMISES:
        dropped += len(offered) - MAX_OPEN_PROMISES
        offered = offered[-MAX_OPEN_PROMISES:]
    promises: list[OpenPromise] = []
    keymap: dict[str, str] = {}
    for p in offered:
        what = _safe_text(p.what)
        if what is None or p.made_by not in ("advisor", "lead"):
            dropped += 1
            continue
        key = f"PR-{len(promises) + 1}"
        keymap[key] = p.promise_key
        promises.append(OpenPromise(key, p.made_by, what, p.made_on, p.due_on))
    return LeadContext(persona, anchor, tuple(promises)), keymap, dropped


def _numbering(lead: LeadState, prompt_calls: Sequence[CallToAnalyse]) -> dict[str, int]:
    """Call numbers by start time over the lead's analysed calls and the calls of this prompt."""
    starts: dict[str, datetime] = {c.call_id: c.started_at for c in lead.prior_calls}
    for it in lead.items:
        starts.setdefault(it.call_id, it.call_started_at)
    for f in lead.advisor_factors:
        starts.setdefault(f.call_id, f.call_started_at)
    for c in prompt_calls:
        starts[c.call_id] = c.started_at
    order = sorted(starts, key=lambda cid: (starts[cid], cid))
    return {cid: i + 1 for i, cid in enumerate(order)}


def _story_lines(text: str) -> tuple[str, ...] | None:
    """A story or situation paragraph as lines the prompt accepts (at most MAX_STORY characters
    in all, each line at most 200 with its prefix), or None when any of it would be refused."""
    whole = _safe_text(text, MAX_STORY)
    if whole is None:
        return None
    lines = textwrap.wrap(whole, width=MAX_CONTEXT_TEXT - STORY_PREFIX, break_long_words=True)
    checked = [_safe_text(line, MAX_CONTEXT_TEXT - STORY_PREFIX) for line in lines]
    if not checked or any(line is None for line in checked):
        return None
    return tuple(line for line in checked if line is not None)


def _digest(
    lead: LeadState, prompt_calls: Sequence[CallToAnalyse], rank: dict[str, int]
) -> tuple[LeadDigest, int]:
    """The lead digest for a prompt holding `prompt_calls` (design 7.6), and the number of lines
    left out because they would fail the prompt's checks. Built from stored rows only; the calls
    of the prompt itself are left out (their transcripts are in the prompt). Deterministic: the
    same stored state and the same prompt calls give the same digest."""
    dropped = 0
    in_prompt = {c.call_id for c in prompt_calls}

    others = sorted((c for c in lead.prior_calls if c.call_id not in in_prompt and c.summary), key=_call_key)
    shown = others[-DIGEST_CALLS:]
    calls: list[DigestCall] = []
    for c in shown:
        day = ist_date(c.started_at)
        prefix = f"call {rank[c.call_id]} · {day.isoformat()}: "
        summary = _safe_text(c.summary, MAX_CONTEXT_TEXT - len(prefix))
        if summary is None:
            dropped += 1
            continue
        calls.append(DigestCall(rank[c.call_id], day, summary))

    stated = [
        it
        for it in lead.items
        if it.source == "stated" and it.call_id not in in_prompt and it.kind in DIGEST_KINDS
    ]
    newest = sorted(
        stated,
        key=lambda it: (it.call_started_at, it.minute if it.minute is not None else -1.0, it.item_id),
        reverse=True,
    )
    picked = newest[:DIGEST_ITEMS]
    items: list[DigestItem] = []
    for kind in DIGEST_KINDS:
        for it in (x for x in picked if x.kind == kind):
            code = it.category if it.category and _CODE.fullmatch(it.category) else None
            prefix = f"- {kind} · {code or 'no code'} · call {rank[it.call_id]}: "
            label = _safe_text(it.what, MAX_CONTEXT_TEXT - len(prefix))
            if label is None:
                dropped += 1
                continue
            items.append(DigestItem(kind, code, rank[it.call_id], label))

    # the advisor's side so far: stored advisor factors of the other calls, newest first, with codes
    theirs = sorted(
        (f for f in lead.advisor_factors if f.call_id not in in_prompt),
        key=lambda f: (f.call_started_at, f.minute if f.minute is not None else -1.0, f.factor_id),
        reverse=True,
    )
    factors: list[DigestFactor] = []
    for f in theirs[:DIGEST_FACTORS]:
        code = f.category if f.category and _CODE.fullmatch(f.category) else None
        prefix = f"- advisor · {code or 'no code'} · call {rank[f.call_id]}: "
        label = _safe_text(f.what, MAX_CONTEXT_TEXT - len(prefix))
        if label is None:
            dropped += 1
            continue
        factors.append(DigestFactor(code, rank[f.call_id], label))

    card = lead.previous_card or {}
    story, situation = card.get("story"), card.get("situation")
    story_lines: tuple[str, ...] = ()
    source = as_of = None
    if isinstance(story, Mapping) and isinstance(story.get("text"), str) and story["text"].strip():
        # the lead has a story: it is sent (or, when refused, nothing is), never the situation
        lines = _story_lines(story["text"])
        if lines is None:
            dropped += 1
        else:
            story_lines, source = lines, "story"
            as_of_id = story.get("as_of_call_id")
            as_of = rank.get(as_of_id) if isinstance(as_of_id, str) else None
    elif isinstance(situation, str) and situation.strip():
        lines = _story_lines(situation)
        if lines is None:
            dropped += 1
        else:
            story_lines, source = lines, "situation"

    digest = LeadDigest(
        calls=tuple(calls),
        older_calls=len(others) - len(shown),
        items=tuple(items),
        older_items=len(newest) - len(picked),
        story_lines=story_lines,
        story_source=source,
        story_as_of_call_no=as_of,
        first_call=len(prompt_calls) == 1 and not (set(rank) - in_prompt),
        advisor_factors=tuple(factors),
        older_advisor_factors=max(len(theirs) - DIGEST_FACTORS, 0),
    )
    return digest, dropped


# ------------------------------------------------------------------ step 5: rows of one call
def _item_source(x: ExtractedItem) -> str:
    """lead_item.source: whose words the item rests on. A gap the model assessed is its own
    source (the validator kept it only on a line of the lead's), so it is never `stated`."""
    if x.source == AI_ASSESSED:
        return AI_ASSESSED
    # personas come only from what the lead says: a quote that lies in an advisor's turn is kept
    # and marked, and the persona rule never scores it
    return "advisor_turn" if x.in_advisor_turn else "stated"


def _item_row(lead_id: str, call: CallToAnalyse, x: ExtractedItem, method: str) -> tuple[str, LeadItemRow]:
    detail: dict[str, Any] = {"speaker": x.speaker}
    if x.source is not None:
        detail["gap_source"] = x.source
    if x.confidence is not None:
        detail["confidence"] = x.confidence
    if x.outcome is not None:
        detail["outcome"] = x.outcome
    if x.answered is not None:
        detail["answered"] = x.answered
    if x.advisor_turn_check is not None:
        detail["reply_check"] = x.advisor_turn_check
    # the id does not depend on the source, which code derives from the same transcript every time
    h = _hash("stated", x.list_name, x.category or "", norm(x.quote), n=12)
    item_id = f"{call.call_id}:{x.kind}:{h}"
    row = LeadItemRow(
        item_id=item_id,
        lead_id=lead_id,
        call_id=call.call_id,
        call_started_at=call.started_at,
        kind=x.kind,
        category=x.category,
        quote=x.quote,
        minute=_minute(x.minute),
        is_primary=x.is_primary,
        method=method,
        what=x.what,
        source=_item_source(x),
        detail=detail,
    )
    return item_id, row


def _factor_rows(
    lead_id: str, call: CallToAnalyse, factors: Sequence[AdvisorFactor], counts: Counter[str]
) -> tuple[AdvisorFactorRow, ...]:
    """The call's advisor factors as rows. Stable ids: the same answer always gives the same ids;
    the same factor given twice is kept once (with the primary flag either copy had)."""
    rows: dict[str, AdvisorFactorRow] = {}
    for f in factors:
        h = _hash("advisor_factor", f.category or "", f.quote_speaker, norm(f.quote), n=12)
        factor_id = f"{call.call_id}:adv:{h}"
        if factor_id in rows:
            counts["duplicate_advisor_factors_dropped"] += 1
            if f.is_primary:
                rows[factor_id] = replace(rows[factor_id], is_primary=True)
            continue
        rows[factor_id] = AdvisorFactorRow(
            factor_id=factor_id,
            lead_id=lead_id,
            call_id=call.call_id,
            call_started_at=call.started_at,
            category=f.category,
            what=f.what,
            quote=f.quote,
            quote_speaker=f.quote_speaker,
            minute=_minute(f.minute),
            is_primary=f.is_primary,
        )
    return tuple(rows.values())


def _pay_quotes(a: CallAnalysis) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for name, value in (
        ("ctc_current", a.ctc.get("current")),
        ("ctc_expected", a.ctc.get("expected")),
        ("price_quoted", a.price.get("quoted")),
        ("monthly_emi", a.price.get("monthly_emi")),
    ):
        if value:
            out.append(
                {
                    "field": name,
                    "raw": value["raw"],
                    "quote": value["quote"],
                    "minute": _minute(value["minute"]),
                }
            )
    for d in a.price.get("discounts", []):
        out.append(
            {"field": "discount", "raw": d["label"], "quote": d["quote"], "minute": _minute(d["minute"])}
        )
    for d in a.price.get("discount_asks", []):
        out.append(
            {"field": "discount_ask", "raw": None, "quote": d["quote"], "minute": _minute(d["minute"])}
        )
    return out


def _accept(p: _Prepared, a: CallAnalysis, lead: LeadState, deps: Deps) -> _Accepted:
    call = p.call
    counts: Counter[str] = Counter()
    items: dict[str, LeadItemRow] = {}
    objections: list[tuple[LeadItemRow, ExtractedItem]] = []
    for x in a.items:
        item_id, row = _item_row(lead.lead_id, call, x, deps.item_method)
        if item_id in items:
            counts["duplicate_items_dropped"] += 1
            if items[item_id].source == AI_ASSESSED and row.source != AI_ASSESSED:
                # the same gap and line given twice: what the lead said outright wins over the
                # model's assessment of it
                items[item_id] = replace(row, is_primary=row.is_primary or items[item_id].is_primary)
                continue
            if row.is_primary and not items[item_id].is_primary:
                # the same item said twice: keep one, and keep the primary flag either copy had
                items[item_id] = replace(items[item_id], is_primary=True)
                objections = [
                    (replace(r, is_primary=True) if r.item_id == item_id else r, e) for r, e in objections
                ]
            continue
        items[item_id] = row
        if row.source == "advisor_turn":
            counts["advisor_turn_items"] += 1
        if x.kind == "objection":
            objections.append((row, x))
    for c in a.confirmed:
        h = _hash("confirmed_summary", c.kind, c.category or "", norm(c.advisor_quote), n=12)
        item_id = f"{call.call_id}:{c.kind}:{h}"
        if item_id in items:
            counts["duplicate_items_dropped"] += 1
            continue
        items[item_id] = LeadItemRow(
            item_id=item_id,
            lead_id=lead.lead_id,
            call_id=call.call_id,
            call_started_at=call.started_at,
            kind=c.kind,
            category=c.category,
            quote=c.advisor_quote,
            minute=_minute(c.minute),
            is_primary=False,
            method=deps.item_method,
            what=c.what,
            source="confirmed_summary",
            detail={"lead_quote": c.lead_quote, "speaker": "advisor"},
        )

    promises: dict[str, PromiseRow] = {}
    for pr in a.promises:
        key = f"{call.call_id}:pr:{_hash(pr.made_by, norm(pr.quote), n=10)}"
        if key in promises:
            counts["duplicate_promises_dropped"] += 1
            continue
        # design 5.6: due_on only when stated; the default is computed at read time
        stated = pr.due_on is not None
        promises[key] = PromiseRow(
            lead_id=lead.lead_id,
            promise_key=key,
            made_by=pr.made_by,
            what=pr.what,
            quote=pr.quote,
            call_id=call.call_id,
            call_no=call.call_no,
            minute=_minute(pr.minute),
            made_on=pr.made_on,
            due_on=pr.due_on if stated else None,
            due_source="stated" if stated else "default_2_working_days",
        )

    updates = tuple(
        {"promise_key": p.keymap[u.key], "status": u.status, "quote": u.quote}
        for u in a.promise_updates
        if u.key in p.keymap
    )
    story = a.lead_story
    if story is not None:
        why = _story_refused(story, deps)
        if why is not None:
            counts[f"story_dropped_{why}"] += 1
            story = None
        else:
            counts["story_accepted"] += 1
    note = a.not_enrolled
    if note is not None:
        why = _text_refused((note.reasoning,), deps)
        if why is not None:
            counts[f"not_enrolled_dropped_{why}"] += 1
            note = None
        else:
            counts["not_enrolled_accepted"] += 1
    return _Accepted(
        call=call,
        analysis=a,
        items=tuple(items.values()),
        objections=tuple(objections),
        promises=tuple(promises.values()),
        updates=updates,
        pay_quotes=tuple(_pay_quotes(a)),
        counts=counts,
        story=story,
        factors=_factor_rows(lead.lead_id, call, a.advisor_factors, counts),
        note=note,
    )


def _story_refused(story: LeadStory, deps: Deps) -> str | None:
    """Why the story may not be stored, or None. Masking it again must change nothing and find no
    personal data left (what the masking gate would refuse), and it must be text a later prompt's
    digest accepts (no template token, no block marker)."""
    return _text_refused((story.text, story.what_changed), deps)


def _text_refused(texts: Iterable[str | None], deps: Deps) -> str | None:
    """Why model-written text (the story, the note's reasoning) may not be stored, or None."""
    for text in texts:
        if text is None:
            continue
        masked = deps.masker.mask(text).masked
        if masked.leaks or masked.text != text or leak_scan(text):
            return "masking"
        if _TEMPLATE_TOKEN.search(text) or PROMPT_MARKER in text:
            return "unsafe_text"
    return None


def _call_card(acc: _Accepted) -> dict[str, Any]:
    a = acc.analysis
    ns = a.next_step
    return {
        "summary": a.summary,
        "role_source": a.role_source,
        "logistics_only": a.logistics_only,
        "persona_hint": a.persona_hint,
        "item_ids": [it.item_id for it in acc.items],
        "promise_keys": [p.promise_key for p in acc.promises],
        "promise_updates": [dict(u) for u in acc.updates],
        "next_step": None
        if ns is None
        else {
            "what": ns.what,
            "quote": ns.quote,
            "minute": _minute(ns.minute),
            "callback_on": _iso(ns.callback_on),
        },
        "ctc": {k: dict(v) if v else None for k, v in a.ctc.items()},
        "price": {
            "quoted": dict(a.price["quoted"]) if a.price.get("quoted") else None,
            "monthly_emi": dict(a.price["monthly_emi"]) if a.price.get("monthly_emi") else None,
            "discounts": [dict(d) for d in a.price.get("discounts", [])],
            "discount_asks": [dict(d) for d in a.price.get("discount_asks", [])],
        },
        "pay_quotes": [dict(q) for q in acc.pay_quotes],
    }


# ------------------------------------------------------------------ step 8: why not enrolled
def _reason_present(reason: str | None, grounds: set[str | None]) -> bool:
    """A reason stands when an item of its side carries its category ("none": an uncoded one)."""
    if reason is None:
        return False
    return (None if reason == "none" else reason) in grounds


def ground_not_enrolled(
    side: str,
    lead_reason: str | None,
    advisor_reason: str | None,
    objections: set[str | None],
    factors: set[str | None],
    prefix: str = "not_enrolled",
) -> tuple[tuple[str | None, str | None, str] | None, Counter[str]]:
    """Ground the two reasons by code: ((lead_reason, advisor_reason, side) or None, counts).

    `objections` holds the categories of the lead's stated objection items, `factors` those of its
    advisor factors (None for an uncoded one). No reasoning without its evidence: when a reason was
    given (anything but null) and no row of its side carries it, the whole note is refused (None;
    counted `<prefix>_lead_reason_ungrounded` / `_advisor_reason_ungrounded` and
    `<prefix>_dropped_ungrounded`), because its reasoning was written to explain that reason. A
    note whose reasons were both null is kept as "unclear". Otherwise the side is set from the
    reasons given (lead, advisor, both, or unclear when neither), and a side that changes is
    counted as `<prefix>_side_corrected` and `<prefix>_side_<given>_to_<side>`."""
    counts: Counter[str] = Counter()
    refused = False
    if lead_reason is not None and not _reason_present(lead_reason, objections):
        counts[f"{prefix}_lead_reason_ungrounded"] += 1
        refused = True
    if advisor_reason is not None and not _reason_present(advisor_reason, factors):
        counts[f"{prefix}_advisor_reason_ungrounded"] += 1
        refused = True
    if refused:
        counts[f"{prefix}_dropped_ungrounded"] += 1
        return None, counts
    grounded = SIDE_OF[(lead_reason is not None, advisor_reason is not None)]
    if grounded != side:
        counts[f"{prefix}_side_corrected"] += 1
        counts[f"{prefix}_side_{side}_to_{grounded}"] += 1
    return (lead_reason, advisor_reason, grounded), counts


def _stored_reason(value: Any) -> str | None:
    if value == "none" or (isinstance(value, str) and _CODE.fullmatch(value)):
        return value
    return None


def _not_enrolled(
    accepted: Sequence[_Accepted],
    lead: LeadState,
    deps: Deps,
    objections: set[str | None],
    factors: set[str | None],
    prompt_version: str,
    finished: datetime,
) -> tuple[dict[str, Any] | None, str | None, Counter[str]]:
    """The note to store, the call whose checks get the counts, and the counts. The newest read
    that produced a note wins (as for the story): this run's note when one call returned one that
    passed every check, grounding included; else the previous note, marked stale and grounded
    again against the rows as they now are, and removed (None) when a reason of it no longer
    grounds."""
    counts: Counter[str] = Counter()
    teller = next((acc for acc in accepted if acc.note is not None), None)
    if teller is not None:
        assert teller.note is not None
        n = teller.note
        grounded, counts = ground_not_enrolled(n.side, n.lead_reason, n.advisor_reason, objections, factors)
        if grounded is not None:
            lr, ar, side = grounded
            counts["not_enrolled_stored"] += 1
            counts[f"not_enrolled_side_{side}"] += 1
            note = {
                "side": side,
                "lead_reason": lr,
                "advisor_reason": ar,
                "reasoning": n.reasoning,
                "confidence": n.confidence,
                "as_of_call_id": teller.call.call_id,  # the call whose read wrote it, latest or not
                "as_of_call_at": teller.call.started_at.isoformat(),
                "written_at": finished.isoformat(),
                "model": deps.model,
                "prompt_version": prompt_version,
                "stale": False,
            }
            return note, teller.call.call_id, counts
        # refused: nothing of this read is stored; the previous note follows the carried rule
    target = teller.call.call_id if teller is not None else accepted[-1].call.call_id
    prev = lead.previous_not_enrolled
    if not isinstance(prev, Mapping) or not isinstance(prev.get("reasoning"), str):
        return None, target, counts
    lr0, ar0 = _stored_reason(prev.get("lead_reason")), _stored_reason(prev.get("advisor_reason"))
    given = SIDE_OF[(lr0 is not None, ar0 is not None)]
    carried, more = ground_not_enrolled(given, lr0, ar0, objections, factors, "not_enrolled_carried")
    counts.update(more)
    if carried is None:
        return None, target, counts  # its evidence is gone: the note is removed
    lr, ar, side = carried
    counts["not_enrolled_carried"] += 1
    note = {**dict(prev), "side": side, "lead_reason": lr, "advisor_reason": ar, "stale": True}
    return note, target, counts


def _reason(p: Placement) -> str:
    """A code-made sentence: how the persona was placed, never text from a call."""
    if p.anchor_kind and p.anchor_category:
        row = next((r for r in p.scores.get(p.anchor_kind, ()) if r.category == p.anchor_category), None)
        if row is not None:
            return f"{p.how}: {p.anchor_kind} {p.anchor_category}, score {row.score} from {row.calls} call(s)"
        return f"{p.how}: {p.anchor_kind} {p.anchor_category}"
    return p.how


# ------------------------------------------------------------------ the pipeline
def _check_batch(calls: Sequence[CallToAnalyse], deps: Deps) -> None:
    if not 1 <= len(calls) <= deps.prompts.batch_max:
        raise ValueError(f"a batch holds 1 to {deps.prompts.batch_max} calls, got {len(calls)}")
    ids = [c.call_id for c in calls]
    if len(set(ids)) != len(ids):
        raise ValueError("the same call appears twice in one batch")


def analyse_batch(calls: Sequence[CallToAnalyse], lead: LeadState, deps: Deps) -> PipelineResult:
    _check_batch(calls, deps)
    try:
        return _analyse(calls, lead, deps)
    except Exception as e:
        # the message could carry data; keep the type only, and do not chain the original
        raise PipelineError(f"analysis failed in the pipeline ({type(e).__name__})") from None


def _retry_or_fail(call: CallToAnalyse, reason: str, deps: Deps, *, alone: bool = False) -> CallOutcome:
    if call.attempts + 1 >= deps.max_attempts:
        return CallOutcome(call.call_id, call.transcript_id, Outcome.FAILED, reason)
    return CallOutcome(call.call_id, call.transcript_id, Outcome.RETRY, reason, retry_alone=alone)


def _gate(
    call: CallToAnalyse, lead: LeadState, deps: Deps
) -> tuple[CallOutcome | None, MaskedTranscript | None]:
    def out(o: Outcome, reason: str) -> tuple[CallOutcome, None]:
        return CallOutcome(call.call_id, call.transcript_id, o, reason), None

    raw = call.transcript_text
    if raw is None or not raw.strip():
        return out(Outcome.NO_TRANSCRIPT, "empty_transcript")
    if lead.sale_date is not None and ist_date(call.started_at) > lead.sale_date:
        return out(Outcome.NOT_ELIGIBLE, "after_sale")
    masked = deps.masker.mask(raw).masked
    if len(masked.text.strip()) < deps.min_chars:
        return out(Outcome.NOT_ELIGIBLE, "under_min_chars")
    try:
        check_sendable(masked, deps.require_ner)
    except MaskingGateError:
        if masked.leaks:
            return out(Outcome.MASKING_REFUSED, "personal_data_left")
        if deps.require_ner and not masked.ner_applied:
            return out(Outcome.MASKING_REFUSED, "name_detection_missing")
        return out(Outcome.MASKING_REFUSED, "not_issued_by_masker")
    return None, masked


def _analyse(calls: Sequence[CallToAnalyse], lead: LeadState, deps: Deps) -> PipelineResult:
    started = deps.clock()
    outcomes: dict[str, CallOutcome] = {}
    prepared: list[_Prepared] = []
    passed: dict[str, MaskedTranscript] = {}  # handed to the chat's transcript store by the caller

    # ---- 1 and 2: gate, mask, context
    for call in calls:
        outcome, masked = _gate(call, lead, deps)
        if outcome is not None:
            outcomes[call.call_id] = outcome
            continue
        assert masked is not None
        passed[call.call_id] = masked
        ctx, keymap, dropped = _context(call, lead, deps)
        minutes = None if call.duration_ms is None else call.duration_ms / 60000
        inp = CallInput(call.call_id, call.started_at, minutes, masked, ctx)
        try:
            deps.prompts.build([inp])
        except PromptError:
            outcomes[call.call_id] = CallOutcome(
                call.call_id, call.transcript_id, Outcome.FAILED, "prompt_error"
            )
            continue
        prepared.append(_Prepared(call, inp, keymap, dropped))

    # ---- 2b: call numbers and the lead digest, once for the calls that go to the model; the
    # prompt shows the digest in the latest call's block, so its dropped lines count there
    if prepared:
        prompt_calls = [p.call for p in prepared]
        rank = _numbering(lead, prompt_calls)
        digest, digest_dropped = _digest(lead, prompt_calls, rank)
        latest = max(prepared, key=lambda p: _call_key(p.call))
        latest.context_dropped += digest_dropped
        for p in prepared:
            ctx = replace(p.inp.context, call_no=rank[p.call.call_id], calls_total=len(rank), digest=digest)
            p.inp = replace(p.inp, context=ctx)

    run: RunResult | None = None
    accepted: list[_Accepted] = []
    prompt_version = ""
    unexpected = 0

    # ---- 3 and 4: model run and validation
    if prepared:
        try:
            prompt = deps.prompts.build([p.inp for p in prepared])
        except PromptError:
            prompt = None
            for p in prepared:
                outcomes[p.call.call_id] = _retry_or_fail(p.call, "batch_prompt_error", deps, alone=True)
        if prompt is not None:
            prompt_version = prompt.version
            run = deps.runner.run(prompt.text)
            if run.should_pause:
                for p in prepared:
                    outcomes[p.call.call_id] = CallOutcome(
                        p.call.call_id, p.call.transcript_id, Outcome.PAUSE, f"model_{run.status.value}"
                    )
            elif run.status is not RunStatus.OK:
                for p in prepared:
                    outcomes[p.call.call_id] = _retry_or_fail(p.call, f"model_{run.reason}", deps)
            else:
                batch = validate_answer(run.text, prompt, deps.taxonomy, deps.rules.personas, deps.terms)
                unexpected = batch.unexpected_sections
                for p in prepared:
                    r = batch.results[p.call.call_id]
                    if isinstance(r, CallAnalysis):
                        accepted.append(_accept(p, r, lead, deps))
                        outcomes[p.call.call_id] = CallOutcome(
                            p.call.call_id, p.call.transcript_id, Outcome.READY, "ok"
                        )
                    else:
                        outcomes[p.call.call_id] = _retry_or_fail(p.call, "answer_rejected", deps, alone=True)
                if accepted:
                    deps.runner.record_job_success()

    finished = deps.clock()
    ordered = tuple(outcomes[c.call_id] for c in calls)
    states = tuple(
        CallStateRow(o.call_id, o.analysis_state, finished) for o in ordered if o.analysis_state is not None
    )
    summary = None
    if run is not None:
        summary = RunSummary(run.status.value, run.reason, run.attempts, run.seconds, dict(run.usage))
    pause = run.status.value if run is not None and run.should_pause else None

    if not accepted:
        _log(lead, ordered, summary)
        return PipelineResult(
            lead.lead_id, ordered, WriteSet(lead.lead_id, call_states=states), pause, summary, False, passed
        )

    prepared_by_id = {p.call.call_id: p for p in prepared}
    ws, changed = _rows(
        accepted, prepared_by_id, lead, deps, prompt_version, started, finished, run, unexpected, states
    )
    _log(lead, ordered, summary)
    return PipelineResult(lead.lead_id, ordered, ws, pause, summary, changed, passed)


def _rows(
    accepted: list[_Accepted],
    prepared: dict[str, _Prepared],
    lead: LeadState,
    deps: Deps,
    prompt_version: str,
    started: datetime,
    finished: datetime,
    run: RunResult | None,
    unexpected: int,
    states: tuple[CallStateRow, ...],
) -> tuple[WriteSet, bool]:
    accepted.sort(key=lambda acc: _call_key(acc.call))
    new_ids = {acc.call.call_id for acc in accepted}

    # ---- 6: persona over all of the lead's items (a re-read call's old items are replaced)
    kept = [it for it in lead.items if it.call_id not in new_ids]
    new_items = [it for acc in accepted for it in acc.items]
    all_items = kept + new_items
    # advisor factors are replaced the same way, and are never items: the rule below never sees them
    new_factors = [f for acc in accepted for f in acc.factors]
    all_factors = [f for f in lead.advisor_factors if f.call_id not in new_ids] + new_factors
    # a gap the model assessed is its judgement, not the lead's words: the rule never sees it
    persona_items = [
        Item(lead.lead_id, it.call_id, it.call_started_at, it.kind, it.category, it.is_primary, it.source)
        for it in all_items
        if it.source != AI_ASSESSED
    ]
    # a stored hint the current rules no longer know is ignored rather than failing the lead
    known_hints = (*deps.rules.personas, HINT_NONE)
    signals = [
        CallSignal(
            c.call_id,
            c.started_at,
            c.logistics_only,
            c.persona_hint if c.persona_hint in known_hints else None,
        )
        for c in lead.prior_calls
        if c.call_id not in new_ids
    ]
    signals += [acc.analysis.call_signal(acc.call.started_at) for acc in accepted]
    placement = assign_persona(
        persona_items,
        deps.rules,
        method=PERSONA_RULE_METHOD,
        lead_id=lead.lead_id,
        laid_off=lead.laid_off,
        calls=signals,
        options=RuleOptions(),
    )
    before, after = lead.persona_code, placement.persona_code
    changed = before is not None and before != after
    placement_record = placement.to_record()
    reason = _reason(placement)

    # every analysed call of the lead, ordered by start time
    starts: dict[str, datetime] = {}
    for c in lead.prior_calls:
        starts[c.call_id] = c.started_at
    for it in all_items:
        starts.setdefault(it.call_id, it.call_started_at)
    for acc in accepted:
        starts[acc.call.call_id] = acc.call.started_at
    source_calls = tuple(sorted(starts, key=lambda cid: (starts[cid], cid)))
    rank = {cid: i + 1 for i, cid in enumerate(source_calls)}

    # ---- 8: why the lead has not enrolled, grounded in the items as they are after this run
    objection_codes = {it.category for it in all_items if it.kind == "objection" and it.source == "stated"}
    factor_codes = {f.category for f in all_factors}
    not_enrolled, note_call, note_counts = _not_enrolled(
        accepted, lead, deps, objection_codes, factor_codes, prompt_version, finished
    )

    # ---- 5: rows of each accepted call
    call_rows: list[CallAnalysisRow] = []
    promise_rows: list[PromiseRow] = []
    exchanges: list[ObjectionExchangeRow] = []
    resolutions: dict[str, PromiseResolution] = {}
    usage = dict(run.usage) if run is not None else {}
    for acc in accepted:
        counts = Counter(acc.counts)
        if acc.call.call_id == note_call:
            counts.update(note_counts)
        for it, x in acc.objections:
            if it.category is None:
                counts["exchange_without_theme"] += 1
                continue
            if it.source != "stated":
                # an exchange records the lead's objection; the advisor's own words are not one
                counts["exchange_advisor_turn"] += 1
                continue
            exchanges.append(
                ObjectionExchangeRow(
                    exchange_id=it.item_id,
                    lead_id=lead.lead_id,
                    call_id=acc.call.call_id,
                    persona_code=after,
                    objection_theme=it.category,
                    lead_quote=it.quote,
                    advisor_reply_summary=None,
                    advisor_turn=x.advisor_turn,
                    outcome=x.outcome,
                    approach_code=None,
                    # calls after the sale date are not analysed (gate), so every exchange
                    # written here was raised before any sale
                    before_sale=True,
                    lead_enrolled=None,
                )
            )
        promise_rows.extend(acc.promises)
        for u in acc.analysis.promise_updates:
            if u.status not in ("delivered", "replaced"):
                continue
            stored = prepared[acc.call.call_id].keymap.get(u.key)
            if stored is None or stored in resolutions:
                continue  # earliest resolving call wins (calls are in start order)
            resolutions[stored] = PromiseResolution(
                lead.lead_id,
                stored,
                "kept_in_call" if u.status == "delivered" else "superseded",
                acc.call.call_id,
            )
        checks: dict[str, Any] = dict(acc.analysis.checks)
        checks.update({k: v for k, v in sorted(counts.items()) if v})
        checks["quote_pass_rate"] = acc.analysis.quote_pass_rate
        checks["context_dropped"] = prepared[acc.call.call_id].context_dropped
        checks["unexpected_sections"] = unexpected
        call_rows.append(
            CallAnalysisRow(
                call_id=acc.call.call_id,
                version=acc.call.analysis_version,
                lead_id=lead.lead_id,
                card=_call_card(acc),
                persona_before=before,
                persona_after=after,
                model=deps.model,
                prompt_version=prompt_version,
                rules_version=deps.rules.version,
                transcript_source=TRANSCRIPT_SOURCE,
                timings={
                    "transcript_seen_at": _iso(acc.call.transcript_seen_at),
                    "analysis_started_at": started.isoformat(),
                    "analysis_finished_at": finished.isoformat(),
                    "model_seconds": run.seconds if run is not None else None,
                    "model_attempts": run.attempts if run is not None else None,
                    "batch_size": len(prepared),
                    "usage": usage,
                },
                checks=checks,
            )
        )

    # ---- 7: lead card and persona rows
    summaries = [
        CallSummary(c.call_id, c.started_at, c.summary) for c in lead.prior_calls if c.call_id not in new_ids
    ]
    summaries += [
        CallSummary(acc.call.call_id, acc.call.started_at, acc.analysis.summary) for acc in accepted
    ]
    pays = [
        PayQuote(c.call_id, c.started_at, q)
        for c in lead.prior_calls
        if c.call_id not in new_ids
        for q in c.pay_quotes
    ]
    pays += [PayQuote(acc.call.call_id, acc.call.started_at, q) for acc in accepted for q in acc.pay_quotes]
    # the story is display only: it is read here, for the card, and nowhere else
    story = None
    teller = next((acc for acc in accepted if acc.story is not None), None)
    if teller is not None:
        assert teller.story is not None
        story = {
            "text": teller.story.text,
            "what_changed": teller.story.what_changed,
            "as_of_call_id": teller.call.call_id,  # the call whose read wrote it, latest or not
            "as_of_call_at": teller.call.started_at.isoformat(),
            "calls_covered": len(source_calls),
            "model": deps.model,
            "stale": False,
        }
    card = build_lead_card(all_items, summaries, pays, lead.previous_card, story)

    insight_placement = {
        "persona_code": placement.persona_code,
        "persona_suggested": placement.persona_suggested,
        "how": placement.how,
        "anchor": placement_record["anchor"],
        "reason": reason,
    }
    persona_row = LeadPersonaRow(
        lead_id=lead.lead_id,
        persona_code=after,
        persona_suggested=placement.persona_suggested,
        placement={**placement_record, "reason": reason},
        qualified_at=lead.qualified_at,
        method=deps.item_method,
        rules_version=deps.rules.version,
        changed_at=finished if (before is None or changed) else _changed_at(lead),
    )
    insight_row = LeadInsightRow(
        lead_id=lead.lead_id,
        card=card,
        placement=insight_placement,
        model=deps.model,
        prompt_version=prompt_version,
        taxonomy_version=deps.taxonomy.version,
        rules_version=deps.rules.version,
        source_calls=source_calls,
        analysed_through=max(starts.values()),
        analysed_at=finished,
        not_enrolled=not_enrolled,
    )
    events: tuple[ActivityEventRow, ...] = ()
    if changed:
        latest = accepted[-1].call.call_id
        events = (
            ActivityEventRow(
                source=EVENT_SOURCE,
                source_id=f"persona_change:{latest}",
                lead_id=lead.lead_id,
                occurred_at=finished,
                kind=EVENT_KIND_PERSONA_CHANGE,
                title=f"Persona changed from {before} to {after} after call {rank[latest]}",
                detail={
                    "from": before,
                    "to": after,
                    "call_id": latest,
                    "call_no": rank[latest],
                    "how": placement.how,
                    "anchor": placement_record["anchor"],
                },
            ),
        )

    ws = WriteSet(
        lead_id=lead.lead_id,
        replace_call_ids=tuple(acc.call.call_id for acc in accepted),
        call_analysis=tuple(call_rows),
        lead_items=tuple(sorted(new_items, key=lambda it: it.item_id)),
        promises=tuple(promise_rows),
        promise_resolutions=tuple(resolutions[k] for k in sorted(resolutions)),
        objection_exchanges=tuple(exchanges),
        advisor_factors=tuple(sorted(new_factors, key=lambda f: f.factor_id)),
        lead_persona=persona_row,
        lead_insight=insight_row,
        activity_events=events,
        call_states=states,
    )
    return ws, changed


def _changed_at(lead: LeadState) -> datetime:
    assert lead.persona_changed_at is not None  # LeadState guarantees it with a persona
    return lead.persona_changed_at


def _log(lead: LeadState, outcomes: Iterable[CallOutcome], run: RunSummary | None) -> None:
    tally = Counter(o.outcome.value for o in outcomes)
    log.info(
        "analysis lead=%s outcomes=%s model=%s",
        ref("lead", lead.lead_id),
        ",".join(f"{k}:{v}" for k, v in sorted(tally.items())),
        "none" if run is None else f"{run.status}/{run.reason}",
    )
