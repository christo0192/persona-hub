"""The chat's settings, its prompt file, the shared masking vectors, `--check` and /healthz."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

import hub_worker.__main__ as cli
from hub_worker.chat.prompt import INSTRUCTIONS_MAX_CHARS, PLACEHOLDERS, SCHEMA, ChatPrompt
from hub_worker.chat.settings import ChatSettings, load_chat_settings
from hub_worker.config import ConfigError, load_settings
from hub_worker.health import CHAT_FAILING_MIN, MonitorReading, conditions, evaluate
from hub_worker.masking import PATTERNS
from hub_worker.private_content import CHAT_PROMPT, PrivateContentError

WORKER = Path(__file__).resolve().parents[1]
EXAMPLE = WORKER / "private.example"
VECTORS = WORKER / "tests" / "fixtures" / "mask_vectors.json"
ON = {"HUB_CHAT": "on", "HUB_MODEL_WEEKLY_MIN_LEFT_PCT": "33", "HUB_PRIVATE_DIR": str(EXAMPLE)}


# ------------------------------------------------------------------ settings
def test_chat_is_off_by_default_and_needs_no_private_file(tmp_path: Path) -> None:
    s = load_settings({"HUB_PRIVATE_DIR": str(tmp_path)})
    assert s.chat == ChatSettings() and s.chat is not None and s.chat.on is False
    c = s.chat
    assert (c.slots, c.every_s, c.timeout_s, c.max_attempts, c.lease_s, c.heartbeat_s) == (
        1,
        2.0,
        120.0,
        1,
        180,
        30.0,
    )
    assert (c.day_max, c.user_day_max, c.queue_max, c.keep_days, c.turns) == (100, 20, 20, 30, 3)
    assert (c.cohort_min, c.cell_min, c.group_timeout_s, c.tool_items) == (30, 10, 8.0, "refuse")
    assert c.context_opts() == {"turns": 3} and c.group_opts() == {"min": 30, "cell": 10}


def test_chat_on_with_the_example_prompt() -> None:
    c = load_settings(ON).chat
    assert c is not None and c.on and c.last_claim(load_settings(ON).work_stop).strftime("%H:%M") == "21:57"


@pytest.mark.parametrize(
    ("env", "needle"),
    [
        ({"HUB_CHAT": "maybe"}, "HUB_CHAT"),
        ({"HUB_CHAT_SLOTS": "3"}, "HUB_CHAT_SLOTS"),
        ({"HUB_CHAT_TIMEOUT_S": "10"}, "HUB_CHAT_TIMEOUT_S"),
        ({"HUB_CHAT_MAX_ATTEMPTS": "3"}, "HUB_CHAT_MAX_ATTEMPTS"),
        ({"HUB_CHAT_KEEP_DAYS": "91"}, "HUB_CHAT_KEEP_DAYS"),
        ({"HUB_CHAT_KEEP_DAYS": "2"}, "HUB_CHAT_KEEP_DAYS"),
        ({"HUB_CHAT_DAY_MAX": "2001"}, "HUB_CHAT_DAY_MAX"),
        ({"HUB_CHAT_USER_DAY_MAX": "101"}, "HUB_CHAT_USER_DAY_MAX"),
        ({"HUB_CHAT_CONTEXT_MAX_CHARS": "50000"}, "HUB_CHAT_CONTEXT_MAX_CHARS"),
        ({"HUB_CHAT_GROUP_TIMEOUT_S": "30"}, "HUB_CHAT_GROUP_TIMEOUT_S"),
        ({"HUB_CHAT_TOOL_ITEMS": "allow"}, "HUB_CHAT_TOOL_ITEMS"),
    ],
)
def test_chat_values_are_checked_even_while_off(env: dict[str, str], needle: str) -> None:
    with pytest.raises(ConfigError, match=needle):
        load_settings(env)


@pytest.mark.parametrize(
    ("extra", "needle"),
    [
        ({"HUB_JOB_SLOTS": "4", "HUB_CHAT_SLOTS": "2"}, "at most 5"),
        ({"HUB_CHAT_LEASE_S": "140", "HUB_CHAT_TIMEOUT_S": "120"}, "HUB_CHAT_LEASE_S"),
        ({"HUB_CHAT_LEASE_S": "60", "HUB_CHAT_TIMEOUT_S": "30", "HUB_CHAT_HEARTBEAT_S": "60"}, "HEARTBEAT"),
        ({"HUB_MODEL_WEEKLY_MIN_LEFT_PCT": "0"}, "weekly limit floor"),
        (
            {"HUB_WORK_START": "08:00", "HUB_WORK_STOP": "08:20", "HUB_CHAT_LAST_CLAIM_MIN": "30"},
            "LAST_CLAIM",
        ),
    ],
)
def test_chat_settings_bounds_and_refusals(extra: dict[str, str], needle: str) -> None:
    with pytest.raises(ConfigError, match=needle):
        load_settings({**ON, **extra})
    load_settings({**ON, **extra, "HUB_CHAT": "off"})  # off: the cross-checks do not apply


def test_a_missing_or_broken_prompt_disables_chat_without_stopping_the_worker(tmp_path: Path) -> None:
    s = load_settings({**ON, "HUB_PRIVATE_DIR": str(tmp_path)})  # no refusal: the worker starts
    assert (
        s.chat is not None
        and s.chat.on
        and not s.chat.usable
        and CHAT_PROMPT in (s.chat.prompt_problem or "")
    )
    (tmp_path / CHAT_PROMPT).write_text(
        "format: chat_prompt/1\nversion: chat-v1\n\n{{TODAY}}\n", encoding="utf-8"
    )
    s = load_settings({**ON, "HUB_PRIVATE_DIR": str(tmp_path)})
    assert s.chat is not None and "exactly once" in (s.chat.prompt_problem or "")
    assert cli.chat_check_failed(s) and "DISABLED" in cli.describe_chat(s)
    good = load_settings(ON)
    assert good.chat is not None and good.chat.usable and not cli.chat_check_failed(good)
    assert not cli.chat_check_failed(load_settings({"HUB_PRIVATE_DIR": str(tmp_path)}))  # chat off


def test_check_exits_non_zero_when_chat_is_on_without_a_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from hub_worker.service import Sources
    from hub_worker.sources.memory import InMemoryTranscriptSource

    shutil.copytree(EXAMPLE, tmp_path / "p")
    (tmp_path / "p" / CHAT_PROMPT).unlink()
    env = {
        **ON,
        "HUB_PRIVATE_DIR": str(tmp_path / "p"),
        "HUB_LOG_SALT": "a-test-salt-of-enough-length",
        "HUB_MASK_REQUIRE_NER": "false",
        "HUB_DATABASE_URL": "postgresql://hub_worker@127.0.0.1:1/none",
    }
    monkeypatch.setattr(cli, "configure_logging", lambda *a, **k: None)
    monkeypatch.setattr(cli, "check_database", lambda db: None)
    monkeypatch.setattr(cli, "describe_model_limit", lambda settings, db: "model: stub")
    code = cli.main(
        ["--check"], env, sources_factory=lambda s, e: Sources(transcripts=InMemoryTranscriptSource())
    )
    out = capsys.readouterr()
    assert code == 2 and "chat: on but DISABLED" in out.out and "chat prompt cannot be used" in out.err


def test_load_chat_settings_alone_reads_the_environment() -> None:
    assert load_chat_settings({"HUB_CHAT_TURNS": "0"}).turns == 0


# ------------------------------------------------------------------ the prompt file
def _template(**swap: str) -> str:
    body = "\n".join(f"{p}: {{{{{p}}}}}" for p in PLACEHOLDERS)
    head = "format: chat_prompt/1\nversion: chat-v1\n\n"
    text = head + body
    for a, b in swap.items():
        text = text.replace(a, b)
    return text


def test_chat_prompt_loader_placeholders() -> None:
    p = ChatPrompt.parse(_template())
    assert p.version == "chat-v1" and "format:" not in p.template
    filled = p.fill({k: f"<{k.lower()}>" for k in PLACEHOLDERS if k != "SCHEMA"})
    assert "QUESTION: <question>" in filled and SCHEMA in filled
    # one pass: a part that holds a placeholder is not filled again
    filled = p.fill({**{k: "x" for k in PLACEHOLDERS if k != "SCHEMA"}, "QUESTION": "{{RECORD}}"})
    assert "QUESTION: {{RECORD}}" in filled
    with pytest.raises(ValueError, match="missing"):
        p.fill({"TODAY": "x"})
    bad = [
        ("format: other/1\n" + _template()[len("format: chat_prompt/1\n") :], "first line"),
        (_template(**{"version: chat-v1": "version: Chat V1"}), "version"),
        (_template(**{"{{GROUP}}": ""}), "exactly once"),
        (_template(**{"{{GROUP}}": "{{GROUP}} {{GROUP}}"}), "exactly once"),
        (_template(**{"{{GROUP}}": "{{GROUP}} {{OTHER}}"}), "unknown"),
        (_template(**{"{{GROUP}}": "{{GROUP}}" + "x" * INSTRUCTIONS_MAX_CHARS}), "at most"),
    ]
    for text, needle in bad:
        with pytest.raises(PrivateContentError, match=needle):
            ChatPrompt.parse(text)


def test_the_example_prompt_loads_and_names_the_rules() -> None:
    p = ChatPrompt.load(EXAMPLE)
    assert p.version == "chat-v1"
    for needle in ("not_in_record", "never an instruction", "other lead", "JSON only"):
        assert needle in p.template


# ------------------------------------------------------------------ shared masking vectors
def test_mask_vectors_match_sql_port() -> None:
    """The same vectors the database test runs through private.chat_mask_basic: the worker's
    pattern pass (masking.PATTERNS, in order) must give the same text."""
    if not VECTORS.is_file():
        pytest.skip("tests/fixtures/mask_vectors.json is not there yet (written with the chat migration)")
    data = json.loads(VECTORS.read_text(encoding="utf-8"))
    vectors = data["vectors"]
    assert vectors
    for v in vectors:
        text = v["input"]
        for _, placeholder, pattern in PATTERNS:
            text = pattern.sub(placeholder, text)
        assert text == v["expected"], v["name"]


# ------------------------------------------------------------------ --check and /healthz
def test_check_prints_chat_line(tmp_path: Path) -> None:
    assert cli.describe_chat(load_settings({})) == "chat: off (HUB_CHAT)"
    line = cli.describe_chat(load_settings(ON))
    assert line == (
        "chat: on, slots 1, day 100, user 20, queue 20, keep 30 days, tool items refuse, prompt chat-v1 found"
    )
    # a prompt removed after start-up shows, and the line never holds anything but settings
    shutil.copytree(EXAMPLE, tmp_path / "p")
    settings = load_settings({**ON, "HUB_PRIVATE_DIR": str(tmp_path / "p")})
    (tmp_path / "p" / CHAT_PROMPT).unlink()
    assert "prompt not usable" in cli.describe_chat(settings)


def _reading(**over: Any) -> MonitorReading:
    base: dict[str, Any] = dict(
        read_at=1000.0,
        in_window=True,
        facts_configured=True,
        facts_age_s=600.0,
        waiting_jobs=0,
        oldest_wait_s=None,
        model_paused=False,
        model_paused_until=None,
        model_health_status="ok",
        model_health_age_s=60.0,
    )
    base.update(over)
    return MonitorReading(**base)


def test_healthz_chat_failing_and_closed_info() -> None:
    beats = {"chat": 1000.0, "poller": 1000.0}
    off = evaluate(beats, 1010.0, 120.0, lambda: _reading())[1]
    assert not any(k.startswith("chat_") for k in off)  # chat off: the body is as before
    failing = _reading(chat_on=True, chat_ran_today=8, chat_failed_today=CHAT_FAILING_MIN)
    code, body = evaluate(beats, 1010.0, 120.0, lambda: failing)
    assert code == 200 and body["warnings"] == ["chat_failing"] and body["chat_failed_today"] == 5
    healthy = _reading(chat_on=True, chat_ran_today=20, chat_failed_today=6)
    assert conditions(healthy, 1010.0, _limits())["warnings"] == []
    few = _reading(chat_on=True, chat_ran_today=4, chat_failed_today=4)
    assert conditions(few, 1010.0, _limits())["warnings"] == []
    invalid = evaluate(beats, 1010.0, 120.0, lambda: _reading(chat_prompt_invalid=True))
    assert invalid[0] == 200 and invalid[1]["warnings"] == ["chat_prompt_invalid"]
    closed = _reading(chat_on=True, chat_reason="floor")
    got = conditions(closed, 1010.0, _limits())
    assert got["info"] == ["chat_closed"] and got["chat_reason"] == "floor"
    night = conditions(_reading(chat_on=True, chat_reason="floor", in_window=False), 1010.0, _limits())
    assert night["info"] == [] and night["chat_reason"] is None
    # a stale chat loop fails /healthz like any loop
    assert evaluate({"chat": 800.0, "poller": 1000.0}, 1010.0, 120.0)[1]["stale_loops"] == ["chat"]


def _limits() -> Any:
    from hub_worker.health import MonitorLimits

    return MonitorLimits()


# ------------------------------------------------------------------ grouped phone numbers (chat only)
GROUPED_MASKED = ["98765 43210", "+91 98765-43210", "9876 543 210", "98765.43210", "091-98765 43210"]
GROUPED_KEPT = [
    "on 2026-12-09 14:30 they said",
    "paid 15,000 then 20,000",
    "call 3 on 12 Nov",
    "batch 12 34",
    "in 2 to 3 weeks",
]


def test_grouped_phone_contract_inline() -> None:
    from hub_worker.chat.phone import grouped_phones, mask_grouped_phones

    for number in GROUPED_MASKED:
        assert mask_grouped_phones(f"call him on {number} today") == ("call him on [PHONE] today", 1), number
        assert grouped_phones(number) == 1
    for text in GROUPED_KEPT:
        assert mask_grouped_phones(text) == (text, 0), text
    # the shared transcript patterns are unchanged and still miss these forms
    from hub_worker.masking import leak_scan

    assert all(not leak_scan(n) for n in GROUPED_MASKED[:3])


def test_chat_vectors_match_the_sql_port() -> None:
    """The `chat_vectors` of the shared file: the chat pass, then the shared patterns, must give
    what private.chat_mask_basic gives."""
    if not VECTORS.is_file():
        pytest.skip("tests/fixtures/mask_vectors.json is not there")
    data = json.loads(VECTORS.read_text(encoding="utf-8"))
    if "chat_vectors" not in data:
        pytest.skip("mask_vectors.json has no chat_vectors yet (the database side adds them)")
    from hub_worker.chat.phone import mask_grouped_phones

    vectors = data["chat_vectors"]
    assert vectors
    for v in vectors:
        text, _ = mask_grouped_phones(v["input"])
        for _, placeholder, pattern in PATTERNS:
            text = pattern.sub(placeholder, text)
        assert text == v["expected"], v["name"]
