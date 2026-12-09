"""The lead chat's settings (HUB_CHAT and HUB_CHAT_*).

Every value is checked against its range always, so a typo shows at start-up even while chat is
off. With HUB_CHAT=on the cross-checks run too, and a failure stops the process:
- HUB_JOB_SLOTS + HUB_CHAT_SLOTS at most 5 (the model gate runs at most 6 processes and a limit
  reading takes one);
- the weekly limit floor is on (HUB_MODEL_WEEKLY_MIN_LEFT_PCT above 0): chat never runs without it;
- the lease outlasts one model run by at least 20 seconds, and the heartbeat comes inside it;
- the last claim falls inside the working window;
With HUB_CHAT off no private file is needed. With HUB_CHAT=on and the private prompt
`chat_prompt_v1.txt` missing or malformed, the worker does NOT stop (that would take analysis and
the facts sync down with it): `prompt_problem` holds the reason, chat stays disabled, the status
row says so, /healthz warns `chat_prompt_invalid`, and `--check` exits non-zero.

The call transcripts (HUB_CHAT_TX and HUB_CHAT_TX_*): with HUB_CHAT_TX=on answers may read the
lead's stored transcript passages, the analysis hands masked texts to the store, and a question
may fetch missing calls from BigQuery on chat's own allowance (HUB_BQ_CHAT_DAY_MAX_BYTES, read by
sources.settings); the database flag `chat_transcripts` switches each part. The private prompt
`chat_prompt_v2.txt` is needed: missing or malformed, `tx_problem` holds the reason and chat goes
on with v1 and no transcripts (never a refusal to start); `--check` fails on it.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import time as dtime
from typing import TYPE_CHECKING, Any

from hub_worker.config import ConfigError, _float, _get, _int
from hub_worker.private_content import PrivateContentError

if TYPE_CHECKING:
    from hub_worker.config import Settings

TOOL_ITEMS = ("refuse", "count")
MAX_MODEL_SLOTS = 5  # the model gate runs 6 processes; one is kept for limit readings
TX_FILL_LEASE_S = 300  # the database's fill lease (worker.chat_tx_plan), never extended


@dataclass(frozen=True)
class ChatSettings:
    on: bool = False
    slots: int = 1
    every_s: float = 2.0
    timeout_s: float = 120.0
    max_attempts: int = 1
    lease_s: int = 180
    heartbeat_s: float = 30.0
    queue_max_s: int = 180
    last_claim_min: int = 3
    day_max: int = 100
    user_day_max: int = 20
    queue_max: int = 20
    context_max_chars: int = 24_000
    turns: int = 3
    keep_days: int = 30
    cohort_min: int = 30
    cell_min: int = 10
    group_timeout_s: float = 8.0
    tool_items: str = "refuse"  # refuse: a run with a tool item fails; count: recorded only
    # HUB_CHAT=on but the prompt file is missing or malformed: the reason. The worker then runs
    # with chat disabled (and says so) instead of refusing to start; `--check` fails on it.
    prompt_problem: str | None = None
    # the call transcripts (see the module text)
    tx_on: bool = False  # HUB_CHAT_TX
    tx_max_chars: int = 10_000  # passage budget of one prompt
    tx_whole_max_chars: int = 12_000  # the whole stored story is sent when at most this long (0: never)
    tx_record_give: int = 3_000  # record characters given up when transcripts are rendered
    tx_per_call: int = 3  # passages per call unless the call is named
    tx_passage_chars: int = 1_200  # target passage size when a call is stored
    tx_search_max_chars: int = 60_000  # passage text one read returns
    tx_fill_max_calls: int = 40  # calls one fill fetches
    tx_fill_max_chars: int = 400_000  # raw characters one fill masks
    tx_fetch_timeout_s: float = 60.0  # one BigQuery query of a fill
    tx_query_max_bytes: int = 700_000_000  # one fill query's dry run (and per-query cap)
    tx_wait_s: float = 90.0  # waiting for another request's fill of the same lead
    tx_fill_timeout_s: float = 120.0  # one fill, whole (under the fill lease and the request lease)
    # HUB_CHAT_TX=on but prompt v2 is missing or malformed: the reason (chat runs on v1, no transcripts)
    tx_problem: str | None = None

    @property
    def usable(self) -> bool:
        """On, and its prompt loads."""
        return self.on and self.prompt_problem is None

    @property
    def tx_usable(self) -> bool:
        """Chat is usable, HUB_CHAT_TX is on and prompt v2 loads."""
        return self.usable and self.tx_on and self.tx_problem is None

    def last_claim(self, work_stop: dtime) -> dtime:
        """No claim at or after this time of day (IST): `last_claim_min` before the stop."""
        minutes = max(0, work_stop.hour * 60 + work_stop.minute - self.last_claim_min)
        return dtime(minutes // 60, minutes % 60)

    def context_opts(self) -> dict[str, int]:
        """`p_opts` of worker.chat_context: how many earlier turns are replayed."""
        return {"turns": self.turns}

    def group_opts(self) -> dict[str, int]:
        """`p_opts` of worker.chat_group: peers needed for a group, leads needed for one figure."""
        return {"min": self.cohort_min, "cell": self.cell_min}

    def tx_plan_opts(self, masker: str) -> dict[str, Any]:
        """`p_opts` of worker.chat_tx_plan: how many missing calls one fill may take, and the
        masking version (rows of another version count as missing)."""
        return {"fill_max_calls": self.tx_fill_max_calls, "masker": masker}


def _switch(env: Mapping[str, str], name: str, choices: tuple[str, ...], default: str) -> str:
    raw = (_get(env, name, default) or default).lower()
    if raw not in choices:
        raise ConfigError(f"{name} must be one of {', '.join(choices)}, got {raw!r}")
    return raw


def load_chat_settings(
    env: Mapping[str, str] | None = None, settings: Settings | None = None
) -> ChatSettings:
    """Read HUB_CHAT and its settings. `settings` (the worker's own) is needed for the
    cross-checks when chat is on."""
    env = os.environ if env is None else env
    c = ChatSettings(
        on=_switch(env, "HUB_CHAT", ("on", "off"), "off") == "on",
        slots=_int(env, "HUB_CHAT_SLOTS", 1, 1, 2),
        every_s=_float(env, "HUB_CHAT_EVERY_S", 2.0, 1.0, 30.0),
        timeout_s=_float(env, "HUB_CHAT_TIMEOUT_S", 120.0, 30.0, 240.0),
        max_attempts=_int(env, "HUB_CHAT_MAX_ATTEMPTS", 1, 1, 2),
        lease_s=_int(env, "HUB_CHAT_LEASE_S", 180, 60, 600),
        heartbeat_s=_float(env, "HUB_CHAT_HEARTBEAT_S", 30.0, 5.0, 60.0),
        queue_max_s=_int(env, "HUB_CHAT_QUEUE_MAX_S", 180, 30, 900),
        last_claim_min=_int(env, "HUB_CHAT_LAST_CLAIM_MIN", 3, 1, 30),
        day_max=_int(env, "HUB_CHAT_DAY_MAX", 100, 0, 2000),
        user_day_max=_int(env, "HUB_CHAT_USER_DAY_MAX", 20, 0, 100),
        queue_max=_int(env, "HUB_CHAT_QUEUE_MAX", 20, 1, 100),
        context_max_chars=_int(env, "HUB_CHAT_CONTEXT_MAX_CHARS", 24_000, 8_000, 40_000),
        turns=_int(env, "HUB_CHAT_TURNS", 3, 0, 6),
        keep_days=_int(env, "HUB_CHAT_KEEP_DAYS", 30, 3, 90),
        cohort_min=_int(env, "HUB_CHAT_COHORT_MIN", 30, 20, 500),
        cell_min=_int(env, "HUB_CHAT_CELL_MIN", 10, 5, 100),
        group_timeout_s=_float(env, "HUB_CHAT_GROUP_TIMEOUT_S", 8.0, 1.0, 15.0),
        tool_items=_switch(env, "HUB_CHAT_TOOL_ITEMS", TOOL_ITEMS, "refuse"),
        tx_on=_switch(env, "HUB_CHAT_TX", ("on", "off"), "off") == "on",
        tx_max_chars=_int(env, "HUB_CHAT_TX_MAX_CHARS", 10_000, 2_000, 24_000),
        tx_whole_max_chars=_int(env, "HUB_CHAT_TX_WHOLE_MAX_CHARS", 12_000, 0, 40_000),
        tx_record_give=_int(env, "HUB_CHAT_TX_RECORD_GIVE", 3_000, 0, 8_000),
        tx_per_call=_int(env, "HUB_CHAT_TX_PER_CALL", 3, 1, 8),
        tx_passage_chars=_int(env, "HUB_CHAT_TX_PASSAGE_CHARS", 1_200, 600, 2_400),
        tx_search_max_chars=_int(env, "HUB_CHAT_TX_SEARCH_MAX_CHARS", 60_000, 10_000, 200_000),
        tx_fill_max_calls=_int(env, "HUB_CHAT_TX_FILL_MAX_CALLS", 40, 1, 100),
        tx_fill_max_chars=_int(env, "HUB_CHAT_TX_FILL_MAX_CHARS", 400_000, 50_000, 2_000_000),
        tx_fetch_timeout_s=_float(env, "HUB_CHAT_TX_FETCH_TIMEOUT_S", 60.0, 10.0, 120.0),
        tx_query_max_bytes=_int(env, "HUB_CHAT_TX_QUERY_MAX_BYTES", 700_000_000, 10_000_000, 20_000_000_000),
        tx_wait_s=_float(env, "HUB_CHAT_TX_WAIT_S", 90.0, 0.0, 150.0),
        tx_fill_timeout_s=_float(env, "HUB_CHAT_TX_FILL_TIMEOUT_S", 120.0, 20.0, 280.0),
    )
    if not c.on:
        return c
    problems: list[str] = []
    job_slots = _int(env, "HUB_JOB_SLOTS", 2, 1, 4)
    if job_slots + c.slots > MAX_MODEL_SLOTS:
        problems.append(
            f"HUB_JOB_SLOTS ({job_slots}) + HUB_CHAT_SLOTS ({c.slots}) must be at most {MAX_MODEL_SLOTS}"
        )
    if c.lease_s <= c.timeout_s + 20:
        problems.append(
            f"HUB_CHAT_LEASE_S ({c.lease_s}) must exceed HUB_CHAT_TIMEOUT_S ({c.timeout_s:g}) plus 20 s"
        )
    if c.tx_on and c.tx_fill_timeout_s + 10 >= min(c.lease_s, TX_FILL_LEASE_S):
        problems.append(
            f"HUB_CHAT_TX_FILL_TIMEOUT_S ({c.tx_fill_timeout_s:g}) must stay at least 10 s under "
            f"HUB_CHAT_LEASE_S "
            f"({c.lease_s}) and the fill lease ({TX_FILL_LEASE_S} s)"
        )
    if c.heartbeat_s >= c.lease_s:
        problems.append(f"HUB_CHAT_HEARTBEAT_S ({c.heartbeat_s:g}) must be shorter than HUB_CHAT_LEASE_S")
    if settings is not None:
        if settings.model_floor_pct <= 0:
            problems.append(
                "HUB_CHAT=on needs the weekly limit floor (HUB_MODEL_WEEKLY_MIN_LEFT_PCT above 0)"
            )
        if not settings.work_start < c.last_claim(settings.work_stop):
            problems.append("HUB_CHAT_LAST_CLAIM_MIN leaves no time to claim inside the working window")
    if problems:
        raise ConfigError("; ".join(problems))
    if settings is not None:
        from hub_worker.chat.prompt import ChatPrompt  # here: chat.prompt needs nothing of config

        try:
            ChatPrompt.load(settings.private_dir)
        except PrivateContentError as e:
            # not a refusal: the rest of the worker must keep running (chat stays disabled)
            return replace(c, prompt_problem=str(e))
        if c.tx_on:
            try:
                ChatPrompt.load_v2(settings.private_dir)
            except PrivateContentError as e:
                # not a refusal either: chat answers with v1 and no transcripts
                return replace(c, tx_problem=str(e))
    return c
