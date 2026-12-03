"""A lead's stored state kept in memory, so a lead can be read call by call exactly as production
would read it, without a database write.

Production reads a call with `db.results.load_lead_state`, runs `analysis.pipeline.analyse_batch`,
and applies the returned `WriteSet` with `db.results.apply_batch`; the next call of the lead then
sees what the earlier ones stored. `LeadReplay.apply` applies a `WriteSet` with the same
semantics as the database step (documented on `WriteSet`), restricted to what `load_lead_state`
reads back, and `LeadReplay.state()` returns the `LeadState` that `load_lead_state` would return
after those writes (same ordering, JSON values as they come back from jsonb). A database test
proves the two agree.

What is kept: the lead's items, its advisor factors, its promises with their state, the latest
analysis card of each call, the persona row, the lead card and the note on why the lead has not
enrolled. Objection exchanges, activity events, the card history
and call states are written by production but never read back into a lead's state, so they are
not kept.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import replace
from datetime import date, datetime
from typing import Any

from hub_worker.analysis.rows import (
    AdvisorFactorRow,
    CallAnalysisRow,
    LeadItemRow,
    LeadPersonaRow,
    PromiseRow,
    WriteSet,
)
from hub_worker.analysis.types import LeadState, PriorCall, StoredPromise


def _json_value(value: Any) -> Any:
    """A value as it comes back from a jsonb column."""

    def default(v: Any) -> Any:
        if isinstance(v, datetime | date):
            return v.isoformat()
        raise TypeError(f"not JSON serialisable: {type(v).__name__}")

    return json.loads(json.dumps(value, default=default))


class LeadReplay:
    def __init__(
        self,
        lead_id: str,
        *,
        call_starts: Mapping[str, datetime],
        laid_off: bool = False,
        qualified_at: datetime | None = None,
        sale_date: date | None = None,
    ) -> None:
        self.lead_id = lead_id
        self._starts = dict(call_starts)
        self._laid_off = laid_off
        self._qualified_at = qualified_at
        self._sale_date = sale_date
        self.items: dict[str, LeadItemRow] = {}
        self.factors: dict[str, AdvisorFactorRow] = {}
        self.promises: dict[str, PromiseRow] = {}
        self.analyses: dict[str, CallAnalysisRow] = {}  # the latest version of each call
        self.persona: LeadPersonaRow | None = None
        self.card: dict[str, Any] | None = None
        self.not_enrolled: dict[str, Any] | None = None

    def apply(self, ws: WriteSet) -> None:
        if ws.lead_id != self.lead_id:
            raise ValueError("a write set of another lead")
        # 1: the rows of every call read successfully in this run are replaced
        keep = {p.promise_key for p in ws.promises}
        replaced = set(ws.replace_call_ids)
        if replaced:
            self.items = {k: v for k, v in self.items.items() if v.call_id not in replaced}
            self.factors = {k: v for k, v in self.factors.items() if v.call_id not in replaced}
            self.promises = {
                k: v for k, v in self.promises.items() if not (v.call_id in replaced and k not in keep)
            }
        # 2: analyses and items
        for row in ws.call_analysis:
            old = self.analyses.get(row.call_id)
            if old is None or row.version >= old.version:
                self.analyses[row.call_id] = replace(
                    row, card=_json_value(row.card), checks=_json_value(row.checks)
                )
        for it in ws.lead_items:
            self.items[it.item_id] = replace(it, detail=_json_value(it.detail))
        for f in ws.advisor_factors:
            self.factors[f.factor_id] = f
        # 3: promises: content only on conflict, never state or resolved_by_call_id
        for p in ws.promises:
            old_p = self.promises.get(p.promise_key)
            if old_p is None:
                self.promises[p.promise_key] = p
            else:
                self.promises[p.promise_key] = replace(
                    p, state=old_p.state, resolved_by_call_id=old_p.resolved_by_call_id
                )
        # 4: resolutions apply only while the promise is still open
        for r in ws.promise_resolutions:
            old_r = self.promises.get(r.promise_key)
            if old_r is not None and old_r.state == "open":
                self.promises[r.promise_key] = replace(
                    old_r, state=r.state, resolved_by_call_id=r.resolved_by_call_id
                )
        # 5: persona and card
        if ws.lead_persona is not None:
            self.persona = replace(ws.lead_persona, placement=_json_value(ws.lead_persona.placement))
        if ws.lead_insight is not None:
            self.card = _json_value(ws.lead_insight.card)
            ne = ws.lead_insight.not_enrolled
            self.not_enrolled = None if ne is None else _json_value(ne)

    def _start(self, call_id: str, fallback: datetime | None) -> datetime | None:
        return self._starts.get(call_id, fallback)

    def state(self) -> LeadState:
        """What `db.results.load_lead_state` returns after the writes applied so far."""
        items = []
        for k in sorted(self.items):
            it = self.items[k]
            items.append(replace(it, call_started_at=self._start(it.call_id, it.call_started_at)))
        prior = []
        for call_id in sorted(self.analyses):
            row = self.analyses[call_id]
            started = self._start(call_id, None)
            if started is None:
                continue  # production joins the call row: a call it does not know is not read back
            c = row.card or {}
            pays = c.get("pay_quotes") or []
            prior.append(
                PriorCall(
                    call_id=call_id,
                    started_at=started,
                    summary=c.get("summary") if isinstance(c.get("summary"), str) else None,
                    logistics_only=bool(c.get("logistics_only", False)),
                    persona_hint=c.get("persona_hint") if isinstance(c.get("persona_hint"), str) else None,
                    pay_quotes=tuple(q for q in pays if isinstance(q, Mapping)),
                )
            )
        open_promises = tuple(
            StoredPromise(p.promise_key, p.made_by, p.what, p.made_on, p.due_on, self._start(p.call_id, None))
            for _, p in sorted(self.promises.items())
            if p.state == "open"
        )
        code = anchor = changed_at = None
        if self.persona is not None:
            code, changed_at = self.persona.persona_code, self.persona.changed_at
            a = self.persona.placement.get("anchor")
            if isinstance(a, Mapping) and isinstance(a.get("category"), str):
                anchor = a["category"]
        return LeadState(
            lead_id=self.lead_id,
            items=tuple(items),
            open_promises=open_promises,
            prior_calls=tuple(prior),
            persona_code=code,
            anchor_category=anchor,
            persona_changed_at=changed_at,
            laid_off=self._laid_off,
            qualified_at=self._qualified_at,
            sale_date=self._sale_date,
            previous_card=self.card,
            advisor_factors=tuple(
                replace(f, call_started_at=self._start(f.call_id, f.call_started_at) or f.call_started_at)
                for _, f in sorted(self.factors.items())
            ),
            previous_not_enrolled=self.not_enrolled,
        )
