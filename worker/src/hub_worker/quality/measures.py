"""The gate's measures that code can compute, on plain data (the baseline snapshot and the lead
files of the run folder). Every function is pure; each returns its count with its value.

Definitions (written for this code, see the runbook for what each one decides):
- persona agreement: among leads read with at least one analysed call, the share whose persona
  after the last call equals the stored one. "Counted" leads are those whose stored placement is
  a persona (not a group). Leads with no analysed call are left out and counted.
- objections per call: for every call analysed in the arm, the set of objection categories the
  lead stated (coded, the lead's own words) on that call, against the stored items of the same
  call. Recall = matched / stored, precision = matched / found, summed over all calls (a call
  with none on either side adds nothing).
- outcome label: for each matched (call, category), the outcome of the earliest item of that
  category on that call (by minute, then item id) on each side; agreement over the pairs where
  both sides carry a label.
- quote pass: quotes that passed the verbatim check / quotes checked, over analysed calls.
- skill gaps the model assessed (`ai_assessed`, prompt v6.1): reported on their own line, never
  compared with the stored read (which never had them, so they are not disagreements): the gaps
  kept, the share of the arm's lead-side gaps they make up, and the ones code dropped by reason.
- advisor factors and the note on why a lead has not enrolled (prompt v6.2): reported on their
  own lines, never compared with the stored read (which never had them): factors kept, by code
  and by quote speaker, and the ones code dropped by reason; notes written, by side and by each
  reason code, the notes code refused (a reason unknown or without evidence) and the sides code
  corrected. Neither ever enters
  the objection or persona measures (they read items only).
- batches against single calls: on the calls analysed in both the batch run and arm A, the quote
  pass rate and the objection recall of each, and the quotes the batch run kept under a call
  whose masked text does not hold them (wrong call; must be none).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from hub_worker.extraction.transcript import Transcript
from hub_worker.persona import PERSONA_CODE_RE

AT_LEAST = "at_least"
UNDER = "under"
WITHIN = "within"
REPORT = "report"


def rate(num: int, den: int) -> float | None:
    return None if den == 0 else num / den


@dataclass
class Measure:
    key: str
    label: str
    n: int
    value: float | None
    mark: float | None = None
    rule: str = REPORT
    if_fails: str = ""
    by: str = "code"  # code | hand
    detail: dict[str, Any] = field(default_factory=dict)

    @property
    def result(self) -> str:
        if self.rule == REPORT:
            return "reported"
        if self.value is None or self.mark is None:
            return "not measured"
        if self.rule == AT_LEAST:
            ok = self.value >= self.mark
        elif self.rule == UNDER:
            ok = self.value < self.mark
        else:  # WITHIN: value is an absolute difference
            ok = abs(self.value) <= self.mark
        return "pass" if ok else "fail"

    def record(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "label": self.label,
            "by": self.by,
            "n": self.n,
            "value": self.value,
            "mark": self.mark,
            "rule": self.rule,
            "result": self.result,
            "if_fails": self.if_fails,
            "detail": self.detail,
        }


def counted(code: str | None) -> bool:
    return isinstance(code, str) and PERSONA_CODE_RE.fullmatch(code) is not None


# ------------------------------------------------------------------ personas
@dataclass(frozen=True)
class PersonaPair:
    lead_id: str
    stored: str | None
    new: str | None


def final_code(record: Mapping[str, Any]) -> str | None:
    """The persona after the lead's last analysed call, or None when no call was analysed."""
    if not record.get("ready_calls"):
        return None
    final = record.get("final") or {}
    code = final.get("persona_code")
    return code if isinstance(code, str) else None


def persona_pairs(
    records: Iterable[Mapping[str, Any]], stored: Mapping[str, str | None]
) -> tuple[list[PersonaPair], list[str]]:
    """(pairs of read leads, ids of leads with no analysed call)."""
    pairs, unread = [], []
    for r in records:
        new = final_code(r)
        if new is None:
            unread.append(r["lead_id"])
            continue
        pairs.append(PersonaPair(r["lead_id"], stored.get(r["lead_id"]), new))
    pairs.sort(key=lambda p: p.lead_id)
    return pairs, sorted(unread)


@dataclass(frozen=True)
class Agreement:
    n: int
    agree: int
    changed: tuple[PersonaPair, ...]

    @property
    def value(self) -> float | None:
        return rate(self.agree, self.n)


def agreement(pairs: Sequence[PersonaPair]) -> Agreement:
    changed = tuple(p for p in pairs if p.stored != p.new)
    return Agreement(len(pairs), len(pairs) - len(changed), changed)


def changed_list(a: Agreement) -> list[dict[str, Any]]:
    return [{"lead_id": p.lead_id, "from": p.stored, "to": p.new} for p in a.changed]


# ------------------------------------------------------------------ objections
def _earliest_outcomes(items: Iterable[Mapping[str, Any]]) -> dict[str, str | None]:
    """category -> outcome of its earliest item (minute, then item id); stated, coded objections."""
    best: dict[str, tuple[tuple[bool, float, str], str | None]] = {}
    for it in items:
        if it.get("kind") != "objection" or it.get("source") != "stated" or not it.get("category"):
            continue
        minute = it.get("minute")
        key = (minute is None, float(minute) if minute is not None else 0.0, str(it.get("item_id")))
        cat = str(it["category"])
        if cat not in best or key < best[cat][0]:
            best[cat] = (key, _outcome(it))
    return {cat: v[1] for cat, v in best.items()}


def _outcome(item: Mapping[str, Any]) -> str | None:
    value = item.get("outcome") if "outcome" in item else (item.get("detail") or {}).get("outcome")
    return value if isinstance(value, str) and value else None


def stored_objections(baseline_items: Iterable[Mapping[str, Any]]) -> dict[str, dict[str, str | None]]:
    """call id -> {category: outcome} of the stored read."""
    by_call: dict[str, list[Mapping[str, Any]]] = {}
    for it in baseline_items:
        if it.get("call_id"):
            by_call.setdefault(str(it["call_id"]), []).append(it)
    return {cid: _earliest_outcomes(items) for cid, items in by_call.items()}


def ready_calls(record: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return [c for c in record.get("calls", []) if c.get("outcome") == "ready"]


@dataclass
class ObjectionCounts:
    calls: int = 0
    stored: int = 0
    found: int = 0
    matched: int = 0
    labelled_pairs: int = 0
    labels_agree: int = 0

    @property
    def recall(self) -> float | None:
        return rate(self.matched, self.stored)

    @property
    def precision(self) -> float | None:
        return rate(self.matched, self.found)

    @property
    def outcome_agreement(self) -> float | None:
        return rate(self.labels_agree, self.labelled_pairs)


def objection_counts(
    records: Iterable[Mapping[str, Any]],
    baseline: Mapping[str, Mapping[str, Any]],
    only_calls: set[str] | None = None,
) -> ObjectionCounts:
    out = ObjectionCounts()
    for r in records:
        stored = stored_objections(baseline.get(r["lead_id"], {}).get("items", []))
        for call in ready_calls(r):
            cid = call["call_id"]
            if only_calls is not None and cid not in only_calls:
                continue
            s = stored.get(cid, {})
            n = _earliest_outcomes(call.get("items", []))
            out.calls += 1
            out.stored += len(s)
            out.found += len(n)
            both = set(s) & set(n)
            out.matched += len(both)
            for cat in both:
                if s[cat] is not None and n[cat] is not None:
                    out.labelled_pairs += 1
                    out.labels_agree += s[cat] == n[cat]
    return out


# ------------------------------------------------------------------ quotes
@dataclass
class QuoteCounts:
    calls: int = 0
    checked: int = 0
    passed: int = 0

    @property
    def value(self) -> float | None:
        return rate(self.passed, self.checked)


def quote_counts(records: Iterable[Mapping[str, Any]], only_calls: set[str] | None = None) -> QuoteCounts:
    out = QuoteCounts()
    for r in records:
        for call in ready_calls(r):
            if only_calls is not None and call["call_id"] not in only_calls:
                continue
            checks = call.get("checks") or {}
            out.calls += 1
            out.checked += int(checks.get("quotes_checked", 0) or 0)
            out.passed += int(checks.get("quotes_passed", 0) or 0)
    return out


# ------------------------------------------------------------------ skill gaps the model assessed
AI_ASSESSED = "ai_assessed"
_ASSESSED_DROPS = ("gap_ai_dropped_medium", "gap_ai_dropped_not_one_line", "gap_ai_dropped_advisor_line")


@dataclass
class AssessedGaps:
    calls: int = 0
    kept: int = 0  # ai_assessed gap items written
    lead_side: int = 0  # gap items on the lead's side: said by the lead (stated) or ai_assessed
    calls_with_one: int = 0
    dropped: dict[str, int] = field(default_factory=dict)

    @property
    def share(self) -> float | None:
        """The share of the lead-side gaps that the model assessed rather than the lead said."""
        return rate(self.kept, self.lead_side)


def assessed_gaps(records: Iterable[Mapping[str, Any]]) -> AssessedGaps:
    """Skill gaps the model assessed, over the analysed calls of an arm. The stored read never had
    this source, so nothing here is set against it."""
    out = AssessedGaps(dropped=dict.fromkeys(_ASSESSED_DROPS, 0))
    for r in records:
        for call in ready_calls(r):
            out.calls += 1
            gaps = [it for it in call.get("items", []) if it.get("kind") == "gap"]
            mine = [it for it in gaps if it.get("source") == AI_ASSESSED]
            out.kept += len(mine)
            out.lead_side += len(mine) + sum(
                1
                for it in gaps
                if it.get("source") == "stated"
                and (it.get("detail") or {}).get("gap_source", "self_stated") == "self_stated"
            )
            out.calls_with_one += bool(mine)
            checks = call.get("checks") or {}
            for key in _ASSESSED_DROPS:
                out.dropped[key] += int(checks.get(key, 0) or 0)
    return out


# ------------------------------------------------------------------ advisor factors and notes
NONE_CODE = "none"
_FACTOR_DROPS = (
    "advisor_factor_dropped_quote",
    "advisor_factor_dropped_not_one_line",
    "advisor_factor_dropped_speaker",
    "advisor_factor_dropped_over_cap",
)
_NOTE_DROPS = (
    "not_enrolled_missing",
    "not_enrolled_dropped_not_requested",
    "not_enrolled_dropped_shape",
    "not_enrolled_dropped_length",
    "not_enrolled_dropped_facts",
    "not_enrolled_dropped_masking",
    "not_enrolled_dropped_unsafe_text",
    "not_enrolled_dropped_unknown_reason",
    "not_enrolled_dropped_ungrounded",
    "not_enrolled_carried_dropped_ungrounded",
)
_NOTE_CORRECTIONS = (
    "not_enrolled_lead_reason_unknown",
    "not_enrolled_advisor_reason_unknown",
    "not_enrolled_lead_reason_ungrounded",
    "not_enrolled_advisor_reason_ungrounded",
    "not_enrolled_side_corrected",
)


@dataclass
class AdvisorFactors:
    calls: int = 0
    kept: int = 0
    calls_with_one: int = 0
    by_code: dict[str, int] = field(default_factory=dict)  # "none" for uncoded ones
    by_speaker: dict[str, int] = field(default_factory=dict)  # advisor | lead
    dropped: dict[str, int] = field(default_factory=dict)

    @property
    def per_call(self) -> float | None:
        return rate(self.kept, self.calls)


def advisor_factors(records: Iterable[Mapping[str, Any]]) -> AdvisorFactors:
    """Advisor factors over the analysed calls of an arm. The stored read never had them, so
    nothing here is set against it."""
    out = AdvisorFactors(dropped=dict.fromkeys(_FACTOR_DROPS, 0))
    codes: Counter[str] = Counter()
    speakers: Counter[str] = Counter()
    for r in records:
        for call in ready_calls(r):
            out.calls += 1
            mine = list(call.get("advisor_factors") or [])
            out.kept += len(mine)
            out.calls_with_one += bool(mine)
            codes.update(str(f.get("category") or NONE_CODE) for f in mine)
            speakers.update(str(f.get("quote_speaker")) for f in mine)
            checks = call.get("checks") or {}
            for key in _FACTOR_DROPS:
                out.dropped[key] += int(checks.get(key, 0) or 0)
    out.by_code = dict(sorted(codes.items()))
    out.by_speaker = dict(sorted(speakers.items()))
    return out


@dataclass
class NotEnrolledNotes:
    leads: int = 0  # leads with at least one analysed call
    written: int = 0  # notes a read wrote (one per call that wrote one)
    leads_with_one: int = 0  # leads whose final state holds a note
    by_side: dict[str, int] = field(default_factory=dict)  # of the leads' final notes
    by_lead_reason: dict[str, int] = field(default_factory=dict)
    by_advisor_reason: dict[str, int] = field(default_factory=dict)
    by_confidence: dict[str, int] = field(default_factory=dict)
    dropped: dict[str, int] = field(default_factory=dict)
    corrected: dict[str, int] = field(default_factory=dict)

    @property
    def share(self) -> float | None:
        return rate(self.leads_with_one, self.leads)


def not_enrolled_notes(records: Iterable[Mapping[str, Any]]) -> NotEnrolledNotes:
    """The notes on why a lead has not enrolled, over the leads of an arm: counts by side and by
    reason code of each lead's final note, and the drops and corrections code made on the way.
    The stored read never had a note, so nothing here is set against it."""
    out = NotEnrolledNotes(
        dropped=dict.fromkeys(_NOTE_DROPS, 0), corrected=dict.fromkeys(_NOTE_CORRECTIONS, 0)
    )
    sides: Counter[str] = Counter()
    lead_reasons: Counter[str] = Counter()
    advisor_reasons: Counter[str] = Counter()
    confidences: Counter[str] = Counter()
    for r in records:
        calls = ready_calls(r)
        if not calls:
            continue
        out.leads += 1
        for call in calls:
            out.written += bool(call.get("not_enrolled"))
            checks = call.get("checks") or {}
            for key in _NOTE_DROPS:
                out.dropped[key] += int(checks.get(key, 0) or 0)
            for key in _NOTE_CORRECTIONS:
                out.corrected[key] += int(checks.get(key, 0) or 0)
        note = r.get("not_enrolled")
        if isinstance(note, Mapping):
            out.leads_with_one += 1
            sides[str(note.get("side"))] += 1
            if note.get("lead_reason") is not None:
                lead_reasons[str(note["lead_reason"])] += 1
            if note.get("advisor_reason") is not None:
                advisor_reasons[str(note["advisor_reason"])] += 1
            confidences[str(note.get("confidence"))] += 1
    out.by_side = dict(sorted(sides.items()))
    out.by_lead_reason = dict(sorted(lead_reasons.items()))
    out.by_advisor_reason = dict(sorted(advisor_reasons.items()))
    out.by_confidence = dict(sorted(confidences.items()))
    return out


# ------------------------------------------------------------------ batches
def _quotes_of(call: Mapping[str, Any]) -> list[str]:
    quotes = [str(it.get("quote") or "") for it in call.get("items", [])]
    quotes += [str(p.get("quote") or "") for p in call.get("promises", [])]
    return [q for q in quotes if q.strip()]


@dataclass
class WrongCall:
    quotes: int = 0  # quotes kept by the batch run
    not_in_own_call: int = 0  # kept under a call whose masked text does not hold them
    also_in_other_call: int = 0  # also verbatim in another call of the same batch (ambiguous)
    unchecked_calls: int = 0  # calls without stored masked text


def wrong_call(records: Iterable[Mapping[str, Any]]) -> WrongCall:
    out = WrongCall()
    for r in records:
        texts = {c["call_id"]: c.get("masked_text") for c in r.get("calls", [])}
        parsed = {cid: Transcript.parse(t) for cid, t in texts.items() if t}
        for call in ready_calls(r):
            own = parsed.get(call["call_id"])
            if own is None:
                out.unchecked_calls += 1
                continue
            others = [parsed[c] for c in call.get("batch", []) if c != call["call_id"] and c in parsed]
            for q in _quotes_of(call):
                out.quotes += 1
                if not own.contains(q):
                    out.not_in_own_call += 1
                elif any(t.contains(q) for t in others):
                    out.also_in_other_call += 1
    return out


def common_ready_calls(a: Iterable[Mapping[str, Any]], b: Iterable[Mapping[str, Any]]) -> set[str]:
    ids_a = {c["call_id"] for r in a for c in ready_calls(r)}
    ids_b = {c["call_id"] for r in b for c in ready_calls(r)}
    return ids_a & ids_b


# ------------------------------------------------------------------ coverage
def coverage(records: Sequence[Mapping[str, Any]], sampled: int) -> dict[str, Any]:
    outcomes: Counter[str] = Counter()
    reasons: Counter[str] = Counter()
    tokens: Counter[str] = Counter()
    model_runs = 0
    for r in records:
        for c in r.get("calls", []):
            outcomes[c.get("outcome", "?")] += 1
            if c.get("outcome") != "ready":
                reasons[f"{c.get('outcome')}:{c.get('reason')}"] += 1
        tokens.update({k: int(v or 0) for k, v in (r.get("tokens") or {}).items()})
        model_runs += len(r.get("runs", []))
    return {
        "leads_sampled": sampled,
        "leads_with_results": len(records),
        "leads_without_an_analysed_call": sum(1 for r in records if not r.get("ready_calls")),
        "calls_by_outcome": dict(sorted(outcomes.items())),
        "calls_not_analysed_by_reason": dict(sorted(reasons.items())),
        "model_runs": model_runs,
        "tokens": dict(sorted(tokens.items())),
    }
