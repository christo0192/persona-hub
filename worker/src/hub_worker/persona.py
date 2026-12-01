"""Persona assignment per lead, across all of the lead's calls (design 7.7).

Two forms of the anchor rule:

`approved_lead` is the approved whole-lead rule, ported faithfully: each pain or motivation item
scores 1, or 2 when it is the item the read named primary; categories are ordered by "covered by
a persona rule", then score, then the earliest call number they appear on, and finally by the
order in which the categories first appear in the item list (the approved code relied on that
last, implicit tie-break; it makes the result depend on item order, which is why R-call exists).

`r_call` is the per-call form proposed in design 7.7 as R-call:
  1. the lead's item set is every item of every analysed call; calls are ordered by start time
     (never by analysis order);
  2. score of a category = the number of distinct calls on which the lead stated it, plus 1 if it
     is the lead's primary;
  3. the lead's primary = the primary named by the earliest call (by start time) whose read
     names one;
  4. order: covered by a persona rule, then score (high first), then earliest call start, then
     category code;
  5. persona = place(anchor, motivations), the approved placement, unchanged.
R-call is a pure function of the set of items: input order never matters.

After the anchor pick both forms share the approved fall-through (pipeline 37 and 41):
pain anchor; else a motivation some rule covers; else the lead-form "laid off" flag; then the
steps that depend on owner decision O3, all off by default (option a, the gate's default):
lead-confirmed advisor summaries (option c), and the logistics-only rule. A lead with no anchor
gets the best-fit hint of its latest call, which only ever makes it Provisional (not counted).

The category-to-persona tables are real content and are loaded from `persona_rules.json`.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from hub_worker.private_content import PERSONA_RULES, PrivateContentError, PrivateDir, require_keys

KINDS = ("pain", "motivation", "gap", "outcome", "objection", "question")
# Whose words an item rests on. Personas come only from what the lead says: "stated" items (the
# lead's own words) are scored; "confirmed_summary" items only under their own option (O3, off);
# "advisor_turn" items (the quote lies in an advisor's turn) are never scored.
SOURCES = ("stated", "confirmed_summary", "advisor_turn")
# what private.lead_persona.persona_code and persona_suggested accept for a persona
PERSONA_CODE_RE = re.compile(r"P[0-9]{2}")

# Group codes for leads that are not counted in a persona (the prototype's codes, plus INSUF).
PROV = "PROV"  # best fit, shown as Provisional; persona_suggested holds the suggestion
NCP = "NCP"  # no clear persona (best-fit read found none)
LOG = "LOG"  # logistics-only calls
NMP = "NMP"  # a pain anchor that no persona rule covers
INSUF = "INSUF"  # no anchor and no best-fit hint yet
GROUP_CODES = (PROV, NCP, LOG, NMP, INSUF)
HINT_NONE = "NONE"

METHODS = ("approved_lead", "r_call")


@dataclass(frozen=True)
class Item:
    """One item from one analysed call. Only pain and motivation items anchor a persona; the
    other kinds matter for the logistics-only rule."""

    lead_id: str
    call_id: str
    call_started_at: datetime
    kind: str
    category: str | None
    is_primary: bool = False
    source: str = "stated"

    def __post_init__(self) -> None:
        if self.kind not in KINDS:
            raise ValueError(f"unknown item kind {self.kind!r}")
        if self.source not in SOURCES:
            raise ValueError(f"unknown item source {self.source!r}")
        if self.source == "confirmed_summary" and self.kind not in ("pain", "motivation"):
            raise ValueError("only pain and motivation items can come from a confirmed summary")
        if self.call_started_at.tzinfo is None:
            raise ValueError("call_started_at must carry its UTC offset")

    @property
    def coded(self) -> bool:
        return self.category not in (None, "", "none")


@dataclass(frozen=True)
class CallSignal:
    """Per-call flags from the extraction that the fall-through steps use."""

    call_id: str
    call_started_at: datetime
    logistics_only: bool = False
    persona_hint: str | None = None  # a persona code or "NONE"


@dataclass(frozen=True)
class RuleOptions:
    """Steps that wait for owner decision O3. Both off = option a, the pre-launch gate default."""

    confirmed_summaries: bool = False
    logistics_rule: bool = False


@dataclass(frozen=True)
class PainByMotivation:
    by_motivation: Mapping[str, str]
    default: str | None


@dataclass(frozen=True)
class PersonaRules:
    version: str
    personas: tuple[str, ...]
    pain_rules: Mapping[str, str]
    pain_by_motivation: Mapping[str, PainByMotivation]
    motivation_rules: Mapping[str, str]
    form_laid_off_category: str

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PersonaRules:
        require_keys(
            PERSONA_RULES,
            data,
            (
                "rules_version",
                "personas",
                "pain_rules",
                "pain_by_motivation",
                "motivation_rules",
                "form_laid_off_category",
            ),
        )
        codes = [p.get("code") for p in data["personas"]]
        if len(set(codes)) != len(codes) or not all(isinstance(c, str) and c for c in codes):
            raise PrivateContentError(f"{PERSONA_RULES}: persona codes must be unique non-empty strings")
        bad = [c for c in codes if c in (*GROUP_CODES, HINT_NONE)]
        if bad:
            raise PrivateContentError(f"{PERSONA_RULES}: persona codes clash with group codes: {bad}")
        unstorable = [c for c in codes if not PERSONA_CODE_RE.fullmatch(c)]
        if unstorable:
            raise PrivateContentError(
                f"{PERSONA_RULES}: persona codes must look like P01 (the database stores only that form): "
                f"{unstorable}"
            )
        known = set(codes)

        def target(where: str, value: object) -> str:
            if value not in known:
                raise PrivateContentError(f"{PERSONA_RULES}: {where} points at unknown persona {value!r}")
            return str(value)

        pain = {str(k): target(f"pain_rules[{k}]", v) for k, v in data["pain_rules"].items()}
        mot = {str(k): target(f"motivation_rules[{k}]", v) for k, v in data["motivation_rules"].items()}
        pbm: dict[str, PainByMotivation] = {}
        for k, v in data["pain_by_motivation"].items():
            if k in pain:
                raise PrivateContentError(
                    f"{PERSONA_RULES}: {k} is in both pain_rules and pain_by_motivation"
                )
            by = {str(m): target(f"pain_by_motivation[{k}][{m}]", p) for m, p in v["by_motivation"].items()}
            default = v.get("default")
            pbm[str(k)] = PainByMotivation(by, None if default is None else target(f"{k} default", default))
        form = data["form_laid_off_category"]
        if form not in pain and form not in pbm:
            raise PrivateContentError(f"{PERSONA_RULES}: form_laid_off_category {form!r} has no pain rule")
        return cls(str(data["rules_version"]), tuple(codes), pain, pbm, mot, str(form))

    @classmethod
    def load(cls, private_dir: Path) -> PersonaRules:
        return cls.from_dict(PrivateDir(private_dir).json(PERSONA_RULES))

    def pain_covered(self, category: str) -> bool:
        return category in self.pain_rules or category in self.pain_by_motivation

    def motivation_covered(self, category: str) -> bool:
        return category in self.motivation_rules

    def place(self, kind: str, category: str, motivations: Iterable[str]) -> str | None:
        """The approved placement (pipeline 23 `place`). Motivations are tried in code order."""
        if kind == "pain":
            if category in self.pain_rules:
                return self.pain_rules[category]
            if category in self.pain_by_motivation:
                rule = self.pain_by_motivation[category]
                for m in sorted(set(motivations)):
                    if m in rule.by_motivation:
                        return rule.by_motivation[m]
                return rule.default
            return None
        if kind == "motivation":
            return self.motivation_rules.get(category)
        return None


@dataclass(frozen=True)
class ScoreRow:
    category: str
    score: int
    calls: int
    primary: bool
    first: str  # earliest call: ISO start time (r_call) or call number (approved_lead)
    covered: bool

    def to_record(self) -> dict[str, Any]:
        return {
            "category": self.category,
            "score": self.score,
            "calls": self.calls,
            "primary": self.primary,
            "first": self.first,
            "covered": self.covered,
        }


@dataclass(frozen=True)
class Placement:
    lead_id: str
    persona_code: str
    persona_suggested: str | None
    how: str
    anchor_kind: str | None
    anchor_category: str | None
    anchor_call_id: str | None
    motivations: tuple[str, ...]
    scores: Mapping[str, tuple[ScoreRow, ...]]
    method: str
    rules_version: str
    options: RuleOptions = field(default_factory=RuleOptions)

    @property
    def counted(self) -> bool:
        """True when the lead counts in a persona (not a group)."""
        return self.persona_code not in GROUP_CODES

    def to_record(self) -> dict[str, Any]:
        """The `placement` jsonb: anchor, how, score table."""
        return {
            "method": self.method,
            "rules_version": self.rules_version,
            "persona_code": self.persona_code,
            "persona_suggested": self.persona_suggested,
            "how": self.how,
            "anchor": None
            if self.anchor_kind is None
            else {"kind": self.anchor_kind, "category": self.anchor_category, "call_id": self.anchor_call_id},
            "motivations": list(self.motivations),
            "scores": {k: [r.to_record() for r in rows] for k, rows in self.scores.items()},
            "options": {
                "confirmed_summaries": self.options.confirmed_summaries,
                "logistics_rule": self.options.logistics_rule,
            },
        }


@dataclass(frozen=True)
class _Pick:
    category: str | None
    call_id: str | None
    rows: tuple[ScoreRow, ...]


def _call_order(items: Iterable[Item]) -> dict[str, int]:
    """call_no: rank of each distinct call by (start time, call id), from 1."""
    starts: dict[str, datetime] = {}
    for it in items:
        prev = starts.get(it.call_id)
        if prev is not None and prev != it.call_started_at:
            raise ValueError("one call id has two different start times")
        starts[it.call_id] = it.call_started_at
    ranked = sorted(starts, key=lambda c: (starts[c], c))
    return {c: i + 1 for i, c in enumerate(ranked)}


def _pick_approved(items: Sequence[Item], covered: Any, call_no: Mapping[str, int]) -> _Pick:
    """Pipeline 37 `_pick`, item by item, in the order given."""
    score: Counter[str] = Counter()
    first: dict[str, int] = {}
    calls: dict[str, set[str]] = {}
    primary: set[str] = set()
    first_call: dict[str, tuple[int, str]] = {}
    for x in items:
        if not x.coded:
            continue
        cat = str(x.category)
        score[cat] += 2 if x.is_primary else 1
        n = call_no[x.call_id]
        first[cat] = min(first.get(cat, 99), n or 99)
        calls.setdefault(cat, set()).add(x.call_id)
        if x.is_primary:
            primary.add(cat)
        if cat not in first_call or (n, x.call_id) < first_call[cat]:
            first_call[cat] = (n, x.call_id)
    if not score:
        return _Pick(None, None, ())
    # sorted() is stable, so equal keys keep Counter insertion order (first appearance), as approved
    order = sorted(score, key=lambda k: (0 if covered(k) else 1, -score[k], first[k]))
    rows = tuple(
        ScoreRow(k, score[k], len(calls[k]), k in primary, str(first[k]), bool(covered(k))) for k in order
    )
    return _Pick(order[0], first_call[order[0]][1], rows)


def _pick_rcall(items: Sequence[Item], covered: Any) -> _Pick:
    """R-call: distinct calls per category, +1 for the lead's primary, deterministic order."""
    calls: dict[str, set[str]] = {}
    first: dict[str, tuple[datetime, str]] = {}
    for x in items:
        if not x.coded:
            continue
        cat = str(x.category)
        calls.setdefault(cat, set()).add(x.call_id)
        key = (x.call_started_at, x.call_id)
        if cat not in first or key < first[cat]:
            first[cat] = key
    if not calls:
        return _Pick(None, None, ())
    # the lead's primary: the earliest call (start time, then call id) whose read names a primary;
    # several primaries on that call: a coded one wins, then the lowest code
    flagged = [x for x in items if x.is_primary]
    primary_cat: str | None = None
    if flagged:
        earliest = min((x.call_started_at, x.call_id) for x in flagged)
        on_call = [x for x in flagged if (x.call_started_at, x.call_id) == earliest]
        coded = sorted(str(x.category) for x in on_call if x.coded)
        primary_cat = coded[0] if coded else None
    score = {c: len(v) + (1 if c == primary_cat else 0) for c, v in calls.items()}
    order = sorted(score, key=lambda c: (0 if covered(c) else 1, -score[c], first[c][0], c))
    rows = tuple(
        ScoreRow(c, score[c], len(calls[c]), c == primary_cat, first[c][0].isoformat(), bool(covered(c)))
        for c in order
    )
    return _Pick(order[0], first[order[0]][1], rows)


def _check_items(items: Sequence[Item]) -> str:
    leads = {it.lead_id for it in items}
    if len(leads) > 1:
        raise ValueError("items of more than one lead were passed together")
    return next(iter(leads)) if leads else ""


def assign_persona(
    items: Sequence[Item],
    rules: PersonaRules,
    *,
    method: str = "r_call",
    lead_id: str | None = None,
    laid_off: bool = False,
    calls: Sequence[CallSignal] = (),
    options: RuleOptions | None = None,
) -> Placement:
    """Place one lead. `items` are all items of all of the lead's analysed calls."""
    if method not in METHODS:
        raise ValueError(f"unknown method {method!r}")
    options = options or RuleOptions()
    found_lead = _check_items(items)
    lead = lead_id or found_lead
    if lead_id is not None and found_lead and lead_id != found_lead:
        raise ValueError("lead_id does not match the items")

    if method == "r_call":
        # canonical order, so nothing downstream can depend on the order items arrived in
        items = sorted(
            items,
            key=lambda x: (x.call_started_at, x.call_id, x.kind, str(x.category), x.is_primary, x.source),
        )
    call_no = _call_order(items) if items else {}

    def pick(kind: str, sources: tuple[str, ...]) -> _Pick:
        chosen = [x for x in items if x.kind == kind and x.source in sources]
        covered = rules.pain_covered if kind == "pain" else rules.motivation_covered
        if method == "r_call":
            return _pick_rcall(chosen, covered)
        return _pick_approved(chosen, covered, call_no)

    def motivations_of(sources: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(
            sorted(
                {str(x.category) for x in items if x.kind == "motivation" and x.source in sources and x.coded}
            )
        )

    def result(
        code: str,
        how: str,
        *,
        kind: str | None = None,
        p: _Pick | None = None,
        mots: tuple[str, ...] = (),
        scores: Mapping[str, tuple[ScoreRow, ...]] | None = None,
        suggested: str | None = None,
        category: str | None = None,
    ) -> Placement:
        return Placement(
            lead_id=lead,
            persona_code=code,
            persona_suggested=suggested,
            how=how,
            anchor_kind=kind,
            anchor_category=category if category is not None else (p.category if p else None),
            anchor_call_id=p.call_id if p else None,
            motivations=mots,
            scores=scores or {},
            method=method,
            rules_version=rules.version,
            options=options,
        )

    def anchored(sources: tuple[str, ...], how_pain: str, how_mot: str) -> Placement | None:
        pain, mot = pick("pain", sources), pick("motivation", sources)
        mots = motivations_of(sources)
        scores = {"pain": pain.rows, "motivation": mot.rows}
        if pain.category is not None:
            pid = rules.place("pain", pain.category, mots)
            return result(
                pid or NMP, how_pain if pid else "none", kind="pain", p=pain, mots=mots, scores=scores
            )
        if mot.category is not None and rules.motivation_covered(mot.category):
            pid = rules.place("motivation", mot.category, mots)
            return result(str(pid), how_mot, kind="motivation", p=mot, mots=mots, scores=scores)
        return None

    placed = anchored(("stated",), "pain", "motivation")
    if placed is not None:
        return placed
    stated_mots = motivations_of(("stated",))
    if laid_off:
        # the approved lead-form step: the lead form says "laid off", so the anchor is the pain
        # category the rules file names for it, placed by the same rule
        category = rules.form_laid_off_category
        pid = rules.place("pain", category, stated_mots)
        if pid is None:
            raise PrivateContentError(
                f"{PERSONA_RULES}: the lead-form category {category} has no persona rule"
            )
        return result(pid, "form", kind="pain", mots=stated_mots, category=category)
    if options.confirmed_summaries:
        # option c: lead-confirmed advisor summaries join the lead's stated items, as the approved
        # second-read items did; they are only reached when stated items gave no anchor
        placed = anchored(("stated", "confirmed_summary"), "confirmed_summary", "confirmed_summary")
        if placed is not None:
            return placed
    if options.logistics_rule and calls:
        has_lead_items = any(x.source == "stated" for x in items)
        if not has_lead_items and all(c.logistics_only for c in calls):
            return result(LOG, "logistics_only", mots=stated_mots)
    hint = _latest_hint(calls)
    if hint == HINT_NONE:
        return result(NCP, "no_clear_persona", mots=stated_mots)
    if hint is not None:
        if hint not in rules.personas:
            raise ValueError(f"persona hint {hint!r} is not an approved persona code")
        return result(PROV, "best_fit", mots=stated_mots, suggested=hint)
    return result(INSUF, "insufficient", mots=stated_mots)


def _latest_hint(calls: Sequence[CallSignal]) -> str | None:
    """The best-fit hint of the latest call (by start time) that gave one."""
    hinted = [c for c in calls if c.persona_hint]
    if not hinted:
        return None
    latest = max(hinted, key=lambda c: (c.call_started_at, c.call_id))
    return latest.persona_hint
