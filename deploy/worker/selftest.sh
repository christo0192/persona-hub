#!/bin/sh
# Isolation and pin checks inside the worker image. Run as root:
#   - in CI: `docker run ... <image> selftest` (the entrypoint prepares folders and starts the
#     gate first), with HUB_SELFTEST_CHECK_EXIT=3 because CI has no database;
#   - on the Fly machine: `fly ssh console`, then /usr/local/lib/hub-model/selftest.sh
#     (uses the gate that is already running; the worker check is skipped unless
#     HUB_SELFTEST_CHECK_EXIT is set).
# Prints PASS or FAIL per check and exits 1 when any check fails.
# `test && pass || fail` is safe here: pass and fail only echo (and set a flag), so they succeed.
# A check that something is refused must not pass just because the attempt could not be made:
# each one has a control showing the attempt works for the owner, or reads why it failed.
# shellcheck disable=SC2015
set -u
DROP="--clear-groups --inh-caps=-all --bounding-set=-all --no-new-privs"
SAFE_PATH=/usr/local/bin:/usr/bin:/bin
failed=0
pass() { echo "PASS  $*"; }
fail() { echo "FAIL  $*"; failed=1; }

# shellcheck disable=SC2086
as_hub() { env -i PATH="$SAFE_PATH" setpriv --reuid=hub --regid=hub $DROP -- "$@"; }
# shellcheck disable=SC2086
as_cli() {
  env -i PATH="$SAFE_PATH" HOME=/data/codex CODEX_HOME=/data/codex/.codex LANG=C.UTF-8 \
    setpriv --reuid=codexrun --regid=codexrun $DROP -- "$@"
}

[ "$(id -u)" = 0 ] || { echo "run as root"; exit 2; }

i=0
while [ ! -S /run/hub-gate/gate.sock ] && [ $i -lt 50 ]; do sleep 0.2; i=$((i + 1)); done
[ -S /run/hub-gate/gate.sock ] && pass "the model gate is listening" || fail "the model gate socket is missing"

[ "$(id -u hub)" = 10001 ] && [ "$(id -u codexrun)" = 10002 ] && pass "users hub (10001) and codexrun (10002)" \
  || fail "users hub and codexrun do not have the expected ids"
case " $(id -G codexrun) " in *" 10001 "*) fail "codexrun is in group hub";; *) pass "codexrun is not in group hub";; esac

suid=$(find / -xdev \( -perm -4000 -o -perm -2000 \) -type f 2>/dev/null)
code=$?
if [ $code != 0 ]; then fail "the search for setuid or setgid programs did not finish (exit $code)"
elif [ -z "$suid" ]; then pass "no setuid or setgid programs"
else fail "setuid or setgid programs: $(printf '%s\n' "$suid" | head -5 | tr '\n' ' ')"
fi

# the control for every refusal below: a command runs at all as each user
as_hub true && as_cli true && pass "commands run as hub and as codexrun" \
  || fail "a command cannot run as hub or codexrun, so the refusals below would test nothing"

# --- the gate runs exactly the pinned CLI and nothing else ---
version=$(as_hub /usr/local/bin/hub-model --version 2>&1)
case "$version" in
  *"${HUB_CODEX_VERSION_PIN:-unset-pin}"*) pass "CLI through the gate: $version";;
  *) fail "CLI version through the gate is '$version', pin is '${HUB_CODEX_VERSION_PIN:-unset}'";;
esac
printf 'x' | as_hub /usr/local/bin/hub-model exec --json >/dev/null 2>&1
code=$?; [ $code = 64 ] && pass "the gate refuses a changed exec command" || fail "changed exec command gave exit $code"
as_hub /usr/local/bin/hub-model login >/dev/null 2>&1
code=$?; [ $code = 64 ] && pass "the gate refuses other commands (login)" || fail "login through the gate gave exit $code"
# the third request, a limit reading, is not run here (it would call the model): its refusals are
as_hub /usr/local/bin/hub-model limits -m 'bad model;id' >/dev/null 2>&1
code=$?; [ $code = 64 ] && pass "the gate refuses a limit reading with a bad model name" \
  || fail "a limit reading with a bad model name gave exit $code"
as_hub /usr/local/bin/hub-model limits -m gpt-x extra >/dev/null 2>&1
code=$?; [ $code = 64 ] && pass "the gate refuses a changed limit reading" || fail "a changed limit reading gave exit $code"
as_cli /usr/local/bin/hub-model --version >/dev/null 2>&1
code=$?; [ $code = 70 ] && pass "the gate closes connections that are not from user hub" \
  || fail "a connection from codexrun gave exit $code (want 70)"

help=$(as_cli /usr/local/bin/codex exec --help 2>&1)
missing=""
for flag in --json --ephemeral --skip-git-repo-check --sandbox read-only --model --config; do
  case "$help" in *"$flag"*) ;; *) missing="$missing $flag";; esac
done
[ -z "$missing" ] && pass "the pinned CLI knows every flag the worker uses" \
  || fail "flags the pinned CLI does not list in 'codex exec --help':$missing"

# --- the CLI's user cannot read the worker's things, and the other way round ---
echo canary > /data/private/.selftest-canary && chown hub:hub /data/private/.selftest-canary
echo canary > /run/hub/.selftest-canary && chown hub:hub /run/hub/.selftest-canary
as_hub cat /data/private/.selftest-canary /run/hub/.selftest-canary >/dev/null 2>&1 \
  && as_hub ls /tmp/hub >/dev/null 2>&1 && as_cli ls /data/codex >/dev/null 2>&1 \
  && pass "each user can read its own files (the control for the four refusals below)" \
  || fail "a user cannot read its own files, so the refusals below would test nothing"
as_cli cat /data/private/.selftest-canary >/dev/null 2>&1 && fail "codexrun can read /data/private" \
  || pass "codexrun cannot read the private content"
as_cli cat /run/hub/.selftest-canary >/dev/null 2>&1 && fail "codexrun can read /run/hub (key files)" \
  || pass "codexrun cannot read the worker's key files"
as_cli ls /tmp/hub >/dev/null 2>&1 && fail "codexrun can list the worker's temp folder" \
  || pass "codexrun cannot list the worker's temp folder"
as_hub ls /data/codex >/dev/null 2>&1 && fail "hub can list the CLI's login folder" \
  || pass "hub cannot list the CLI's login folder"
rm -f /data/private/.selftest-canary /run/hub/.selftest-canary

# No model session log is kept at rest: every run is ephemeral but the limit reading, and the
# gate deletes the log that one writes. Searched as codexrun (its folder; the control above shows
# it can list it); a search that fails is a failure, not a pass.
sessions=/data/codex/.codex/sessions
if ! as_cli test -e "$sessions"; then pass "no model session log at rest (no sessions folder)"
elif left=$(as_cli find "$sessions" ! -type d 2>&1); then
  [ -z "$left" ] && pass "no model session log at rest" \
    || fail "model session logs at rest: $(printf '%s\n' "$left" | head -3 | tr '\n' ' ')"
else fail "could not search the model's sessions folder: $left"
fi

# A process's environment is read as a user, never as root: in a container root lacks the
# capability to read another user's /proc/<pid>/environ, so a read as root fails for every
# process and proves nothing. A process's own user can read it.
read_environ() {  # read_environ <as_hub|as_cli> <pid>: its variables, one a line; fails when unreadable
  "$1" /bin/sh -c 'tr "\000" "\n" < "/proc/$0/environ"' "$2" 2>/dev/null
}

env -i SELFTEST_CANARY=selftest-secret-value setpriv --reuid=hub --regid=hub --clear-groups -- sleep 30 &
canary_pid=$!
sleep 0.5
case "$(read_environ as_hub "$canary_pid")" in
  *SELFTEST_CANARY=selftest-secret-value*)
    read_environ as_cli "$canary_pid" >/dev/null && fail "codexrun can read a hub process's environment" \
      || pass "codexrun cannot read a hub process's environment (hub can)";;
  *) fail "the canary process's environment cannot be read even as hub, so nothing was tested";;
esac
kill "$canary_pid" 2>/dev/null

# The gate runs as codexrun (its shell loop and the Python server both match), so it is read
# as codexrun. No gate process, or one whose environment cannot be read, is a failure.
gates=0; unread=""; leaks=""
for d in /proc/[0-9]*; do
  case "$(tr '\0' ' ' < "$d/cmdline" 2>/dev/null)" in
    *hub_model_gate.py*serve*)
      gates=$((gates + 1))
      if ! gate_env=$(read_environ as_cli "${d#/proc/}") || [ -z "$gate_env" ]; then
        unread="$unread ${d#/proc/}"
      elif printf '%s\n' "$gate_env" | grep -Eq '^(HUB_DATABASE|HUB_LOG_SALT|HUB_BQ|PG|GOOGLE_)'; then
        leaks="$leaks ${d#/proc/}"
      fi;;
  esac
done
if [ $gates = 0 ]; then fail "no model gate process found, so its environment was not checked"
elif [ -n "$unread" ]; then fail "the environment of gate process(es)$unread cannot be read as codexrun"
elif [ -n "$leaks" ]; then fail "the gate process(es)$leaks see worker settings"
else pass "the gate's environment holds none of the worker's settings ($gates processes read as codexrun)"
fi

# A write must be refused for want of permission. Under a read-only root (CI runs the image
# with --read-only) every write fails whoever tries, so ownership and modes are checked instead.
no_write() {  # no_write <as_hub|as_cli> <user> <folder>
  if out=$("$1" touch "$3/.selftest" 2>&1); then
    rm -f "$3/.selftest"; fail "$2 can write into $3"; return
  fi
  case "$out" in
    *"Permission denied"*) pass "$2 cannot write into $3";;
    *"Read-only file system"*)
      open=$(find "$3" -xdev ! -type l \( -user "$2" -o -group "$2" -perm -0020 -o -perm -0002 \) 2>/dev/null)
      code=$?
      if [ $code != 0 ]; then fail "could not check who may write into $3 (exit $code)"
      elif [ -z "$open" ]; then pass "$2 cannot write into $3 (read-only root; nothing in it is $2's or writable by $2)"
      else fail "$2 could write into $3 on a writable root: $(printf '%s\n' "$open" | head -3 | tr '\n' ' ')"
      fi;;
    *) fail "could not test whether $2 can write into $3: $out";;
  esac
}
no_write as_hub hub /opt/venv
no_write as_cli codexrun /usr/local/bin

# --- the worker's own start-up check, as far as the environment allows ---
if [ -n "${HUB_SELFTEST_CHECK_EXIT:-}" ]; then
  # shellcheck disable=SC2086
  setpriv --reuid=hub --regid=hub $DROP -- env HOME=/tmp/hub TMPDIR=/tmp/hub python -m hub_worker --check
  code=$?
  [ "$code" = "$HUB_SELFTEST_CHECK_EXIT" ] && pass "python -m hub_worker --check exited $code as expected" \
    || fail "python -m hub_worker --check exited $code (want $HUB_SELFTEST_CHECK_EXIT)"
fi

[ $failed = 0 ] && echo "selftest: all checks passed" || echo "selftest: FAILED"
exit $failed
