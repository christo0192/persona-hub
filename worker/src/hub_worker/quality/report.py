"""The gate's report: every measure code can compute from the run folder, each with its count,
the pass mark it was held to, pass or fail, and what happens when it fails; plus the hand-check
measures once their sheets are scored. Written as report.json and report.md in the run folder
(private: lead ids appear in the lists of changed leads, never names or text)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from hub_worker.quality import measures as m
from hub_worker.quality.folder import RunFolder, read_json, read_jsonl, write_json, write_text
from hub_worker.quality.settings import PassMarks

REPORT_FORMAT = "quality_gate_report/1"

# What each failing measure switches off or sends back, in plain words.
IF_FAILS = {
    "persona_agreement_a": (
        "Look at arm B. If arm B is also under the mark, reading call by call (or the per-call persona "
        "rule) is the cause and the owner decides the persona rule question before launch. If arm B "
        "passes, the low effort is the cause: read arm A again at medium effort."
    ),
    "per_call_effect": "Shown to the owner, with the leads that changed, for the persona rule decision.",
    "effort_effect": "Shown to the owner, with the leads that changed, for the persona rule decision.",
    "quote_pass_a": (
        "Quotes that fail the check are already never shown; under the mark, fewer quotes reach the "
        "lead page and the reading is looked at again before launch."
    ),
    "objection_recall_a": (
        "The objections list is not presented as complete, and the app never says that no objection "
        "was raised."
    ),
    "objection_precision_a": (
        "The objections list is not presented as complete, and the app never says that no objection "
        "was raised."
    ),
    "outcome_agreement_a": "The outcome label of an objection is hidden in the app.",
    "batch_quote_pass": "Calls stay one per model run (batching stays off: HUB_BATCH_MAX_CALLS=1).",
    "batch_objection_recall": "Calls stay one per model run (batching stays off: HUB_BATCH_MAX_CALLS=1).",
    "batch_wrong_call": "Calls stay one per model run (batching stays off: HUB_BATCH_MAX_CALLS=1).",
    "promise_precision": (
        "Promises show as 'possible promise, check the call' and stay off the advisors' to-do list."
    ),
    "promise_due_date": (
        "Promises show as 'possible promise, check the call' and stay off the advisors' to-do list."
    ),
    "promise_updates": (
        "What later calls say about earlier promises is ignored; a promise closes only when the "
        "advisor marks it."
    ),
    "speaker": "Quoted lead lines carry 'speaker not certain'.",
    "confirmed_summaries": "The option of anchoring a persona on a lead-confirmed summary is not offered.",
    "story_supported": (
        "The lead story is hidden and the lead page shows the call-by-call timeline; a separate run that "
        "writes the story from stored facts is tested before the story comes back."
    ),
    "story_what_changed": (
        "The lead story is hidden and the lead page shows the call-by-call timeline; a separate run that "
        "writes the story from stored facts is tested before the story comes back."
    ),
    "masking_names_left": (
        "Nothing goes to the model until masking is fixed and a new masking audit passes."
    ),
}

OWNER_DECISIONS = (
    "Whether arm A's persona agreement is good enough to launch, or which of the two causes (reading "
    "call by call, or low effort) to act on first.",
    "The persona rule question for leads that used to need a second reader, with the per-call and "
    "effort effects and the lists of leads that changed.",
    "For every failing measure, accept the consequence listed with it or hold the launch.",
    "Whether batching (up to 3 calls per model run) may be switched on.",
)


def _arm_records(folder: RunFolder, arm: str) -> list[dict[str, Any]]:
    return list(folder.lead_results(arm))


def _tokens(folder: RunFolder, arm: str) -> dict[str, int]:
    total: dict[str, int] = {}
    for line in read_jsonl(folder.runs_path(arm)):
        for k, v in (line.get("tokens") or {}).items():
            total[k] = total.get(k, 0) + int(v or 0)
    return total


def code_measures(
    sample: Mapping[str, Any],
    baseline: Mapping[str, Mapping[str, Any]],
    arms: Mapping[str, Sequence[Mapping[str, Any]]],
    marks: PassMarks,
) -> list[m.Measure]:
    stored = {lead: b.get("code") for lead, b in baseline.items()}
    a, b, batch = arms.get("A", []), arms.get("B", []), arms.get("batch", [])
    out: list[m.Measure] = []

    pairs_a, unread_a = m.persona_pairs(a, stored)
    counted_a = m.agreement([p for p in pairs_a if m.counted(p.stored)])
    out.append(
        m.Measure(
            "persona_agreement_a",
            "Arm A persona same as stored (counted-persona leads)",
            counted_a.n,
            counted_a.value,
            marks.persona_agreement,
            m.AT_LEAST,
            IF_FAILS["persona_agreement_a"],
            detail={
                "agree": counted_a.agree,
                "changed": m.changed_list(counted_a),
                "leads_not_read": unread_a,
            },
        )
    )

    pairs_b, unread_b = m.persona_pairs(b, stored)
    counted_b = m.agreement([p for p in pairs_b if m.counted(p.stored)])
    out.append(
        m.Measure(
            "per_call_effect",
            "Arm B (high effort, per call) persona same as stored",
            counted_b.n,
            counted_b.value,
            if_fails=IF_FAILS["per_call_effect"],
            detail={
                "agree": counted_b.agree,
                "changed": m.changed_list(counted_b),
                "leads_not_read": unread_b,
            },
        )
    )

    a_codes = {p.lead_id: p.new for p in pairs_a}
    effort = m.agreement(
        [m.PersonaPair(p.lead_id, a_codes[p.lead_id], p.new) for p in pairs_b if p.lead_id in a_codes]
    )
    out.append(
        m.Measure(
            "effort_effect",
            "Arm A (low) persona same as arm B (high) on the same leads",
            effort.n,
            effort.value,
            if_fails=IF_FAILS["effort_effect"],
            detail={
                "agree": effort.agree,
                "changed": [{"lead_id": p.lead_id, "low": p.stored, "high": p.new} for p in effort.changed],
            },
        )
    )

    groups = m.agreement([p for p in pairs_a if not m.counted(p.stored)])
    out.append(
        m.Measure(
            "groups_a",
            "Arm A: leads stored in a group (not counted) placed in the same group",
            groups.n,
            groups.value,
            detail={"agree": groups.agree, "changed": m.changed_list(groups)},
        )
    )

    q = m.quote_counts(a)
    out.append(
        m.Measure(
            "quote_pass_a",
            "Quotes verbatim after the code check (arm A)",
            q.checked,
            q.value,
            marks.quote_pass,
            m.AT_LEAST,
            IF_FAILS["quote_pass_a"],
            detail={"calls": q.calls, "passed": q.passed},
        )
    )

    # its own line: the stored read never had this source, so it is not set against the baseline
    g = m.assessed_gaps(a)
    out.append(
        m.Measure(
            "ai_assessed_gaps_a",
            "Skill gaps the AI assessed from the lead's words (arm A; new, not in the stored read)",
            g.kept,
            g.share,
            detail={
                "calls": g.calls,
                "calls_with_one": g.calls_with_one,
                "lead_side_gaps": g.lead_side,
                "dropped": dict(g.dropped),
            },
        )
    )

    # their own lines (prompt v6.2): the stored read never had advisor factors or notes on why a
    # lead has not enrolled, so they are reported, never set against the baseline
    f = m.advisor_factors(a)
    out.append(
        m.Measure(
            "advisor_factors_a",
            "Advisor factors per analysed call (arm A; new, not in the stored read)",
            f.kept,
            f.per_call,
            detail={
                "calls": f.calls,
                "calls_with_one": f.calls_with_one,
                "by_code": dict(f.by_code),
                "by_speaker": dict(f.by_speaker),
                "dropped": dict(f.dropped),
            },
        )
    )
    ne = m.not_enrolled_notes(a)
    out.append(
        m.Measure(
            "not_enrolled_a",
            "Leads with a note on why they have not enrolled (arm A; new, not in the stored read)",
            ne.leads_with_one,
            ne.share,
            detail={
                "leads": ne.leads,
                "written": ne.written,
                "by_side": dict(ne.by_side),
                "by_lead_reason": dict(ne.by_lead_reason),
                "by_advisor_reason": dict(ne.by_advisor_reason),
                "by_confidence": dict(ne.by_confidence),
                "dropped": dict(ne.dropped),
                "corrected": dict(ne.corrected),
            },
        )
    )

    obj = m.objection_counts(a, baseline)
    detail = {"calls": obj.calls, "stored": obj.stored, "found": obj.found, "matched": obj.matched}
    out.append(
        m.Measure(
            "objection_recall_a",
            "Stored objections found again on the same call (arm A)",
            obj.stored,
            obj.recall,
            marks.objection_recall,
            m.AT_LEAST,
            IF_FAILS["objection_recall_a"],
            detail=detail,
        )
    )
    out.append(
        m.Measure(
            "objection_precision_a",
            "Objections found that the stored read has on the same call (arm A)",
            obj.found,
            obj.precision,
            marks.objection_precision,
            m.AT_LEAST,
            IF_FAILS["objection_precision_a"],
            detail=detail,
        )
    )
    out.append(
        m.Measure(
            "outcome_agreement_a",
            "Objection outcome label same as stored (arm A)",
            obj.labelled_pairs,
            obj.outcome_agreement,
            marks.outcome_agreement,
            m.AT_LEAST,
            IF_FAILS["outcome_agreement_a"],
            detail={"agree": obj.labels_agree},
        )
    )

    qb = m.quote_counts(b)
    ob = m.objection_counts(b, baseline)
    out.append(
        m.Measure(
            "arm_b_reading",
            "Arm B for reference: quote pass rate and objection recall",
            qb.checked,
            qb.value,
            detail={
                "quote_pass": qb.value,
                "objection_recall": ob.recall,
                "objection_precision": ob.precision,
                "outcome_agreement": ob.outcome_agreement,
            },
        )
    )

    common = m.common_ready_calls(a, batch)
    single_q, batch_q = m.quote_counts(a, common), m.quote_counts(batch, common)
    single_o, batch_o = m.objection_counts(a, baseline, common), m.objection_counts(batch, baseline, common)
    qdiff = None if single_q.value is None or batch_q.value is None else batch_q.value - single_q.value
    odiff = None if single_o.recall is None or batch_o.recall is None else batch_o.recall - single_o.recall
    out.append(
        m.Measure(
            "batch_quote_pass",
            "Batches of calls against single calls: quote pass rate difference",
            len(common),
            qdiff,
            marks.batch_points,
            m.WITHIN,
            IF_FAILS["batch_quote_pass"],
            detail={"single": single_q.value, "batch": batch_q.value},
        )
    )
    out.append(
        m.Measure(
            "batch_objection_recall",
            "Batches of calls against single calls: objection recall difference",
            len(common),
            odiff,
            marks.batch_points,
            m.WITHIN,
            IF_FAILS["batch_objection_recall"],
            detail={"single": single_o.recall, "batch": batch_o.recall},
        )
    )
    wc = m.wrong_call(batch)
    out.append(
        m.Measure(
            "batch_wrong_call",
            "Batches: quotes kept under the wrong call",
            wc.quotes,
            None if wc.quotes == 0 else float(wc.not_in_own_call),
            0.0,
            m.WITHIN,
            IF_FAILS["batch_wrong_call"],
            detail={
                "not_in_own_call": wc.not_in_own_call,
                "also_in_another_call_of_the_batch": wc.also_in_other_call,
                "calls_without_masked_text": wc.unchecked_calls,
            },
        )
    )
    return out


def hand_measures(scores: Mapping[str, Any], marks: PassMarks) -> list[m.Measure]:
    """The hand-check measures from sheets/scores.json (see `sheets.score_sheets`)."""
    spec = (
        (
            "promise_precision",
            "Promises: a found promise is a real promise (hand check)",
            marks.promise_precision,
            m.AT_LEAST,
        ),
        (
            "promise_due_date",
            "Promises: the due date is right (hand check)",
            marks.promise_due_date,
            m.AT_LEAST,
        ),
        (
            "promise_updates",
            "Promise updates on later calls: right promise and status (hand check)",
            marks.promise_updates,
            m.AT_LEAST,
        ),
        ("speaker", "Quoted lead lines said by the lead (hand check)", marks.speaker, m.AT_LEAST),
        (
            "confirmed_summaries",
            "Lead-confirmed summaries really confirmed (hand check)",
            marks.confirmed_summaries,
            m.AT_LEAST,
        ),
        (
            "story_supported",
            "Lead story: nothing the calls do not support (hand check)",
            marks.story_supported,
            m.AT_LEAST,
        ),
        (
            "story_what_changed",
            "Lead story: 'what changed' right for its call (hand check)",
            marks.story_what_changed,
            m.AT_LEAST,
        ),
        (
            "masking_names_left",
            "Masking audit: share of calls with a name left (hand check)",
            marks.masking_names_left,
            m.UNDER,
        ),
    )
    out = []
    for key, label, mark, rule in spec:
        s = scores.get(key)
        if not isinstance(s, Mapping):
            continue
        out.append(
            m.Measure(
                key,
                label,
                int(s.get("checked", 0)),
                s.get("value"),
                mark,
                rule,
                IF_FAILS[key],
                by="hand",
                detail=dict(s),
            )
        )
    return out


def build_report(folder: RunFolder, marks: PassMarks, now: datetime | None = None) -> dict[str, Any]:
    sample = folder.sample()
    baseline = folder.baseline()["leads"]
    arms = {arm: _arm_records(folder, arm) for arm in ("A", "B", "batch")}
    measures = code_measures(sample, baseline, arms, marks)
    scores_path = folder.sheets_dir / "scores.json"
    if scores_path.is_file():
        measures += hand_measures(read_json(scores_path), marks)
    return {
        "format": REPORT_FORMAT,
        "run": folder.run,
        "created_at": (now or datetime.now(UTC)).isoformat(),
        "sample": {
            "spec": sample["spec"],
            "strata": sample["strata"],
            "groups": sample["groups"],
            "estimate": sample.get("estimate"),
        },
        "coverage": {
            arm: {**m.coverage(recs, len(sample["arms"][arm])), "run_tokens": _tokens(folder, arm)}
            for arm, recs in arms.items()
        },
        "measures": [x.record() for x in measures],
        "owner_decides": list(OWNER_DECISIONS),
    }


def _pct(value: Any, rule: str = m.AT_LEAST, key: str = "") -> str:
    if value is None:
        return "-"
    if key == "batch_wrong_call":
        return str(int(value))
    if rule == m.WITHIN:
        return f"{value * 100:+.1f} pts"
    return f"{value * 100:.1f}%"


def _mark(x: Mapping[str, Any]) -> str:
    if x["mark"] is None:
        return "-"
    if x["key"] == "batch_wrong_call":
        return "0"
    if x["rule"] == m.WITHIN:
        return f"within {x['mark'] * 100:.0f} pts"
    if x["rule"] == m.UNDER:
        return f"under {x['mark'] * 100:.1f}%"
    return f"at least {x['mark'] * 100:.0f}%"


def render_markdown(report: Mapping[str, Any]) -> str:
    lines = [
        f"# Quality gate report: run {report['run']}",
        "",
        f"Written {report['created_at']}. Private: lead ids only, no names, no text.",
        "",
        "## Measures",
        "",
        "| Measure | By | n | Value | Pass mark | Result |",
        "|---|---|---|---|---|---|",
    ]
    for x in report["measures"]:
        lines.append(
            f"| {x['label']} | {x['by']} | {x['n']} | {_pct(x['value'], x['rule'], x['key'])} | {_mark(x)} "
            f"| {x['result']} |"
        )
    lines += ["", "## If a measure fails", ""]
    for x in report["measures"]:
        if x["if_fails"]:
            flag = "FAILED: " if x["result"] == "fail" else ""
            lines.append(f"- {flag}{x['label']}: {x['if_fails']}")
    lines += ["", "## Leads whose persona changed", ""]
    for x in report["measures"]:
        changed = x["detail"].get("changed") if isinstance(x["detail"], Mapping) else None
        if changed:
            lines.append(f"### {x['label']} ({len(changed)})")
            lines.append("")
            for c in changed:
                pair = " -> ".join(str(v) for k, v in c.items() if k != "lead_id")
                lines.append(f"- {c['lead_id']}: {pair}")
            lines.append("")
    lines += ["## Coverage and tokens", ""]
    for arm, cov in report["coverage"].items():
        lines.append(
            f"- arm {arm}: {cov['leads_with_results']} of {cov['leads_sampled']} leads read; "
            f"calls {cov['calls_by_outcome']}; model runs {cov['model_runs']}; tokens {cov['run_tokens']}"
        )
        if cov["calls_not_analysed_by_reason"]:
            lines.append(f"  - calls not analysed: {cov['calls_not_analysed_by_reason']}")
    lines += ["", "## What the owner decides", ""]
    lines += [f"{i}. {text}" for i, text in enumerate(report["owner_decides"], start=1)]
    return "\n".join(lines) + "\n"


def write_report(folder: RunFolder, marks: PassMarks, now: datetime | None = None) -> dict[str, Any]:
    report = build_report(folder, marks, now)
    write_json(folder.report_json, report)
    write_text(folder.report_md, render_markdown(report))
    return report
