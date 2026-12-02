from __future__ import annotations

from pathlib import Path

import pytest

from hub_worker.config import DEFAULT_PRIVATE_DIR, ConfigError, load_settings


def test_defaults_without_any_environment() -> None:
    s = load_settings({})
    assert s.private_dir == DEFAULT_PRIVATE_DIR
    assert s.private_dir.name == "private" and s.private_dir.parent.name == "worker"
    assert s.model == "gpt-5.6-luna"
    assert s.effort == "low"
    assert s.codex_timeout_s == 300.0
    assert s.codex_max_attempts == 2
    assert s.codex_backoff_s == (10.0, 30.0)
    assert s.health_fresh_s == 900.0
    assert s.batch_max_calls == 3
    assert s.mask_require_ner is True
    assert s.promise_default_workdays == 2
    assert s.going_quiet_days == 3
    assert s.codex_bin in ("codex", "codex.cmd")
    assert s.codex_command == (s.codex_bin,)
    assert (s.health_quote_pass_min, s.health_quote_min_calls, s.health_lead_opens_max) == (0.97, 20, 200)


def test_values_are_read_and_typed(tmp_path: Path) -> None:
    s = load_settings(
        {
            "HUB_PRIVATE_DIR": str(tmp_path),
            "HUB_MODEL_EFFORT": "HIGH",
            "HUB_CODEX_TIMEOUT_S": "45.5",
            "HUB_CODEX_BACKOFF_S": "1, 2,3",
            "HUB_CODEX_BIN": "/opt/x/codex",
            "HUB_CODEX_BIN_ARGS": '--flag "a b"',
            "HUB_MASK_REQUIRE_NER": "false",
            "HUB_BATCH_MAX_CALLS": "1",
        }
    )
    assert s.private_dir == tmp_path.resolve()
    assert s.effort == "high"
    assert s.codex_timeout_s == 45.5
    assert s.codex_backoff_s == (1.0, 2.0, 3.0)
    assert s.codex_command == ("/opt/x/codex", "--flag", "a b")
    assert s.mask_require_ner is False
    assert s.batch_max_calls == 1


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("HUB_MODEL_EFFORT", "extreme"),
        ("HUB_CODEX_TIMEOUT_S", "soon"),
        ("HUB_CODEX_TIMEOUT_S", "0"),
        ("HUB_CODEX_MAX_ATTEMPTS", "9"),
        ("HUB_CODEX_BACKOFF_S", "a,b"),
        ("HUB_BATCH_MAX_CALLS", "4"),
        ("HUB_MASK_REQUIRE_NER", "maybe"),
        ("HUB_LOG_LEVEL", "LOUD"),
        ("HUB_MODEL", "two words"),
        ("HUB_CODEX_BIN_ARGS", '"unclosed'),
        ("HUB_HEALTH_QUOTE_PASS_MIN", "1.5"),
        ("HUB_HEALTH_QUOTE_MIN_CALLS", "0"),
        ("HUB_HEALTH_LEAD_OPENS_MAX", "lots"),
    ],
)
def test_invalid_values_name_the_variable(name: str, value: str) -> None:
    with pytest.raises(ConfigError, match=name):
        load_settings({name: value})


def test_blank_values_fall_back_to_defaults() -> None:
    s = load_settings({"HUB_MODEL_EFFORT": "  ", "HUB_CODEX_TIMEOUT_S": ""})
    assert s.effort == "low"
    assert s.codex_timeout_s == 300.0
