"""Invented chat data and fakes for the chat tests: a context shaped like worker.chat_context's
answer, a group shaped like worker.chat_group's, a store that keeps everything in memory and a
model runner that answers from a script. Nothing here is real data."""

from __future__ import annotations

import copy
import json
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from hub_worker.chat.prompt import ChatPrompt
from hub_worker.masking import Masker, MaskWords
from hub_worker.model_runner import RunResult, RunStatus

EXAMPLE_DIR = Path(__file__).resolve().parents[1] / "private.example"

CALL_A = "00TCHATCALLAAAA01"
CALL_B = "00TCHATCALLBBBB02"
CALL_OLD = "00TCHATCALLOLD003"
ITEM_ID = 7_654_321
SNIPPET_ID = 4242
FACT_ID = 5151
PROMISE_KEY = "pk-zz-unique-key"

CONTEXT: dict[str, Any] = {
    "today": "2026-12-09",
    "lead": {
        "status_bucket": "fu",
        "lead_status": "Follow up",
        "stage": "followup",
        "enrolled": False,
        "prior_customer": False,
        "entry_date": "2026-11-20",
        "sale_date": None,
        "experience_band": "3-5 years",
        "role_domain": "testing",
        "course": "Course Alpha",
        "channel": "webinar",
        "calls_dialled": 6,
        "calls_connected": 3,
        "first_call_at": "2026-11-21T05:00:00+00:00",
        "last_call_at": "2026-12-02T04:32:00+00:00",
        "last_connected_at": "2026-12-02T04:32:00+00:00",
        "followup_on": "2026-12-10",
        "recontact_on": None,
        "todo_state": "promise_open",
        "todo_reason": "promise_due_today",
        "promise_due": "2026-12-09",
        "asker_is_owner": True,
    },
    "persona": {
        "code": "P03",
        "name": "Invented Persona Three",
        "suggested": None,
        "suggested_name": None,
        "reason": "Talks mostly about a stalled role.",
    },
    "story": {
        "text": "The lead wants to move to a new role and worries about the fee.",
        "what_changed": "Asked for the fee plan.",
        "as_of_call_id": CALL_B,
        "stale": False,
        "situation": None,
    },
    "calls": [
        {
            "call_id": CALL_B,
            "call_no": 3,
            "started_at": "2026-12-02T04:32:00+00:00",
            "duration_ms": 840000,
            "connected": True,
            "by_asker": True,
            "summary": "Discussed the fee plan; lead asked for 45,000 in parts.",
        },
        {
            "call_id": CALL_A,
            "call_no": 2,
            "started_at": "2026-11-25T06:00:00+00:00",
            "duration_ms": 300000,
            "connected": True,
            "by_asker": False,
            "summary": "First real talk about goals.",
        },
    ],
    "items": [
        {
            "item_id": ITEM_ID,
            "call_id": CALL_B,
            "call_no": 3,
            "call_started_at": "2026-12-02T04:32:00+00:00",
            "kind": "objection",
            "category": "OBJ_C01",
            "label": "Fee too high",
            "what": "Worried about the fee",
            "quote": "the fee is a lot for me right now",
            "source": "stated",
            "is_primary": True,
        },
        {
            "item_id": ITEM_ID + 1,
            "call_id": CALL_OLD,
            "call_no": None,
            "call_started_at": "2026-07-12T05:00:00+00:00",
            "kind": "motivation",
            "category": "MOT_C02",
            "label": "Career growth",
            "what": "Wants a better role",
            "quote": None,
            "source": "stated",
            "is_primary": False,
        },
    ],
    "promises": [
        {
            "promise_key": PROMISE_KEY,
            "made_by": "advisor",
            "what": "Send the fee plan",
            "due": "2026-12-09",
            "state": "open",
            "mark": None,
            "call_id": CALL_B,
            "call_no": 3,
        },
    ],
    "exchanges": [
        {
            "objection_theme": "OBJ_C01",
            "label": "Fee too high",
            "lead_quote": "it is too costly",
            "advisor_reply_summary": "Explained the part payment option.",
            "outcome": "advanced",
            "call_id": CALL_B,
            "call_no": 3,
        },
    ],
    "not_enrolled": {
        "state": "assessed",
        "side": "lead",
        "lead_reason": {"code": "OBJ_C01", "label": "Fee too high"},
        "advisor_reason": None,
        "reasoning": "The fee is the main blocker.",
        "confidence": "medium",
        "stale": False,
        "advisor_factors": [],
    },
    "skill_gaps": {
        "agreement": "agree",
        "gaps": [
            {
                "status": "stated",
                "category": "GAP_C01",
                "label": "System design",
                "source": "stated",
                "what": "Unsure about design rounds",
            }
        ],
    },
    "dials": {"listed": 6, "last_dial_at": "2026-12-02T04:30:00+00:00", "dialled_7d": 2, "connected_7d": 1},
    "activity": [
        {"kind": "status_change", "occurred_at": "2026-12-01T10:00:00+00:00", "title": "Moved to follow up"}
    ],
    "playbook": {
        "persona_code": "P03",
        "best_fit": False,
        "how_to_sell": ["Lead with the outcome."],
        "discovery_questions": ["What would change for you?"],
        "confirm_by_asking": "Ask what the next step is for them.",
        "snippets": [
            {
                "snippet_id": SNIPPET_ID,
                "trigger_kind": "objection",
                "trigger_code": "OBJ_C01",
                "trigger_label": "Fee too high",
                "text": "Offer the part payment plan.",
                "facts": [{"fact_id": FACT_ID, "topic": "fees", "text": "Part payment is in three parts."}],
            }
        ],
        "approaches": [],
    },
    "turns": [{"question": "What did we promise?", "answer": "To send the fee plan (P1)."}],
}

GROUP: dict[str, Any] = {
    "basis": {
        "kind": "persona_experience",
        "persona_code": "P03",
        "best_fit": False,
        "experience_band": "3-5 years",
        "role_domain": None,
        "leads": 46,
    },
    "leads": 46,
    "median_connected_calls_before_sale": 3.0,
    "median_days_entry_to_sale": 21.0,
    "objections": [
        {"code": "OBJ_C01", "label": "Fee too high", "leads": 23, "share": 0.5, "advanced_share": 0.6}
    ],
    "motivations": [{"code": "MOT_C02", "label": "Career growth", "leads": 30, "share": 0.65}],
    "pains": [],
    "own": [
        {
            "kind": "objection",
            "code": "OBJ_C01",
            "label": "Fee too high",
            "leads": 23,
            "share": 0.5,
            "advanced_share": 0.6,
            "all_share": 0.45,
        }
    ],
}


def context(**over: Any) -> dict[str, Any]:
    c = copy.deepcopy(CONTEXT)
    c.update(over)
    return c


def masker() -> Masker:
    return Masker(MaskWords.load(EXAMPLE_DIR))


def prompt() -> ChatPrompt:
    return ChatPrompt.load(EXAMPLE_DIR)


def answer(**over: Any) -> str:
    a: dict[str, Any] = {
        "answer": "On call 3 you promised to send the fee plan. It is due today.",
        "not_in_record": False,
        "citations": [{"ref": "P1", "why": "the promise"}, {"ref": "C3", "why": "where it was made"}],
        "what_worked": None,
        "next_steps": ["Send the fee plan today."],
        "coverage": "full",
        "confidence": "high",
    }
    a.update(over)
    return json.dumps(a)


def ok_result(text: str, items: dict[str, int] | None = None, seconds: float = 12.0) -> RunResult:
    usage = {
        "input_tokens": 7000,
        "cached_input_tokens": 100,
        "output_tokens": 300,
        "reasoning_output_tokens": 50,
    }
    return RunResult(
        RunStatus.OK, text, usage, 1, seconds, "ok", items or {"agent_message": 1, "reasoning": 1}
    )


class FakeConn:
    closed = False

    def close(self) -> None:
        self.closed = True

    def __enter__(self) -> FakeConn:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


class FakeStore:
    """An in-memory stand-in for the worker's chat functions."""

    def __init__(
        self,
        claims: list[dict[str, Any]] | None = None,
        ctx: dict[str, Any] | None = None,
        group: dict[str, Any] | Exception | None = None,
    ) -> None:
        self.claims = list(claims or [])
        self.ctx: dict[str, Any] | None = context() if ctx is None else ctx
        self.group_answer = group
        self.calls: list[tuple[Any, ...]] = []
        self.finished: list[dict[str, Any]] = []
        self.questions: list[str] = []
        self.statuses: list[dict[str, Any]] = []
        self.heartbeats: list[tuple[str | None, dict[str, Any] | None]] = []
        self.held = True
        self.paused: datetime | None = None
        self.pauses: list[datetime] = []
        self.lock = threading.Lock()

    def claim(self, conn: Any, worker_id: str, lease_s: int, queue_max_s: int) -> dict[str, Any] | None:
        self.calls.append(("claim", lease_s, queue_max_s))
        return self.claims.pop(0) if self.claims else None

    def set_question(self, conn: Any, request_id: int, worker_id: str, question: str) -> bool:
        self.questions.append(question)
        return self.held

    def context(
        self, conn: Any, request_id: int, worker_id: str, opts: dict[str, Any]
    ) -> dict[str, Any] | None:
        self.calls.append(("context", opts))
        return copy.deepcopy(self.ctx) if self.ctx is not None else None

    def group(
        self, conn: Any, request_id: int, worker_id: str, opts: dict[str, Any], timeout_s: float
    ) -> dict[str, Any] | None:
        self.calls.append(("group", opts, timeout_s))
        if isinstance(self.group_answer, Exception):
            raise self.group_answer
        return copy.deepcopy(self.group_answer)

    def heartbeat(
        self,
        conn: Any,
        request_id: int,
        worker_id: str,
        lease_s: int,
        progress: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> bool:
        with self.lock:
            self.heartbeats.append((progress, detail))
        return self.held

    def finish(
        self,
        conn: Any,
        request_id: int,
        worker_id: str,
        state: str,
        answer: dict[str, Any] | None,
        fail_reason: str | None,
        run: dict[str, Any],
    ) -> bool:
        if not self.held:
            return False
        self.finished.append(
            {
                "request_id": request_id,
                "state": state,
                "answer": answer,
                "fail_reason": fail_reason,
                "run": run,
            }
        )
        return True

    def paused_until(self, conn: Any) -> datetime | None:
        return self.paused

    def pause(self, conn: Any, until: datetime) -> None:
        self.pauses.append(until)

    def put_status(self, conn: Any, detail: dict[str, Any]) -> None:
        with self.lock:
            self.statuses.append(detail)


class FakeModel:
    """Answers each run from `results` (one per run; the last repeats). `on_run` sees the prompt."""

    def __init__(self, *results: RunResult, on_run: Callable[[str], None] | None = None) -> None:
        self.results = list(results)
        self.prompts: list[str] = []
        self.on_run = on_run
        self.terminated = 0

    def run(self, prompt: str, *, max_attempts: int | None = None) -> RunResult:
        self.prompts.append(prompt)
        if self.on_run is not None:
            self.on_run(prompt)
        return self.results.pop(0) if len(self.results) > 1 else self.results[0]

    def terminate_all(self) -> int:
        self.terminated += 1
        return 0


def utc(y: int, mo: int, d: int, h: int = 0, mi: int = 0) -> datetime:
    return datetime(y, mo, d, h, mi, tzinfo=UTC)
