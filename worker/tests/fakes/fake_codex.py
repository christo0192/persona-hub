"""A stand-in for the model CLI, for tests only. It never contacts anything.

Behaviour comes from environment variables:
  FAKE_CODEX_MODE      ok | limit | limit_stderr | locked | auth | silent | crash | sleep | sleep_tree
                       | garbage | env, or a comma-separated sequence used one entry per call;
                       "env" answers with the NAMES of its environment variables (never their
                       values), its working directory and that directory's entries
  The worker passes only allowed environment variables to the CLI, so tests list these FAKE_CODEX_*
  names in HUB_CODEX_ENV_PASS.
  FAKE_CODEX_STATE     file that counts calls (needed for sequences)
  FAKE_CODEX_LOG       file that gets one JSON line per call: argv, the size of stdin and the keys
                       of the call sections the prompt asked for the lead story
  FAKE_CODEX_REPLY     the agent message text for "ok" (default: {"ok": true})
  FAKE_CODEX_STORY     when set (and the reply is a {"calls": [...]} object), the section of the
                       call the prompt asks for the lead story gets {"story": <this text>,
                       "what_changed": null on a lead's first analysed call, else
                       FAKE_CODEX_CHANGED (default below)}; every other section gets null
  FAKE_CODEX_PIDFILE   for sleep_tree: where to write the grandchild's process id
  FAKE_CODEX_LIMITS    for `limits -m <model>` (the model gate's limit reading): the answer line
                       to print, or "fail" (exit 4) or "garbage"; default: one weekly window of
                       an invented 40% used. Every limit reading is logged like a call
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time

# the code-owned request line of the worker's prompt (extraction.prompt.STORY_ASKED / STORY_FIRST)
_ASKED = re.compile(r"=== CALL (C\d) · [^\n]*===\nLEAD STORY: answer `lead_story`[^\n]*")
_FIRST = "the lead's first analysed call"
DEFAULT_CHANGED = "The lead repeated the same concern on this call."


def _with_story(reply: str, prompt: str) -> str:
    story = os.environ.get("FAKE_CODEX_STORY")
    if not story:
        return reply
    try:
        obj = json.loads(reply)
    except ValueError:
        return reply
    if not isinstance(obj, dict) or not isinstance(obj.get("calls"), list):
        return reply
    asked = {m.group(1): _FIRST in m.group(0) for m in _ASKED.finditer(prompt)}
    changed = os.environ.get("FAKE_CODEX_CHANGED", DEFAULT_CHANGED)
    for section in obj["calls"]:
        if not isinstance(section, dict):
            continue
        key = section.get("call_key")
        if key in asked:
            section["lead_story"] = {"story": story, "what_changed": None if asked[key] else changed}
        else:
            section["lead_story"] = None
    return json.dumps(obj)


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


DEFAULT_LIMITS = json.dumps(
    {
        "primary": {"used_percent": 40.0, "window_minutes": 10080, "resets_at": 1796897636},
        "secondary": None,
        "plan_type": "plus",
    }
)


def _limits() -> int:
    log = os.environ.get("FAKE_CODEX_LOG")
    if log:
        with open(log, "a", encoding="utf-8") as f:
            f.write(json.dumps({"argv": sys.argv[1:], "stdin_chars": 0, "story_keys": []}) + "\n")
    answer = os.environ.get("FAKE_CODEX_LIMITS", DEFAULT_LIMITS)
    if answer == "fail":
        sys.stderr.write("hub-model: the limit reading failed\n")
        return 4
    print("not json" if answer == "garbage" else answer)
    return 0


def main() -> int:
    if sys.argv[1:2] == ["limits"]:
        return _limits()
    if "--version" in sys.argv:
        if os.environ.get("FAKE_CODEX_MODE") == "env":
            print("codex-cli 9.9.9 " + json.dumps({"env": sorted(os.environ), "cwd": os.getcwd()}))
            return 0
        print("codex-cli 9.9.9")
        return 0
    # the worker writes UTF-8; read bytes so the child's locale encoding cannot garble the prompt,
    # and undo the pipe's Windows line endings as a text-mode read would
    prompt = sys.stdin.buffer.read().decode("utf-8", errors="replace").replace("\r\n", "\n")
    log = os.environ.get("FAKE_CODEX_LOG")
    if log:
        story_keys = [m.group(1) for m in _ASKED.finditer(prompt)]
        with open(log, "a", encoding="utf-8") as f:
            entry = {"argv": sys.argv[1:], "stdin_chars": len(prompt), "story_keys": story_keys}
            f.write(json.dumps(entry) + "\n")
    mode = _mode()
    if mode == "ok":
        _event({"type": "thread.started", "thread_id": "t1"})
        # reasoning text may mention anything; the runner must not read limits from it
        _event(
            {"type": "item.completed", "item": {"type": "reasoning", "text": "quota 429 login usage limit"}}
        )
        reply = _with_story(os.environ.get("FAKE_CODEX_REPLY", '{"ok": true}'), prompt)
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
