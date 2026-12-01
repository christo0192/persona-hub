"""A stand-in for the model CLI, for tests only. It never contacts anything.

Behaviour comes from environment variables:
  FAKE_CODEX_MODE      ok | limit | limit_stderr | locked | auth | silent | crash | sleep | sleep_tree
                       | garbage | env, or a comma-separated sequence used one entry per call;
                       "env" answers with the NAMES of its environment variables (never their
                       values), its working directory and that directory's entries
  The worker passes only allowed environment variables to the CLI, so tests list these FAKE_CODEX_*
  names in HUB_CODEX_ENV_PASS.
  FAKE_CODEX_STATE     file that counts calls (needed for sequences)
  FAKE_CODEX_LOG       file that gets one JSON line per call: argv and the size of stdin
  FAKE_CODEX_REPLY     the agent message text for "ok" (default: {"ok": true})
  FAKE_CODEX_PIDFILE   for sleep_tree: where to write the grandchild's process id
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time


def _mode() -> str:
    modes = os.environ.get("FAKE_CODEX_MODE", "ok").split(",")
    state = os.environ.get("FAKE_CODEX_STATE")
    n = 0
    if state:
        try:
            with open(state, encoding="utf-8") as f:
                n = int(f.read().strip() or 0)
        except FileNotFoundError:
            n = 0
        with open(state, "w", encoding="utf-8") as f:
            f.write(str(n + 1))
    return modes[min(n, len(modes) - 1)].strip()


def _event(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj) + "\n")


def main() -> int:
    if "--version" in sys.argv:
        if os.environ.get("FAKE_CODEX_MODE") == "env":
            print("codex-cli 9.9.9 " + json.dumps({"env": sorted(os.environ), "cwd": os.getcwd()}))
            return 0
        print("codex-cli 9.9.9")
        return 0
    prompt = sys.stdin.read()
    log = os.environ.get("FAKE_CODEX_LOG")
    if log:
        with open(log, "a", encoding="utf-8") as f:
            f.write(json.dumps({"argv": sys.argv[1:], "stdin_chars": len(prompt)}) + "\n")
    mode = _mode()
    if mode == "ok":
        _event({"type": "thread.started", "thread_id": "t1"})
        # reasoning text may mention anything; the runner must not read limits from it
        _event(
            {"type": "item.completed", "item": {"type": "reasoning", "text": "quota 429 login usage limit"}}
        )
        reply = os.environ.get("FAKE_CODEX_REPLY", '{"ok": true}')
        _event({"type": "item.completed", "item": {"type": "agent_message", "text": reply}})
        _event(
            {
                "type": "turn.completed",
                "usage": {
                    "input_tokens": 1200,
                    "cached_input_tokens": 1000,
                    "output_tokens": 30,
                    "reasoning_output_tokens": 5,
                },
            }
        )
        return 0
    if mode == "env":
        cwd = os.getcwd()
        report = {"env": sorted(os.environ), "cwd": cwd, "cwd_entries": sorted(os.listdir(cwd))}
        _event({"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(report)}})
        _event({"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}})
        return 0
    if mode == "limit":
        _event({"type": "error", "message": "You've hit your usage limit. Try again later."})
        _event({"type": "turn.failed", "error": {"message": "usage limit reached"}})
        return 1
    if mode == "limit_stderr":
        sys.stderr.write("ERROR: unexpected status 429 Too Many Requests\n")
        return 1
    if mode == "locked":
        sys.stderr.write("Your account is temporarily locked\n")
        return 1
    if mode == "auth":
        sys.stderr.write("Not logged in. Run `codex login` first.\n")
        return 1
    if mode == "silent":
        return 1
    if mode == "crash":
        sys.stderr.write("panic: something broke\n")
        return 2
    if mode == "garbage":
        print("not json at all")
        return 0
    if mode in ("sleep", "sleep_tree"):
        if mode == "sleep_tree":
            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
            with open(os.environ["FAKE_CODEX_PIDFILE"], "w", encoding="utf-8") as f:
                f.write(str(child.pid))
        time.sleep(60)
        return 0
    sys.stderr.write(f"unknown fake mode {mode}\n")
    return 3


if __name__ == "__main__":
    sys.exit(main())
