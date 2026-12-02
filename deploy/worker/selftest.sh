#!/bin/sh
# Isolation and pin checks inside the worker image. Run as root:
#   - in CI: `docker run ... <image> selftest` (the entrypoint prepares folders and starts the
#     gate first), with HUB_SELFTEST_CHECK_EXIT=3 because CI has no database;
#   - on the Fly machine: `fly ssh console`, then /usr/local/lib/hub-model/selftest.sh
#     (uses the gate that is already running; the worker check is skipped unless
#     HUB_SELFTEST_CHECK_EXIT is set).
# Prints PASS or FAIL per check and exits 1 when any check fails.
# `test && pass || fail` is safe here: pass and fail only echo (and set a flag), so they succeed.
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

suid=$(find / -xdev \( -perm -4000 -o -perm -2000 \) -type f 2>/dev/null | head -5)
[ -z "$suid" ] && pass "no setuid or setgid programs" || fail "setuid or setgid programs: $suid"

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
as_cli cat /data/private/.selftest-canary >/dev/null 2>&1 && fail "codexrun can read /data/private" \
  || pass "codexrun cannot read the private content"
as_cli cat /run/hub/.selftest-canary >/dev/null 2>&1 && fail "codexrun can read /run/hub (key files)" \
  || pass "codexrun cannot read the worker's key files"
as_cli ls /tmp/hub >/dev/null 2>&1 && fail "codexrun can list the worker's temp folder" \
  || pass "codexrun cannot list the worker's temp folder"
as_hub ls /data/codex >/dev/null 2>&1 && fail "hub can list the CLI's login folder" \
  || pass "hub cannot list the CLI's login folder"
rm -f /data/private/.selftest-canary /run/hub/.selftest-canary

env -i SELFTEST_CANARY=selftest-secret-value setpriv --reuid=hub --regid=hub --clear-groups -- sleep 30 &
canary_pid=$!
sleep 0.5
as_cli cat "/proc/$canary_pid/environ" >/dev/null 2>&1 && fail "codexrun can read a hub process's environment" \
  || pass "codexrun cannot read a hub process's environment"
kill "$canary_pid" 2>/dev/null

leaks=""
for d in /proc/[0-9]*; do
  case "$(tr '\0' ' ' < "$d/cmdline" 2>/dev/null)" in
    *hub_model_gate.py*serve*)
      if tr '\0' '\n' < "$d/environ" 2>/dev/null | grep -Eq '^(HUB_DATABASE|HUB_LOG_SALT|HUB_BQ|PG|GOOGLE_)'; then
        leaks="$leaks ${d#/proc/}"
      fi;;
  esac
done
[ -z "$leaks" ] && pass "the gate's environment holds none of the worker's settings" \
  || fail "the gate process(es)$leaks see worker settings"

as_hub touch /opt/venv/.selftest >/dev/null 2>&1 && fail "hub can write into the installed program" \
  || pass "hub cannot write into the installed program"
as_cli touch /usr/local/bin/.selftest >/dev/null 2>&1 && fail "codexrun can write into /usr/local/bin" \
  || pass "codexrun cannot write into /usr/local/bin"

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
