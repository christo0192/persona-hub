"""Renders the context the database built for one chat request into the prompt's data parts.

Input: the JSON of `worker.chat_context` (one lead's record, already masked by the analysis) and,
when it answered in time, the `group` of `worker.chat_group` (aggregate figures of enrolled leads
like this one, maybe with masked advisor-reply summaries of other leads).

Rules:
- Every line that may be cited starts with a ref, and the ref table kept here resolves it later
  (call ids come from the context JSON, never from the model): F lead facts, S story, C<n> a stored
  call, E<k> an earlier call that is not stored, I<k> an item, P<k> a promise, X<k> an objection
  exchange, N the why-not-enrolled assessment, G<k> a skill gap, A dials and activity, W<k> a group
  figure, B<k> playbook content. Earlier turns get no ref and may not be cited.
- No id of any kind is written into the prompt (keys named `id`, `*_id`, `*_ids` and `*_key` are
  never rendered).
- Every data part is wrapped in `<data-NONCE>` ... `</data-NONCE>`, the question in
  `<question-NONCE>`, the turns in `<turns-NONCE>`, with NONCE 8 random hex characters per run
  (always holding a letter, so it can never read as a digit run). Anything in the data that looks
  like one of these markers is rewritten first (`<data-` becomes `‹data-`), so data cannot close
  its block.
- The size budget: when the parts pass `max_chars`, lines are dropped in this order until they
  fit: items beyond the newest 20, earlier turns beyond 1, call summaries beyond the newest 6,
  exchanges beyond 5, items beyond 10, activity, playbook facts. Facts, the story, promises and
  the question are never dropped. Each drop is counted.
"""

from __future__ import annotations

import re
import secrets
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import TYPE_CHECKING, Any

from hub_worker.extraction.transcript import norm
from hub_worker.workdays import IST

if TYPE_CHECKING:
    from hub_worker.chat.passages import TxBlock

GROUP_LABEL = "Enrolled leads like this one"
PEER_LABEL = "How advisors answered this for similar enrolled leads (summary)"
EVIDENCE_KINDS = frozenset(
    ("facts", "story", "call", "earlier_call", "item", "promise", "exchange", "not_enrolled", "skill_gap",
     "activity", "transcript")
)  # fmt: skip
GROUP_KINDS = frozenset(("group", "playbook"))

_MARKER = re.compile(r"<(/?)(data|question|turns)-", re.IGNORECASE)
_WS = re.compile(r"\s+")
# refs, wherever they are written (the hay is lower case): their numbers never ground a fact
_REF_TOKEN = re.compile(r"\b(?:[CEIPXGWB]\d{1,3}|T\d{1,6}\.\d{1,3})\b", re.IGNORECASE)
_TEXT_MAX = 600  # any one text field, after the caps the database already applies


def new_nonce() -> str:
    """8 random hex characters with at least one letter."""
    while True:
        n = secrets.token_hex(4)
        if any(c.isalpha() for c in n):
            return n


def neutralise(text: str) -> str:
    """Rewrite anything that looks like a block marker, so data cannot open or close a block."""
    return _MARKER.sub(lambda m: f"‹{m.group(1)}{m.group(2)}-", text)


def _text(value: object, cap: int = _TEXT_MAX) -> str:
    """One line of data: neutralised, whitespace collapsed, cut to `cap` characters."""
    if value is None:
        return ""
    s = _WS.sub(" ", neutralise(str(value))).strip()
    return s if len(s) <= cap else s[: cap - 1].rstrip() + "…"


def _is_id_key(key: str) -> bool:
    return key == "id" or key.endswith(("_id", "_ids", "_key"))


def _when(value: object) -> datetime | date | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        if len(value) == 10:
            return date.fromisoformat(value)
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.astimezone(IST) if dt.tzinfo is not None else dt


def day_text(value: object, *, year: bool = True) -> str:
    """'2 Dec 2026' (or '2 Dec') for an ISO date or time; '' when it is not one."""
    d = _when(value)
    if d is None:
        return ""
    return f"{d.day} {d:%b}" + (f" {d.year}" if year else "")


def _share(value: object) -> str:
    if not isinstance(value, int | float) or isinstance(value, bool):
        return _text(value)
    pct = value * 100 if value <= 1 else value
    return f"{round(pct)}%"


def _scalar(key: str, value: object) -> str:
    if isinstance(value, bool):
        return "yes" if value else "no"
    if key.endswith("share") or key == "rate":
        return _share(value)
    if isinstance(value, str) and _when(value) is not None and len(value) >= 10:
        return day_text(value)
    if isinstance(value, float):
        return f"{value:g}"
    return _text(value, 200)


def describe(obj: Mapping[str, Any], skip: Iterable[str] = ()) -> str:
    """A dict as 'name: value; ...' with ids, nulls and nested values left out."""
    skipped = set(skip)
    out = []
    for k, v in obj.items():
        if isinstance(v, dict) and (v.get("label") or v.get("code")):
            v = v.get("label") or v.get("code")  # a coded value, e.g. {code, label}
        if k in skipped or _is_id_key(k) or v is None or isinstance(v, dict | list):
            continue
        shown = _scalar(k, v)
        if shown:
            out.append(f"{k.replace('_', ' ')}: {shown}")
    return "; ".join(out)


@dataclass(frozen=True)
class Ref:
    ref: str
    kind: str
    label: str
    call_id: str | None = None
    call_no: int | None = None
    call_started_at: str | None = None
    snippet_id: int | None = None
    minute: int | None = None  # a transcript ref: the minute of the call its passage starts at

    @property
    def evidence(self) -> bool:
        return self.kind in EVIDENCE_KINDS


@dataclass
class Rendered:
    """The data parts of one prompt, the ref table and what the answer checks need."""

    nonce: str
    parts: dict[str, str]  # NONCE TODAY REFS RECORD GROUP PLAYBOOK TURNS QUESTION
    refs: dict[str, Ref]
    hay: str  # normalised text of THIS lead's record that was sent (no refs, no markers), plus the question
    context_chars: int
    detail: dict[str, int]
    # normalised text of the group (W) and playbook (B) lines: grounds the what-worked text only
    # normalised text of the group (W) lines: other leads' figures and reply summaries; grounds
    # the what-worked text only
    hay_group: str = ""
    # normalised text of the approved playbook (B) lines: persona guidance, approved snippets and
    # program facts; grounds the answer, the next steps and citation reasons as well
    hay_playbook: str = ""
    dropped: Counter[str] = field(default_factory=Counter)
    over_budget: bool = False
    has_group: bool = False
    has_playbook: bool = False
    basis: dict[str, Any] | None = None
    # the transcript part, when one was rendered (prompt v2); None: no transcripts
    tx: TxBlock | None = None
    # the record's quotes (items, exchanges) and the question, one per line: with the sent
    # passages, what a quoted span in the answer may repeat
    hay_quotes: str = ""


@dataclass(frozen=True)
class _Keep:
    items: int | None = None
    turns: int | None = None
    summaries: int | None = None
    exchanges: int | None = None
    activity: bool = True
    facts: bool = True


# the drop order of the budget: (counted name, how the next render keeps less)
_DROPS: tuple[tuple[str, Callable[[_Keep], _Keep]], ...] = (
    ("items_beyond_20", lambda k: _replace(k, items=20)),
    ("turns_beyond_1", lambda k: _replace(k, turns=1)),
    ("summaries_beyond_6", lambda k: _replace(k, summaries=6)),
    ("exchanges_beyond_5", lambda k: _replace(k, exchanges=5)),
    ("items_beyond_10", lambda k: _replace(k, items=10)),
    ("activity", lambda k: _replace(k, activity=False)),
    ("playbook_facts", lambda k: _replace(k, facts=False)),
)


def _replace(k: _Keep, **kw: Any) -> _Keep:
    return _Keep(**{**k.__dict__, **kw})


def _list(value: object) -> list[dict[str, Any]]:
    return [x for x in value if isinstance(x, dict)] if isinstance(value, list) else []


def _dict(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


class _Builder:
    def __init__(self, context: Mapping[str, Any], group: Mapping[str, Any] | None, keep: _Keep) -> None:
        self.ctx = context
        self.group = group
        self.keep = keep
        self.refs: dict[str, Ref] = {}
        self.hay: list[str] = []
        self.hay_group: list[str] = []  # group (W) lines
        self.hay_playbook: list[str] = []  # playbook (B) lines
        self.counts: Counter[str] = Counter()  # lines left out by `keep`
        self._earlier: dict[str, str] = {}  # call id -> E ref
        self._call_no: dict[str, int] = {}

    # ------------------------------------------------------------ helpers
    def _line(self, ref: str | None, body: str) -> str:
        kind = ref[0] if ref else ""
        (self.hay_group if kind == "W" else self.hay_playbook if kind == "B" else self.hay).append(body)
        return f"{ref} · {body}" if ref else body

    def _call_words(self, call_id: object, call_no: object, started: object) -> tuple[str, str | None]:
        """('call 3', None) for a numbered call, ('an earlier call (12 Jul)', 'E1') otherwise."""
        no = _int(call_no)
        if no is None and isinstance(call_id, str):
            no = self._call_no.get(call_id)
        if no is not None:
            return f"call {no}", None
        if not isinstance(call_id, str) or not call_id:
            return "a call", None
        e = self._earlier.get(call_id)
        if e is None:
            e = f"E{len(self._earlier) + 1}"
            self._earlier[call_id] = e
            day = day_text(started, year=False)
            label = f"Earlier call, {day}" if day else "Earlier call"
            self.refs[e] = Ref(
                e, "earlier_call", label, call_id, None, started if isinstance(started, str) else None
            )
        day = day_text(started, year=False)
        return (f"an earlier call ({day}, {e})" if day else f"an earlier call ({e})"), e

    def _cited(
        self, ref: str, kind: str, label: str, call_id: object, call_no: object, started: object
    ) -> None:
        self.refs[ref] = Ref(ref, kind, label, **self._call_ref_fields(call_id, call_no, started))

    def _call_ref_fields(self, call_id: object, call_no: object, started: object) -> dict[str, Any]:
        no = _int(call_no)
        cid = call_id if isinstance(call_id, str) and call_id else None
        if no is None and cid is not None:
            no = self._call_no.get(cid)
        return {
            "call_id": cid,
            "call_no": no,
            "call_started_at": started if isinstance(started, str) else None,
        }

    # ------------------------------------------------------------ the record
    def facts(self) -> list[str]:
        lead = _dict(self.ctx.get("lead"))
        persona = _dict(self.ctx.get("persona"))
        self.refs["F"] = Ref("F", "facts", "Lead facts")
        lines = [self._line("F", describe(lead) or "no lead facts")]
        if persona:
            words = []
            if persona.get("name") or persona.get("code"):
                words.append(
                    f"persona: {_text(persona.get('name') or '', 80)} ({_text(persona.get('code'), 20)})"
                )
            if persona.get("suggested") or persona.get("suggested_name"):
                best = persona.get("suggested_name") or persona.get("suggested")
                words.append(f"best-fit persona: {_text(best, 80)}")
            if persona.get("reason"):
                words.append(f"why: {_text(persona.get('reason'), 300)}")
            if words:
                lines.append(self._line("F", "; ".join(words)))
        return lines

    def story(self) -> list[str]:
        story = _dict(self.ctx.get("story"))
        text = story.get("text") or story.get("situation")
        if not text:
            return []
        self.refs["S"] = Ref("S", "story", "Story so far")
        body = _text(text, 600)
        if story.get("what_changed"):
            body += f" What changed last: {_text(story['what_changed'], 240)}"
        if story.get("stale"):
            body += " (may be out of date)"
        return [self._line("S", body)]

    def calls(self) -> list[str]:
        lines = []
        calls = _list(self.ctx.get("calls"))
        for c in calls:
            no, cid = _int(c.get("call_no")), c.get("call_id")
            if no is not None and isinstance(cid, str):
                self._call_no[cid] = no
        for i, c in enumerate(calls):
            no = _int(c.get("call_no"))
            started = c.get("started_at")
            day = day_text(started)
            if no is None:
                words, ref = self._call_words(c.get("call_id"), None, started)
                head = [words]
            else:
                ref = f"C{no}"
                short = day_text(started, year=False)
                label = f"Call {no}, {short}" if short else f"Call {no}"
                self._cited(ref, "call", label, c.get("call_id"), no, started)
                head = [f"call {no}"]
            if day:
                head.append(day)
            ms = _int(c.get("duration_ms"))
            if ms is not None:
                head.append(f"{max(1, round(ms / 60000))} min")
            if c.get("connected") is not None:
                head.append("connected" if c.get("connected") else "not connected")
            if c.get("by_asker"):
                head.append("your call")
            body = ", ".join(head)
            summary = c.get("summary")
            if summary:
                if self.keep.summaries is not None and i >= self.keep.summaries:
                    self.counts["summaries_beyond_6"] += 1
                else:
                    body += f" — summary: {_text(summary, 200)}"
            lines.append(self._line(ref, body))
        return lines

    def items(self) -> list[str]:
        items = _list(self.ctx.get("items"))
        items.sort(key=lambda x: str(x.get("call_started_at") or ""), reverse=True)  # newest first
        limit = self.keep.items
        if limit is not None and len(items) > limit:
            self.counts["items_beyond_20" if limit == 20 else "items_beyond_10"] += len(items) - limit
            items = items[:limit]
        lines = []
        for k, it in enumerate(items, 1):
            ref = f"I{k}"
            words, _ = self._call_words(it.get("call_id"), it.get("call_no"), it.get("call_started_at"))
            label = _text(it.get("label") or it.get("category") or it.get("kind"), 80)
            where = words.split(" (")[0]
            self._cited(ref, "item", f"Said on {where}: {label}", it.get("call_id"), it.get("call_no"),
                        it.get("call_started_at"))  # fmt: skip
            body = f"{words} · {_text(it.get('kind'), 30)} · {label}"
            if it.get("what"):
                body += f": {_text(it['what'], 200)}"
            if it.get("quote"):
                body += f' | quote: "{_text(it["quote"], 240)}"'
            extra = [
                x for x in (_text(it.get("source"), 30), "main point" if it.get("is_primary") else "") if x
            ]
            if extra:
                body += f" ({', '.join(extra)})"
            lines.append(self._line(ref, body))
        return lines

    def promises(self) -> list[str]:
        lines = []
        for k, p in enumerate(_list(self.ctx.get("promises")), 1):
            ref = f"P{k}"
            what = _text(p.get("what"), 200)
            label = f"Promise: {_text(p.get('what'), 60)}"
            self._cited(ref, "promise", label, p.get("call_id"), p.get("call_no"), None)
            head = [_text(p.get("state"), 30)]
            if p.get("due"):
                head.append(f"due {day_text(p.get('due'))}")
            if p.get("made_by"):
                head.append(f"made by {_text(p.get('made_by'), 30)}")
            head = [x for x in head if x]
            words, _ = self._call_words(p.get("call_id"), p.get("call_no"), None)
            body = f"{', '.join(head)} on {words}: {what}"
            if p.get("mark"):
                body += f" (marked: {_text(p['mark'], 30)})"
            lines.append(self._line(ref, body))
        return lines

    def exchanges(self) -> list[str]:
        ex = _list(self.ctx.get("exchanges"))
        limit = self.keep.exchanges
        if limit is not None and len(ex) > limit:
            self.counts["exchanges_beyond_5"] += len(ex) - limit
            ex = ex[:limit]
        lines = []
        for k, x in enumerate(ex, 1):
            ref = f"X{k}"
            words, _ = self._call_words(x.get("call_id"), x.get("call_no"), x.get("call_started_at"))
            label = _text(x.get("label") or x.get("objection_theme"), 80)
            where = words.split(" (")[0]
            self._cited(ref, "exchange", f"Objection on {where}: {label}", x.get("call_id"), x.get("call_no"),
                        x.get("call_started_at"))  # fmt: skip
            body = f"{words} · objection: {label}"
            if x.get("lead_quote"):
                body += f' | lead said: "{_text(x["lead_quote"], 240)}"'
            if x.get("advisor_reply_summary"):
                body += f" | advisor reply (summary): {_text(x['advisor_reply_summary'], 300)}"
            if x.get("outcome"):
                body += f" | outcome: {_text(x['outcome'], 30)}"
            lines.append(self._line(ref, body))
        return lines

    def not_enrolled(self) -> list[str]:
        ne = _dict(self.ctx.get("not_enrolled"))
        if not ne:
            return []
        self.refs["N"] = Ref("N", "not_enrolled", "AI assessment: what is holding them back")
        reasons = ne.get("reasons") or ne.get("reason_labels") or []
        reasons_text = (
            ", ".join(_text(r, 80) for r in reasons if isinstance(r, str))
            if isinstance(reasons, list)
            else ""
        )
        body = describe(ne, skip=("reasoning",))
        if reasons_text:
            body = f"{body}; reasons: {reasons_text}" if body else f"reasons: {reasons_text}"
        if ne.get("reasoning"):
            body += f" | reasoning: {_text(ne['reasoning'], 400)}"
        lines = [self._line("N", body or "assessment present")]
        factors = _list(ne.get("advisor_factors") or self.ctx.get("advisor_factors"))
        for f in factors[:6]:
            body = "advisor factor: " + describe(f, skip=("what",))
            if f.get("what"):
                body += f" — {_text(f.get('what'), 200)}"
            lines.append(self._line("N", body))
        return lines

    def skill_gaps(self) -> list[str]:
        sg = _dict(self.ctx.get("skill_gaps"))
        gaps = _list(sg.get("gaps"))
        lines = []
        if sg.get("agreement") is not None:
            lines.append(self._line(None, f"skill gaps, agreement: {_text(sg['agreement'], 40)}"))
        for k, g in enumerate(gaps[:6], 1):
            ref = f"G{k}"
            label = _text(g.get("label") or g.get("category"), 80)
            self.refs[ref] = Ref(ref, "skill_gap", f"Skill gap: {label}")
            body = describe(g, skip=("what", "label", "category"))
            body = f"{label} ({body})" if body else label
            if g.get("what"):
                body += f": {_text(g['what'], 200)}"
            lines.append(self._line(ref, body))
        return lines

    def activity(self) -> list[str]:
        dials = _dict(self.ctx.get("dials"))
        acts = _list(self.ctx.get("activity"))
        if not self.keep.activity and acts:
            self.counts["activity"] += len(acts)
            acts = []
        if not dials and not acts:
            return []
        self.refs["A"] = Ref("A", "activity", "Calls dialled and activity")
        lines = []
        if dials:
            lines.append(self._line("A", "dials: " + describe(dials)))
        for a in acts[:8]:
            words = [
                x
                for x in (
                    day_text(a.get("occurred_at")),
                    _text(a.get("kind"), 30),
                    _text(a.get("title"), 160),
                )
                if x
            ]
            lines.append(self._line("A", " · ".join(words)))
        return lines

    def record(self) -> str:
        today = _when(self.ctx.get("today"))
        sections: list[tuple[str, list[str]]] = [
            ("Lead facts", self.facts()),
            ("Story so far", self.story()),
            ("Calls (newest first)", self.calls()),
            ("Promises", self.promises()),
            ("What the lead said (newest first)", self.items()),
            ("Objections and replies", self.exchanges()),
            ("Why not enrolled yet (AI assessment)", self.not_enrolled()),
            ("Skill gaps", self.skill_gaps()),
            ("Dials and activity", self.activity()),
        ]
        earlier = []
        for e in self._earlier.values():
            day = day_text(self.refs[e].call_started_at)
            earlier.append(
                self._line(e, "an earlier call that is not stored here" + (f", {day}" if day else ""))
            )
        if earlier:
            sections.insert(3, ("Earlier calls", earlier))
        out = []
        if today is not None:
            out.append(f"Today: {day_text(self.ctx.get('today'))}")
        for title, lines in sections:
            if lines:
                out.append(f"## {title}")
                out.extend(lines)
        return "\n".join(out)

    # ------------------------------------------------------------ group and playbook
    def group_lines(self) -> list[str]:
        g = _dict(self.group)
        if not g:
            return []
        lines = []
        n = 0

        def add(body: str, label: str = GROUP_LABEL) -> None:
            nonlocal n
            if not body:
                return
            n += 1
            ref = f"W{n}"
            self.refs[ref] = Ref(ref, "group", label)
            lines.append(self._line(ref, body))

        basis = _dict(g.get("basis"))
        if basis:
            add("basis: " + describe(basis))
        for k, v in g.items():
            if k in ("basis", "peer_replies") or _is_id_key(k) or v is None:
                continue
            name = k.replace("_", " ")
            if isinstance(v, list):
                for row in _list(v):
                    add(f"{name}: {describe(row)}")
            elif isinstance(v, dict):
                add(f"{name}: {describe(v)}")
            else:
                add(f"{name}: {_scalar(k, v)}")
        for r in _list(g.get("peer_replies")):
            theme = _text(r.get("theme_label") or r.get("theme_code"), 80)
            add(f"{theme}: {_text(r.get('reply_summary'), 300)}", PEER_LABEL)
        return lines

    def playbook_lines(self) -> list[str]:
        pb = _dict(self.ctx.get("playbook"))
        if not pb:
            return []
        persona = _dict(self.ctx.get("persona"))
        who = _text(pb.get("persona_name") or persona.get("name") or pb.get("persona_code") or "persona", 60)
        lines = []
        n = 0

        def add(body: str, label: str, snippet_id: int | None = None) -> None:
            nonlocal n
            if not body:
                return
            n += 1
            ref = f"B{n}"
            self.refs[ref] = Ref(ref, "playbook", f"Playbook: {label}", snippet_id=snippet_id)
            lines.append(self._line(ref, body))

        for key, title in (("how_to_sell", "how to sell"), ("discovery_questions", "discovery questions"),
                           ("confirm_by_asking", "confirm by asking")):  # fmt: skip
            v = pb.get(key)
            if isinstance(v, list):
                text = " / ".join(_text(x, 300) for x in v[:5] if isinstance(x, str))
            else:
                text = _text(v, 400) if v else ""
            if text:
                add(f"{title}: {text}", who)
        facts: list[dict[str, Any]] = []
        for s in _list(pb.get("snippets")):
            trigger = _text(s.get("trigger_label") or s.get("trigger_code") or who, 80)
            sid = _int(s.get("snippet_id") if "snippet_id" in s else s.get("id"))
            add(f"approved line for {trigger}: {_text(s.get('text'), 400)}", trigger, sid)
            facts.extend(_list(s.get("facts")))
        facts.extend(_list(pb.get("facts") or pb.get("program_facts")))
        if facts and not self.keep.facts:
            self.counts["playbook_facts"] += len(facts)
            facts = []
        for f in facts:
            add(f"program fact: {_text(f.get('text') or f.get('fact'), 300)}", "program fact")
        for a in _list(pb.get("approaches")):
            add(f"approach: {describe(a)}", who)
        return lines

    # ------------------------------------------------------------ turns
    def turns(self) -> tuple[list[str], int]:
        turns = _list(self.ctx.get("turns"))
        limit = self.keep.turns
        if limit is not None and len(turns) > limit:
            self.counts["turns_beyond_1"] += len(turns) - limit
            turns = turns[-limit:] if limit else []
        out = []
        for t in turns:
            answer = t.get("answer")
            if isinstance(answer, dict):
                answer = answer.get("text")
            answer = answer if answer is not None else t.get("answer_text")
            out.append(f"Q: {_text(t.get('question'), 600)}")
            out.append(f"A: {_text(answer, 600)}")
        return out, len(turns)


def _wrap(tag: str, nonce: str, body: str) -> str:
    return f"<{tag}-{nonce}>\n{body}\n</{tag}-{nonce}>"


def _ref_summary(refs: Mapping[str, Ref]) -> str:
    """The refs that may be cited, compactly ('F, S, C1-C6, I1-I20, ...'); no data."""
    groups: dict[str, list[int]] = {}
    singles: list[str] = []
    transcript = any(r.startswith("T") for r in refs)
    for r in refs:
        if r.startswith("T"):
            continue
        if r[1:].isdigit():
            groups.setdefault(r[0], []).append(int(r[1:]))
        else:
            singles.append(r)
    out = list(singles)
    for letter in "CEIPXGWB":
        nums = sorted(groups.get(letter, []))
        if not nums:
            continue
        if letter == "C" or nums != list(range(nums[0], nums[-1] + 1)):
            out.append(", ".join(f"{letter}{x}" for x in nums))
        else:
            out.append(f"{letter}{nums[0]}" if len(nums) == 1 else f"{letter}{nums[0]} to {letter}{nums[-1]}")
    text = (
        "Record refs (citations): "
        + ", ".join(x for x in out if x[0] not in "WB")
        + "\nGroup and playbook refs (what_worked only): "
        + (", ".join(x for x in out if x[0] in "WB") or "none")
    )
    if transcript:
        text += "\nTranscript refs (citations): T<call>.<n>, as written on each passage"
    return text


def _build(context: Mapping[str, Any], group: Mapping[str, Any] | None, question: str, keep: _Keep,
           nonce: str, tx: TxBlock | None = None) -> tuple[Rendered, Counter[str]]:  # fmt: skip
    b = _Builder(context, group, keep)
    record = b.record()
    group_lines = b.group_lines()
    playbook_lines = b.playbook_lines()
    turn_lines, _ = b.turns()
    q = _text(question, 600)
    if tx is not None:
        b.refs.update(tx.refs)
    parts = {
        "NONCE": nonce,
        "TODAY": day_text(context.get("today")) or _text(context.get("today"), 20),
        "REFS": _ref_summary(b.refs),
        "RECORD": _wrap("data", nonce, record),
        "GROUP": _wrap("data", nonce, "\n".join(group_lines) if group_lines else "(no group figures)"),
        "PLAYBOOK": _wrap("data", nonce, "\n".join(playbook_lines) if playbook_lines else "(no playbook)"),
        "TURNS": _wrap("turns", nonce, "\n".join(turn_lines) if turn_lines else "(none)"),
        "QUESTION": _wrap("question", nonce, q),
        # filled only by prompt v2; a v1 template has no such placeholder and never shows it
        "TRANSCRIPTS": _wrap("data", nonce, tx.text if tx is not None else "(no call transcripts)"),
    }
    size = sum(len(parts[k]) for k in ("REFS", "RECORD", "GROUP", "PLAYBOOK", "TURNS", "QUESTION"))
    hay = _REF_TOKEN.sub(" ", norm(" ".join([*b.hay, q, *(tx.sent if tx is not None else [])])))
    g = _dict(group)
    basis = _dict(g.get("basis")) or None
    leads = _int(g.get("leads")) or (_int(basis.get("leads")) if basis else None)
    detail = {
        "calls": len(_list(context.get("calls"))),
        "items": len(_list(context.get("items"))),
        "promises": len(_list(context.get("promises"))),
    }
    if group_lines and leads:
        detail["group_leads"] = leads
    rendered = Rendered(
        nonce=nonce, parts=parts, refs=b.refs, hay=hay, context_chars=size, detail=detail,
        hay_group=_REF_TOKEN.sub(" ", norm(" ".join(b.hay_group))),
        hay_playbook=_REF_TOKEN.sub(" ", norm(" ".join(b.hay_playbook))),
        has_group=bool(group_lines), has_playbook=bool(playbook_lines), basis=basis, tx=tx,
        hay_quotes=_record_quotes(context, q),
    )  # fmt: skip
    return rendered, b.counts


def _record_quotes(context: Mapping[str, Any], question: str) -> str:
    """The record's quotes (items, exchanges) and the question, one per line, so no quoted span
    can be matched across two of them."""
    quotes = [str(x.get("quote")) for x in _list(context.get("items")) if x.get("quote")]
    quotes += [str(x.get("lead_quote")) for x in _list(context.get("exchanges")) if x.get("lead_quote")]
    return "\n".join([*quotes, question])


def render(
    context: Mapping[str, Any],
    question: str,
    *,
    group: Mapping[str, Any] | None = None,
    max_chars: int = 24_000,
    nonce: str | None = None,
    transcripts: TxBlock | None = None,
) -> Rendered:
    """The prompt parts for one request, inside the budget (see the module's rules). With
    `transcripts` (prompt v2) the transcript part is filled and its refs join the table; it has
    its own budget, so `max_chars` bounds the record parts alone."""
    nonce = nonce or new_nonce()
    keep = _Keep()
    rendered, _ = _build(context, group, question, keep, nonce, transcripts)
    dropped: Counter[str] = Counter()
    for name, step in _DROPS:
        if rendered.context_chars <= max_chars:
            break
        keep = step(keep)
        rendered, counts = _build(context, group, question, keep, nonce, transcripts)
        if counts[name]:
            dropped[name] = counts[name]
    rendered.dropped = dropped
    rendered.over_budget = rendered.context_chars > max_chars
    return rendered
