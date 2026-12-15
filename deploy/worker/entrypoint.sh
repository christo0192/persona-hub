#!/bin/sh
# Entrypoint of the worker image. Starts as root only to prepare folders and secrets, then
# drops to unprivileged users for good; no root process of ours is left running.
#
# Users (fixed ids, made in the Dockerfile):
#   hub       (10001)  runs the worker; owns /data/private, /run/hub (key files) and /tmp/hub
#   codexrun  (10002)  runs the model CLI through the model gate; owns /data/codex (the CLI's
#                      login) and /tmp/hub-gate (per-run scratch folders). It cannot read
#                      anything of hub's, nor hub's process environment.
# The worker reaches the CLI only through the gate's socket in /run/hub-gate (see
# /usr/local/lib/hub-model/hub_model_gate.py for why and how).
#
# Modes (HUB_RUN_MODE, default auto; a file /data/HOLD forces hold):
#   auto          service from an hour before HUB_WORK_START until HUB_WORK_STOP (IST), else housekeeping
#   service       python -m hub_worker               (the loops; exits 0 at HUB_WORK_STOP)
#   housekeeping  python -m hub_worker --housekeeping (the nightly list; exits 0)
#   check         python -m hub_worker --check
#   hold          start nothing but the gate and wait, for maintenance over `fly ssh console`
#   selftest      the isolation and pin checks of /usr/local/lib/hub-model/selftest.sh
#
# Secrets arrive as environment variables (Fly secrets). HUB_BQ_KEY_JSON_B64 (the BigQuery
# service-account key, base64) is written to /run/hub/bq-key.json (hub, 0400) and removed from
# the environment; HUB_BQ_CREDENTIALS then points at the file. HUB_BQ_ARCHIVE_KEY_JSON_B64 (a separate
# writer key of the warehouse archive, optional) goes the same way to /run/hub/bq-archive-key.json and
# HUB_BQ_ARCHIVE_CREDENTIALS.
set -eu
umask 077

HUB_USER=hub
CLI_USER=codexrun
HUB_UID=10001
DATA=/data
LIB=/usr/local/lib/hub-model
DROP="--clear-groups --inh-caps=-all --bounding-set=-all --no-new-privs"

say() { echo "hub-entrypoint: $*" >&2; }

if [ "$(id -u)" != 0 ]; then
  say "must start as root (it drops to the worker and CLI users itself)"
  exit 2
fi

prepare() {
  mkdir -p "$DATA"
  chmod 0755 "$DATA"
  install -d -o "$HUB_USER" -g "$HUB_USER" -m 0700 "$DATA/private"
  install -d -o "$CLI_USER" -g "$CLI_USER" -m 0700 "$DATA/codex" "$DATA/codex/.codex"
  # files put on the volume as root (fly ssh sftp) become the right user's, readable by it only
  chown -R "$HUB_USER:$HUB_USER" "$DATA/private"
  chmod -R u+rwX,go-rwx "$DATA/private"
  chown -R "$CLI_USER:$CLI_USER" "$DATA/codex"
  chmod -R u+rwX,go-rwx "$DATA/codex"
  install -d -o "$CLI_USER" -g "$HUB_USER" -m 2750 /run/hub-gate
  install -d -o "$HUB_USER" -g "$HUB_USER" -m 0700 /run/hub
  install -d -o "$HUB_USER" -g "$HUB_USER" -m 0700 /tmp/hub
  install -d -o "$CLI_USER" -g "$CLI_USER" -m 0700 /tmp/hub-gate
  # the platform's own folder (an API socket among others) is root's business only
  if [ -d /.fly ]; then chmod 0700 /.fly; fi

  if [ -n "${HUB_BQ_KEY_JSON_B64:-}" ]; then
    rm -f /run/hub/bq-key.json
    if ! printf '%s' "$HUB_BQ_KEY_JSON_B64" | base64 -d > /run/hub/bq-key.json 2>/dev/null; then
      say "HUB_BQ_KEY_JSON_B64 is not valid base64"
      exit 2
    fi
    chown "$HUB_USER:$HUB_USER" /run/hub/bq-key.json
    chmod 0400 /run/hub/bq-key.json
    export HUB_BQ_CREDENTIALS=/run/hub/bq-key.json
  fi
  unset HUB_BQ_KEY_JSON_B64
  # the warehouse archive's writer key, when it is a separate one (else HUB_BQ_ARCHIVE_CREDENTIALS
  # may name the read key's file above)
  if [ -n "${HUB_BQ_ARCHIVE_KEY_JSON_B64:-}" ]; then
    rm -f /run/hub/bq-archive-key.json
    if ! printf '%s' "$HUB_BQ_ARCHIVE_KEY_JSON_B64" | base64 -d > /run/hub/bq-archive-key.json 2>/dev/null; then
      say "HUB_BQ_ARCHIVE_KEY_JSON_B64 is not valid base64"
      exit 2
    fi
    chown "$HUB_USER:$HUB_USER" /run/hub/bq-archive-key.json
    chmod 0400 /run/hub/bq-archive-key.json
    export HUB_BQ_ARCHIVE_CREDENTIALS=/run/hub/bq-archive-key.json
  fi
  unset HUB_BQ_ARCHIVE_KEY_JSON_B64
}

start_gate() {
  # A clean environment built from fixed values: nothing of the worker's reaches the CLI.
  # shellcheck disable=SC2086
  env -i PATH=/usr/local/bin:/usr/bin:/bin HOME="$DATA/codex" CODEX_HOME="$DATA/codex/.codex" \
    LANG=C.UTF-8 TZ=UTC HUB_GATE_ALLOW_UID="$HUB_UID" \
    setpriv --reuid="$CLI_USER" --regid="$CLI_USER" $DROP -- \
    /bin/sh -c 'while :; do
        /usr/local/bin/python3 -I -S '"$LIB"'/hub_model_gate.py serve
        echo "hub-model-gate: stopped (exit $?); restarting in 2 s" >&2
        sleep 2
      done' &
}

minutes_of() {  # "HH:MM" -> minutes after midnight
  h=${1%%:*}; m=${1##*:}
  h=${h#0}; m=${m#0}
  echo $(( ${h:-0} * 60 + ${m:-0} ))
}

pick_mode() {
  ist=$(( ($(date -u +%-H) * 60 + $(date -u +%-M) + 330) % 1440 ))
  start=$(( $(minutes_of "${HUB_WORK_START:-08:00}") - 60 ))
  stop=$(minutes_of "${HUB_WORK_STOP:-22:00}")
  if [ "$ist" -ge "$start" ] && [ "$ist" -lt "$stop" ]; then echo service; else echo housekeeping; fi
}

as_hub() {
  # shellcheck disable=SC2086
  exec setpriv --reuid="$HUB_USER" --regid="$HUB_USER" $DROP -- \
    env HOME=/tmp/hub TMPDIR=/tmp/hub "$@"
}

mode="${HUB_RUN_MODE:-auto}"
if [ "${1:-}" = selftest ]; then mode=selftest; fi
if [ -f "$DATA/HOLD" ] && [ "$mode" != selftest ]; then mode=hold; fi
if [ "$mode" = auto ]; then mode=$(pick_mode); fi

prepare
# Nothing can run without the private content (a first deployment, or a new volume): wait for
# it instead of failing and restarting until the restart limit is reached.
private_dir="${HUB_PRIVATE_DIR:-$DATA/private}"
case "$mode" in
  service|housekeeping|check)
    if [ -z "$(ls -A "$private_dir" 2>/dev/null)" ]; then
      say "the private content is missing in $private_dir: holding (upload it, then restart the machine)"
      mode=hold
    fi;;
esac
start_gate

case "$mode" in
  service)
    say "mode service"
    # the watchdog watches this shell's pid, which `exec` hands on to the worker
    # shellcheck disable=SC2086
    env -i PATH=/usr/local/bin:/usr/bin:/bin HUB_HEALTH_PORT="${HUB_HEALTH_PORT:-8080}" \
      HUB_WATCHDOG_GRACE_S="${HUB_WATCHDOG_GRACE_S:-600}" HUB_WATCHDOG_STALE_S="${HUB_WATCHDOG_STALE_S:-300}" \
      setpriv --reuid="$HUB_USER" --regid="$HUB_USER" $DROP -- \
      /usr/local/bin/python3 -I -S "$LIB/hub_watchdog.py" "$$" &
    as_hub python -m hub_worker
    ;;
  housekeeping)
    say "mode housekeeping"
    as_hub python -m hub_worker --housekeeping
    ;;
  check)
    say "mode check"
    as_hub python -m hub_worker --check
    ;;
  hold)
    say "mode hold: nothing runs but the model gate (remove $DATA/HOLD or unset HUB_RUN_MODE=hold, then restart)"
    as_hub sleep infinity
    ;;
  selftest)
    exec "$LIB/selftest.sh"
    ;;
  *)
    say "unknown HUB_RUN_MODE '$mode' (auto, service, housekeeping, check, hold)"
    exit 2
    ;;
esac
