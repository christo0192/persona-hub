"""The image selftest (selftest.sh) runs only inside the image, in CI's worker-image job and on the
machine, so these tests read the script: it parses, and its refusal checks cannot pass without
testing anything (a read that fails, or no process to read, must not count as a pass)."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "selftest.sh"
TEXT = SCRIPT.read_text(encoding="utf-8")
SH = shutil.which("sh")


@pytest.mark.skipif(SH is None, reason="no POSIX shell here")
def test_the_script_parses() -> None:
    subprocess.run([str(SH), "-n", str(SCRIPT)], check=True)


def test_no_environment_is_read_as_root() -> None:
    # root in a container cannot read another user's /proc/<pid>/environ: every such read fails
    assert not re.search(r"<\s*\"?\$d/environ", TEXT)
    assert "read_environ as_cli \"${d#/proc/}\"" in TEXT  # the gate is read as its own user
    assert 'read_environ as_hub "$canary_pid"' in TEXT  # the control for the canary check


def test_the_gate_check_fails_without_a_gate_or_an_unreadable_environment() -> None:
    block = TEXT[TEXT.index("gates=0") : TEXT.index("no_write()")]
    assert 'if [ $gates = 0 ]; then fail "no model gate process found' in block
    assert 'elif [ -n "$unread" ]; then fail' in block
    assert '[ -z "$gate_env" ]' in block  # an empty read counts as unread


def test_the_three_gate_requests_and_no_session_log_at_rest() -> None:
    # --version runs; a changed exec and a changed or badly named limit reading are refused
    assert "hub-model --version 2>&1)" in TEXT
    assert "hub-model exec --json >/dev/null 2>&1" in TEXT
    assert "hub-model limits -m 'bad model;id'" in TEXT and "hub-model limits -m gpt-x extra" in TEXT
    assert TEXT.count("[ $code = 64 ] && pass") == 4  # changed exec, login, two limit readings
    # the session-log check searches as codexrun and fails when the search itself fails
    block = TEXT[TEXT.index("sessions=/data/codex/.codex/sessions") :]
    assert 'as_cli find "$sessions" ! -type d' in block
    assert 'else fail "could not search the model\'s sessions folder' in block
    assert 'fail "model session logs at rest' in block


def test_refusals_have_a_control_and_writes_check_the_reason() -> None:
    assert 'as_hub true && as_cli true && pass "commands run as hub and as codexrun"' in TEXT
    assert "each user can read its own files" in TEXT
    assert '*"Permission denied"*) pass' in TEXT and '*"Read-only file system"*)' in TEXT
    assert "no_write as_hub hub /opt/venv" in TEXT and "no_write as_cli codexrun /usr/local/bin" in TEXT
    # the old forms passed whenever the attempt itself failed
    assert "as_hub touch /opt/venv/.selftest >/dev/null 2>&1 && fail" not in TEXT
    assert "-type f 2>/dev/null | head -5)" not in TEXT  # find's own failure is no longer hidden
