"""One analysed lead of the earlier run -> the rows the live pipeline writes for a lead, in the same
shapes (analysis.rows, analysis.card), so old and new results look alike to the app.

What each input becomes:
  persona label (+ suggested label)  lead_persona: persona or group code, persona_suggested for a
                                     provisional lead, placement {method, rules_version, persona_code,
                                     persona_suggested, how, anchor, motivations, scores, reason,
                                     source, earlier_run {as_of, enrolled, prior_customer}}
  profile items                      lead_item: kind, category (null when uncoded), quote, what,
                                     minute, call reference (call_id, call_started_at from the
                                     timeline), method = the stamp's method; recovered and tag in
                                     detail; a lead-confirmed advisor summary keeps source
                                     confirmed_summary (advisor quote as quote, lead quote in detail)
  profile questions                  lead_item kind question, detail {answered}
  coded objections                   objection_exchange: theme, lead quote, the earlier read's
                                     one-line summary of the advisor's reply, outcome; no advisor
                                     turn and no approach (the earlier read had neither)
  whole-lead paragraph + timeline    lead_insight.card (analysis.card.build_lead_card): situation =
                                     the paragraph, call_summaries and summary from the timeline,
                                     item lists, no pay quotes, no story
The earlier run did not write promises or a story; none are made here.

`is_primary` is false on every item: the earlier read's primary flag is not in the input files.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from hub_worker.analysis.card import CallSummary, build_lead_card
from hub_worker.analysis.rows import LeadInsightRow, LeadItemRow, LeadPersonaRow, ObjectionExchangeRow
from hub_worker.analysis.types import check_id
from hub_worker.analysis_import.config import ImportConfig
from hub_worker.analysis_import.inputs import DIMENSIONS, LeadInput
from hub_worker.analysis_import.privacy import Drops
from hub_worker.extraction.schema import MAX_MINUTE
from hub_worker.persona import PERSONA_CODE_RE, PROV
from hub_worker.workdays import ist_date

_ITEM_ID = re.compile(r"[A-Za-z0-9_.:-]{1,120}")
_CATEGORY = re.compile(r"[A-Z][A-Z0-9_]{1,31}")
_CALL_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
OUTCOMES = ("advanced", "pushback", "neutral", "unanswered")
TAGS = ("agreed", "contested", "luna_only", "opus_only")
GAP_SOURCES = ("self_stated", "advisor_diagnosed")
QUALIFY_MINUTES = 5.0  # design 7.4: a lead qualifies at its first call over 5 minutes
PLACEMENT_METHOD = "approved_lead"  # the earlier run placed leads by the approved whole-lead rule
SOURCE = "earlier_run"


@dataclass(frozen=True)
class Placed:
    """A lead's place in the reconciliation: code, suggested persona, enrolled."""

    code: str | None  # None when the label is unknown
    suggested: str | None
    enrolled: bool


@dataclass(frozen=True)
class LeadRows:
    lead_id: str
    placed: Placed
    persona: LeadPersonaRow
    insight: LeadInsightRow
    items: tuple[LeadItemRow, ...]
    exchanges: tuple[ObjectionExchangeRow, ...]


class Mapper:
    def __init__(self, config: ImportConfig, persona_labels: Mapping[str, str]) -> None:
        self.config = config
        self.stamp = config.stamp
        self.labels = dict(persona_labels)
        self.drops = Drops()
        self._seen_ids: set[str] = set()

    # ------------------------------------------------------------------ placement
    def placed(self, lead: LeadInput) -> Placed:
        f = lead.fields
        code = self._code(f.get("persona"))
        suggested = None
        if code == PROV:
            s = (
                self.labels.get(f.get("suggested_persona"))
                if isinstance(f.get("suggested_persona"), str)
                else None
            )
            suggested = s if s is not None and PERSONA_CODE_RE.fullmatch(s) else None
        return Placed(code, suggested, f.get("enrolled") is True)

    def _code(self, label: object) -> str | None:
        if not isinstance(label, str):
            return None
        code = self.labels.get(label) or self.config.group_labels.get(label)
        if code is None or not (PERSONA_CODE_RE.fullmatch(code) or code in self.config.group_labels.values()):
            return None
        return code

    # ------------------------------------------------------------------ one lead
    def map_lead(self, lead: LeadInput) -> LeadRows | None:
        """The lead's rows, or None when the lead cannot be loaded (the reason is counted)."""
        try:
            check_id("lead_id", lead.lead_id)
        except ValueError:
            self.drops.add("lead:bad_lead_id")
            return None
        placed = self.placed(lead)
        if placed.code is None:
            self.drops.add("lead:unknown_persona_label")
            return None
        if lead.profile is None:
            self.drops.add("lead:no_profile")
            return None
        p = lead.profile
        calls = self._calls(p.get("timeline") or [])
        if not calls:
            self.drops.add("lead:no_calls")
            return None
        by_no = {no: (cid, at) for no, cid, at, _, _ in calls}
        sale = _date(lead.fields.get("sale_date"))
        enrolled = placed.enrolled

        items: list[LeadItemRow] = []
        exchanges: list[ObjectionExchangeRow] = []
        for dim, kind in DIMENSIONS.items():
            for raw in p.get("items", {}).get(dim, []):
                row = self._item(lead.lead_id, kind, raw, by_no)
                if row is None:
                    continue
                items.append(row)
                if kind == "objection" and row.source == "stated":
                    x = self._exchange(row, raw, placed.code, sale, enrolled)
                    if x is not None:
                        exchanges.append(x)
        for n, raw in enumerate(p.get("questions") or [], start=1):
            row = self._question(lead.lead_id, n, raw, by_no)
            if row is not None:
                items.append(row)

        anchor = self._anchor(p, by_no)
        how = p.get("how") if isinstance(p.get("how"), str) and p.get("how") else None
        reason = _reason(how, anchor)
        motivations = sorted(
            {m for m in p.get("motivations") or [] if isinstance(m, str) and _CATEGORY.fullmatch(m)}
        )
        at = self.stamp.as_of_at
        placement = {
            "method": PLACEMENT_METHOD,
            "rules_version": self.stamp.rules_version,
            "persona_code": placed.code,
            "persona_suggested": placed.suggested,
            "how": how,
            "anchor": anchor,
            "motivations": motivations,
            "scores": {},
            "reason": reason,
            "source": SOURCE,
            "earlier_run": {
                "as_of": self.stamp.as_of.isoformat(),
                "enrolled": enrolled,
                "prior_customer": lead.fields.get("prior_customer") is True,
            },
        }
        qualified = min((c_at for _, _, c_at, minutes, _ in calls if minutes > QUALIFY_MINUTES), default=None)
        persona = LeadPersonaRow(
            lead_id=lead.lead_id,
            persona_code=placed.code,
            persona_suggested=placed.suggested,
            placement=placement,
            qualified_at=qualified,
            method=self.stamp.method,
            rules_version=self.stamp.rules_version,
            changed_at=at,
        )

        summaries = []
        for _, cid, c_at, _, summary in calls:
            text = self.drops.clean(summary, "call_summary")
            if text is not None:
                summaries.append(CallSummary(cid, c_at, text))
        situation = self.drops.clean(lead.fields.get("summary"), "situation")
        card = build_lead_card(items, summaries, (), {"situation": situation})
        insight = LeadInsightRow(
            lead_id=lead.lead_id,
            card=card,
            placement={
                k: placement[k] for k in ("persona_code", "persona_suggested", "how", "anchor", "reason")
            },
            model=self.stamp.model,
            prompt_version=self.stamp.prompt_version,
            taxonomy_version=self.stamp.taxonomy_version,
            rules_version=self.stamp.rules_version,
            source_calls=tuple(cid for _, cid, _, _, _ in calls),
            analysed_through=at,
            analysed_at=at,
        )
        return LeadRows(lead.lead_id, placed, persona, insight, tuple(items), tuple(exchanges))

    # ------------------------------------------------------------------ pieces
    def _calls(self, timeline: Sequence[Mapping[str, Any]]) -> list[tuple[int, str, datetime, float, Any]]:
        """(call_no, call_id, started_at, minutes, summary) of each readable call, in call order."""
        out = []
        seen: set[int] = set()
        for c in timeline:
            no, cid, raw_time = c.get("no"), c.get("call_id"), c.get("time")
            if not isinstance(no, int) or isinstance(no, bool) or no in seen:
                self.drops.add("call:bad_call_no")
                continue
            if not isinstance(cid, str) or not _CALL_ID.fullmatch(cid):
                self.drops.add("call:bad_call_id")
                continue
            started = self._time(raw_time)
            if started is None:
                self.drops.add("call:bad_call_time")
                continue
            minutes = c.get("minutes")
            minutes = (
                float(minutes) if isinstance(minutes, int | float) and not isinstance(minutes, bool) else 0.0
            )
            seen.add(no)
            out.append((no, cid, started, minutes, c.get("summary")))
        out.sort(key=lambda r: (r[2], r[1]))
        return out

    def _time(self, value: object) -> datetime | None:
        if not isinstance(value, str):
            return None
        try:
            t = datetime.fromisoformat(value.strip())
        except ValueError:
            return None
        return t.replace(tzinfo=self.config.zone) if t.tzinfo is None else t

    def _minute(self, value: object) -> float | None:
        if value is None or isinstance(value, bool) or not isinstance(value, int | float):
            return None
        if not 0 <= value <= MAX_MINUTE:
            self.drops.add("minute:out_of_range")
            return None
        return round(float(value), 1)

    def _new_id(self, item_id: object) -> str | None:
        if not isinstance(item_id, str) or not _ITEM_ID.fullmatch(item_id):
            self.drops.add("item:bad_item_id")
            return None
        if item_id in self._seen_ids:
            self.drops.add("item:duplicate_item_id")
            return None
        return item_id

    def _item(
        self, lead_id: str, kind: str, raw: Mapping[str, Any], by_no: Mapping[int, tuple[str, datetime]]
    ) -> LeadItemRow | None:
        item_id = self._new_id(raw.get("id"))
        if item_id is None:
            return None
        call = by_no.get(raw.get("call_no"))  # type: ignore[arg-type]
        if call is None:
            self.drops.add("item:no_call")
            return None
        confirmed = raw.get("kind") == "confirmed_summary"
        quote = raw.get("advisor_quote") if confirmed else raw.get("quote")
        if not (self.drops.check(quote, "quote") and self.drops.check(raw.get("what"), "what")):
            return None
        detail: dict[str, Any] = {}
        if confirmed:
            if not self.drops.check(raw.get("lead_quote"), "lead_quote"):
                return None
            detail["lead_quote"] = raw["lead_quote"].strip()
            detail["speaker"] = "advisor"
        if raw.get("recovered") is True:
            detail["recovered"] = True
        if raw.get("tag") in TAGS:
            detail["tag"] = raw["tag"]
        if kind == "gap" and raw.get("source") in GAP_SOURCES:
            detail["gap_source"] = raw["source"]
        if kind == "objection" and raw.get("outcome") in OUTCOMES:
            detail["outcome"] = raw["outcome"]
        cat = raw.get("cat")
        category = cat if isinstance(cat, str) and _CATEGORY.fullmatch(cat) else None
        if category is None and cat not in (None, "", "none"):
            self.drops.add("item:category_not_a_code")
        self._seen_ids.add(item_id)
        return LeadItemRow(
            item_id=item_id,
            lead_id=lead_id,
            call_id=call[0],
            call_started_at=call[1],
            kind=kind,
            category=category,
            quote=quote.strip(),  # type: ignore[union-attr]
            minute=self._minute(raw.get("minute")),
            is_primary=False,
            method=self.stamp.method,
            what=raw["what"].strip(),
            source="confirmed_summary" if confirmed else "stated",
            detail=detail,
        )

    def _question(
        self, lead_id: str, n: int, raw: Mapping[str, Any], by_no: Mapping[int, tuple[str, datetime]]
    ) -> LeadItemRow | None:
        # questions carry no id in the earlier run: their place in the lead's list names them
        item_id = self._new_id(f"QST-{lead_id}-{n}")
        if item_id is None:
            return None
        call = by_no.get(raw.get("call_no"))  # type: ignore[arg-type]
        if call is None:
            self.drops.add("item:no_call")
            return None
        if not (self.drops.check(raw.get("quote"), "quote") and self.drops.check(raw.get("what"), "what")):
            return None
        detail = {"answered": raw["answered"]} if isinstance(raw.get("answered"), bool) else {}
        self._seen_ids.add(item_id)
        return LeadItemRow(
            item_id=item_id,
            lead_id=lead_id,
            call_id=call[0],
            call_started_at=call[1],
            kind="question",
            category=None,
            quote=raw["quote"].strip(),
            minute=self._minute(raw.get("minute")),
            is_primary=False,
            method=self.stamp.method,
            what=raw["what"].strip(),
            source="stated",
            detail=detail,
        )

    def _exchange(
        self, item: LeadItemRow, raw: Mapping[str, Any], code: str, sale: date | None, enrolled: bool
    ) -> ObjectionExchangeRow | None:
        if item.category is None:
            self.drops.add("exchange:without_theme")
            return None
        if not self.drops.check(raw.get("response"), "reply", required=False):
            return None
        reply = raw.get("response")
        outcome = raw.get("outcome")
        if outcome not in OUTCOMES:
            if outcome not in (None, ""):
                self.drops.add("exchange:unknown_outcome")
            outcome = None
        return ObjectionExchangeRow(
            exchange_id=item.item_id,
            lead_id=item.lead_id,
            call_id=item.call_id,
            persona_code=code,
            objection_theme=item.category,
            lead_quote=item.quote,
            advisor_reply_summary=reply.strip() if isinstance(reply, str) and reply.strip() else None,
            advisor_turn=None,
            outcome=outcome,
            approach_code=None,
            before_sale=sale is None or ist_date(item.call_started_at) <= sale,
            lead_enrolled=enrolled,
        )

    def _anchor(
        self, p: Mapping[str, Any], by_no: Mapping[int, tuple[str, datetime]]
    ) -> dict[str, Any] | None:
        a = p.get("anchor") if isinstance(p.get("anchor"), Mapping) else {}
        kind, cat = a.get("type"), a.get("category")
        if kind not in ("pain", "motivation") or not isinstance(cat, str) or not _CATEGORY.fullmatch(cat):
            return None
        call = by_no.get(p.get("anchor_call_no"))  # type: ignore[arg-type]
        return {"kind": kind, "category": cat, "call_id": call[0] if call else None}


def _reason(how: str | None, anchor: Mapping[str, Any] | None) -> str | None:
    """A code-made sentence, as the live pipeline writes: how, then the anchor."""
    if how is None:
        return None
    if anchor is None:
        return how
    return f"{how}: {anchor['kind']} {anchor['category']}"


def _date(value: object) -> date | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None
