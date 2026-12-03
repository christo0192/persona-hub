"""Invented calls, a stub model runner and an in-memory store for the pipeline tests.

The store applies a write set with the semantics documented on `WriteSet`, so the tests also pin
those semantics for the database step that applies them for real.
"""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from extraction_fixtures import item

from hub_worker.analysis.pipeline import Deps
from hub_worker.analysis.rows import (
    ActivityEventRow,
    AdvisorFactorRow,
    CallAnalysisRow,
    LeadInsightRow,
    LeadItemRow,
    LeadPersonaRow,
    ObjectionExchangeRow,
    PromiseRow,
    WriteSet,
)
from hub_worker.analysis.types import CallToAnalyse, LeadState, PriorCall, StoredPromise
from hub_worker.extraction.prompt import PromptBuilder
from hub_worker.extraction.taxonomy import SummaryTerms, Taxonomy
from hub_worker.masking import Masker, MaskWords
from hub_worker.model_runner import RunResult, RunStatus
from hub_worker.persona import PersonaRules

LEAD = "L100"
NOW = datetime(2026, 12, 2, 9, 0, tzinfo=UTC)
DAY0 = datetime(2026, 11, 23, 5, 0, tzinfo=UTC)  # Monday 23 Nov 2026, 10:30 IST

_FILLER = (
    "Speaker Sales Rep [0:00:02.000]: Good morning, thank you for taking the call today.\n"
    "Speaker Prospect [0:00:06.000]: Sure, I have some time now, go ahead with the questions please.\n"
)


def _call(marker: str, lines: list[str]) -> str:
    return _FILLER + "\n".join(lines) + f"\nSpeaker Sales Rep [0:09:00.000]: Noted, reference {marker}.\n"


TRANSCRIPTS = {
    "callA": _call(
        "alpha",
        [
            "Speaker Prospect [0:01:00.000]: My salary has not moved in three years and it worries me a lot.",
            "Speaker Sales Rep [0:01:30.000]: That sounds hard, many people come to us with that.",
            "Speaker Prospect [0:02:00.000]: The fee is a big amount for me at this point.",
            "Speaker Sales Rep [0:02:20.000]: We can split the fee into small monthly parts for you.",
        ],
    ),
    "callB": _call(
        "bravo",
        [
            "Speaker Prospect [0:01:00.000]: Honestly my role leads nowhere, there is no ladder above me.",
            "Speaker Prospect [0:01:40.000]: A friend of mine switched last year and she is doing great.",
            "Speaker Sales Rep [0:02:00.000]: Good to hear, that is a common story here as well.",
        ],
    ),
    "callC": _call(
        "charlie",
        [
            "Speaker Prospect [0:01:00.000]: Still the same, there is no growth in this role at all.",
            "Speaker Sales Rep [0:03:00.000]: I will send you the fee plan in writing.",
            "Speaker Prospect [0:03:20.000]: Okay, please do send it across to me.",
        ],
    ),
    "callD": _call(
        "delta",
        [
            "Speaker Prospect [0:01:00.000]: I feel stuck, the role is a dead end for someone like me.",
            "Speaker Prospect [0:02:00.000]: Yes I got the fee plan you sent, thank you for that.",
            "Speaker Sales Rep [0:02:30.000]: Great, let us go through it together then.",
        ],
    ),
}
STARTS = {name: DAY0 + timedelta(days=i) for i, name in enumerate(("callA", "callB", "callC", "callD"))}
MARKERS = {"alpha": "callA", "bravo": "callB", "charlie": "callC", "delta": "callD"}


def empty_section(summary: str = "Short call about the program.") -> dict[str, Any]:
    return {
        "call_key": "C1",
        "summary": summary,
        "role_source": "explicit",
        "logistics_only": False,
        "persona_hint": None,
        "pain_points": [],
        "motivations": [],
        "target_outcomes": [],
        "skill_gaps": [],
        "objections": [],
        "questions": [],
        "confirmed_summaries": [],
        "promises": [],
        "promise_updates": [],
        "next_step": None,
        "ctc": {"current": None, "expected": None},
        "price": {"quoted": None, "monthly_emi": None, "discounts": [], "discount_asks": []},
        "advisor_factors": [],
    }


def section_for(name: str, block: str) -> dict[str, Any]:
    """The model's section for one of the four calls; `block` is that call's prompt block."""
    s = empty_section(f"Call {name[-1]} with the lead.")
    if name == "callA":
        s["pain_points"] = [
            item("pay stuck", "My salary has not moved in three years", 1.0, "PAIN_E02", True)
        ]
        s["objections"] = [
            dict(
                item("fee is high", "The fee is a big amount for me", 2.0, "OBJ_E01"),
                outcome="neutral",
                reply_start_minute=2.3,
                reply_end_minute=2.4,
            )
        ]
    elif name == "callB":
        s["pain_points"] = [item("role leads nowhere", "my role leads nowhere", 1.0, "PAIN_E03", True)]
        s["motivations"] = [item("friend switched", "A friend of mine switched last year", 1.7, "MOT_E03")]
    elif name == "callC":
        s["pain_points"] = [item("no growth", "there is no growth in this role at all", 1.0, "PAIN_E03")]
        s["promises"] = [
            {
                "made_by": "advisor",
                "what": "send the fee plan in writing",
                "quote": "I will send you the fee plan in writing.",
                "minute": 3.0,
                "due_text": None,
            }
        ]
    elif name == "callD":
        s["pain_points"] = [
            item("dead end role", "the role is a dead end for someone like me", 1.0, "PAIN_E03", True)
        ]
        m = re.search(r"(PR-\d+) · made by advisor on [0-9-]+(?: · due [0-9-]+)?: send the fee plan", block)
        if m:
            s["promise_updates"] = [
                {
                    "key": m.group(1),
                    "status": "delivered",
                    "quote": "Yes I got the fee plan you sent",
                    "minute": 2.0,
                }
            ]
    return s


_BLOCK = re.compile(r"=== CALL (C\d) · [^\n]*===\n(.*?)=== END CALL \1 ===", re.DOTALL)


class StubRunner:
    """Answers every call block of a prompt from `answer_for(block)`; no process is started."""

    def __init__(
        self,
        answer_for: Callable[[str], dict[str, Any] | None] | None = None,
        *,
        status: RunStatus = RunStatus.OK,
        raw: str | None = None,
        reason: str = "ok",
    ) -> None:
        self.answer_for = answer_for or default_answer
        self.status = status
        self.raw = raw
        self.reason = reason
        self.prompts: list[str] = []
        self.successes = 0

    def run(self, prompt: str) -> RunResult:
        self.prompts.append(prompt)
        if self.status is not RunStatus.OK:
            return RunResult(self.status, None, {}, 1, 0.1, self.reason)
        if self.raw is not None:
            return RunResult(RunStatus.OK, self.raw, {"input_tokens": 10}, 1, 0.1, "ok")
        sections = []
        for key, block in _BLOCK.findall(prompt):
            section = self.answer_for(block)
            if section is not None:
                sections.append(dict(copy.deepcopy(section), call_key=key))
        usage = {"input_tokens": 1000, "output_tokens": 200}
        return RunResult(RunStatus.OK, json.dumps({"calls": sections}), usage, 1, 0.5, "ok")

    def record_job_success(self) -> None:
        self.successes += 1


def default_answer(block: str) -> dict[str, Any] | None:
    for marker, name in MARKERS.items():
        if f"reference {marker}" in block:
            return section_for(name, block)
    return None


def make_deps(example_dir: Path, runner: Any, *, now: datetime = NOW, **overrides: Any) -> Deps:
    values: dict[str, Any] = {
        "masker": Masker(MaskWords.load(example_dir)),
        "runner": runner,
        "prompts": PromptBuilder.from_dir(example_dir, require_ner=False),
        "rules": PersonaRules.load(example_dir),
        "taxonomy": Taxonomy.load(example_dir),
        "terms": SummaryTerms.load(example_dir),
        "model": "test-model",
        "item_method": "v6_call_low_test",
        "require_ner": False,
        "clock": lambda: now,
    }
    values.update(overrides)
    return Deps(**values)


def call(name: str, **kw: Any) -> CallToAnalyse:
    return CallToAnalyse(
        call_id=name,
        transcript_id=f"t-{name}",
        started_at=STARTS[name],
        transcript_text=kw.pop("text", TRANSCRIPTS[name]),
        duration_ms=kw.pop("duration_ms", 600_000),
        **kw,
    )


@dataclass
class MemoryStore:
    """The lead's tables in memory, changed only by `apply`."""

    lead_id: str = LEAD
    items: dict[str, LeadItemRow] = field(default_factory=dict)
    factors: dict[str, AdvisorFactorRow] = field(default_factory=dict)
    promises: dict[str, PromiseRow] = field(default_factory=dict)
    marks: dict[str, str] = field(default_factory=dict)
    analyses: dict[tuple[str, int], CallAnalysisRow] = field(default_factory=dict)
    exchanges: dict[str, ObjectionExchangeRow] = field(default_factory=dict)
    persona: LeadPersonaRow | None = None
    insight: LeadInsightRow | None = None
    history: list[LeadInsightRow] = field(default_factory=list)
    events: dict[tuple[str, str], ActivityEventRow] = field(default_factory=dict)
    call_states: dict[str, str] = field(default_factory=dict)

    def apply(self, ws: WriteSet) -> None:
        keep = {p.promise_key for p in ws.promises}
        for cid in ws.replace_call_ids:
            self.items = {k: v for k, v in self.items.items() if v.call_id != cid}
            self.exchanges = {k: v for k, v in self.exchanges.items() if v.call_id != cid}
            self.factors = {k: v for k, v in self.factors.items() if v.call_id != cid}
            gone = [k for k, p in self.promises.items() if p.call_id == cid and k not in keep]
            for k in gone:
                del self.promises[k]
                self.marks.pop(k, None)  # promise_mark cascades
        for row in ws.call_analysis:
            self.analyses[(row.call_id, row.version)] = row
        for it in ws.lead_items:
            self.items[it.item_id] = it
        for ex in ws.objection_exchanges:
            self.exchanges[ex.exchange_id] = ex
        for f in ws.advisor_factors:
            self.factors[f.factor_id] = f
        for p in ws.promises:
            old = self.promises.get(p.promise_key)
            if old is None:
                self.promises[p.promise_key] = p
            else:
                self.promises[p.promise_key] = replace(
                    p, state=old.state, resolved_by_call_id=old.resolved_by_call_id
                )
        for r in ws.promise_resolutions:
            old = self.promises.get(r.promise_key)
            if old is not None and old.state == "open":
                self.promises[r.promise_key] = replace(
                    old, state=r.state, resolved_by_call_id=r.resolved_by_call_id
                )
        if ws.lead_persona is not None:
            self.persona = ws.lead_persona
        if ws.lead_insight is not None:
            if self.insight is not None:
                self.history.append(self.insight)
            self.insight = ws.lead_insight
        for ev in ws.activity_events:
            self.events[(ev.source, ev.source_id)] = ev
        for st in ws.call_states:
            self.call_states[st.call_id] = st.analysis_state

    def lead_state(self, **facts: Any) -> LeadState:
        latest: dict[str, CallAnalysisRow] = {}
        for (cid, _version), row in sorted(self.analyses.items()):
            latest[cid] = row
        prior = tuple(
            PriorCall(
                call_id=cid,
                started_at=STARTS[cid],
                summary=row.card["summary"],
                logistics_only=row.card["logistics_only"],
                persona_hint=row.card["persona_hint"],
                pay_quotes=tuple(row.card["pay_quotes"]),
            )
            for cid, row in latest.items()
        )
        open_promises = tuple(
            StoredPromise(p.promise_key, p.made_by, p.what, p.made_on, p.due_on, STARTS.get(p.call_id))
            for p in self.promises.values()
            if p.state == "open" and p.promise_key not in self.marks
        )
        persona = self.persona
        anchor = None
        if persona is not None and persona.placement.get("anchor"):
            anchor = persona.placement["anchor"]["category"]
        return LeadState(
            lead_id=self.lead_id,
            items=tuple(self.items.values()),
            open_promises=open_promises,
            prior_calls=prior,
            persona_code=None if persona is None else persona.persona_code,
            anchor_category=anchor,
            persona_changed_at=None if persona is None else persona.changed_at,
            previous_card=None if self.insight is None else self.insight.card,
            advisor_factors=tuple(self.factors[k] for k in sorted(self.factors)),
            previous_not_enrolled=None if self.insight is None else self.insight.not_enrolled,
            **facts,
        )

    def item_rows(self) -> list[Mapping[str, Any]]:
        return sorted((it.columns() for it in self.items.values()), key=lambda r: r["item_id"])
