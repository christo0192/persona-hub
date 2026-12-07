"""Shared test setup.

Every test runs with HUB_PRIVATE_DIR pointing at `private.example` (invented content) and with the
model command pointing at a path that does not exist, so no test can reach a real model CLI by
accident. Tests that need a model command use the fake in `tests/fakes/fake_codex.py`.
"""

from __future__ import annotations

import shlex
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from hub_worker.config import Settings, load_settings

WORKER = Path(__file__).resolve().parents[1]
EXAMPLE_DIR = WORKER / "private.example"
FAKE_CODEX = Path(__file__).resolve().parent / "fakes" / "fake_codex.py"
FAKE_ENV_PASS = (
    "FAKE_CODEX_MODE,FAKE_CODEX_STATE,FAKE_CODEX_LOG,FAKE_CODEX_REPLY,FAKE_CODEX_PIDFILE,FAKE_CODEX_LIMITS"
)


@pytest.fixture(autouse=True)
def _isolated_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HUB_PRIVATE_DIR", str(EXAMPLE_DIR))
    monkeypatch.setenv("HUB_CODEX_BIN", str(WORKER / "tests" / "no-model-cli-in-tests"))
    monkeypatch.delenv("HUB_CODEX_BIN_ARGS", raising=False)


@pytest.fixture
def example_dir() -> Path:
    return EXAMPLE_DIR


@pytest.fixture
def settings() -> Settings:
    return load_settings()


@pytest.fixture
def fake_settings() -> Callable[..., Settings]:
    """Settings whose model command is the fake CLI, run by this Python interpreter."""

    def make(**overrides: object) -> Settings:
        env = {
            "HUB_PRIVATE_DIR": str(EXAMPLE_DIR),
            "HUB_CODEX_BIN": sys.executable,
            "HUB_CODEX_BIN_ARGS": shlex.join([str(FAKE_CODEX)]),
            "HUB_CODEX_TIMEOUT_S": "20",
            "HUB_CODEX_BACKOFF_S": "0",
            # the CLI's process gets only allowed variables; the fake needs its own
            "HUB_CODEX_ENV_PASS": FAKE_ENV_PASS,
        }
        env.update({k: str(v) for k, v in overrides.items()})
        return load_settings(env)

    return make
