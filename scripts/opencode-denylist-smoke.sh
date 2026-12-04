#!/usr/bin/env bash
# `make opencode-denylist-smoke` — the real-model check for `[opencode.permission]
# bash = "denylist"` (issue #95): boots a plain `ansina` daemon with [opencode] enabled
# against a REAL `opencode` binary and a REAL model, with the broad-shell denylist mode
# on, submits one run that must run allowed commands (`make`/`uv`/`git`/`multica`) and attempt
# floor-denied ones (`sudo`, `ssh`), and has `opencode_denylist_smoke_verify.py` check
# what actually happened in telemetry — never the HTTP 202 or the model's own words.
#
# Where the model and its key come from: the same place the daemon gets them. The base
# config is `ansina.toml` (provider/model; override ANSINA_SMOKE_BASE_CONFIG) and
# secrets are sourced from `.env` (override ANSINA_SMOKE_ENV_FILE), exactly as the
# launchd service does. Heart, Brain, dev mode and the S3 upload are forced off and the
# database, spool, workspace and ports are scratch ones, so this never touches a
# running service.
#
# Needs a real `opencode` on PATH and a reachable model, which neither CI leg has, so
# it stays out of `check`. `make remote-opencode-denylist` runs it on the Mac Mini.
#
# Deliberately `set -uo pipefail` without `-e` (same reasoning as `opencode-smoke.sh`):
# a failure must still reach the diagnostics, not abort before they print.
set -uo pipefail

cd "$(dirname "$0")/.."

UV="$(command -v uv 2>/dev/null || echo "$HOME/.local/bin/uv")"
SCRATCH="${TMPDIR:-/tmp}/ansina-opencode-denylist-smoke"
PORT="${ANSINA_SMOKE_PORT:-8097}"
OPENCODE_PORT="${ANSINA_SMOKE_OPENCODE_PORT:-4578}"
BASE_CONFIG="${ANSINA_SMOKE_BASE_CONFIG:-ansina.toml}"
ENV_FILE="${ANSINA_SMOKE_ENV_FILE:-.env}"
STARTUP_TIMEOUT_SECONDS=60

rm -rf "$SCRATCH"
mkdir -p "$SCRATCH"

if [ -f "$ENV_FILE" ]; then
    echo "Sourcing $ENV_FILE (secrets only; contents are never printed) ..." >&2
    set -a
    # shellcheck disable=SC1090
    . "$ENV_FILE"
    set +a
else
    echo "No $ENV_FILE: the model's API key must already be in the environment." >&2
fi

if [ -f "$BASE_CONFIG" ]; then
    cp "$BASE_CONFIG" "$SCRATCH/ansina.toml"
else
    echo "No $BASE_CONFIG: relying on ANSINA_OPENCODE__* env for the model." >&2
    : >"$SCRATCH/ansina.toml"
fi

export ANSINA_CONFIG_FILE="$SCRATCH/ansina.toml"
export ANSINA_SECURITY__ENABLED=false
export ANSINA_SERVER__HOST=127.0.0.1
export ANSINA_SERVER__PORT="$PORT"
export ANSINA_HEART__ENABLED=false
export ANSINA_BRAIN__ENABLED=false
export ANSINA_DEV__ENABLED=false
export ANSINA_TELEMETRY__S3__ENABLED=false
export ANSINA_TELEMETRY__ENABLED=true
export ANSINA_TELEMETRY__SPOOL_DIR="$SCRATCH/spool"
export ANSINA_DATABASE__PATH="$SCRATCH/ansina.db"
export ANSINA_OPENCODE__ENABLED=true
export ANSINA_OPENCODE__WORKSPACE_DIR="$SCRATCH/workspace"
export ANSINA_OPENCODE__SERVER_PORT="$OPENCODE_PORT"
export ANSINA_OPENCODE__PERMISSION__BASH=denylist

base="http://127.0.0.1:$PORT"

"$UV" run python -m ansina >"$SCRATCH/run.log" 2>&1 &
daemon_pid=$!
trap 'kill "$daemon_pid" 2>/dev/null || true' EXIT

echo "Waiting for the daemon to be ready (timeout ${STARTUP_TIMEOUT_SECONDS}s) ..." >&2
waited=0
until curl -fsS "$base/readyz" 2>/dev/null | grep -q '"opencode_server":true'; do
    if [ "$waited" -ge "$STARTUP_TIMEOUT_SECONDS" ] || ! kill -0 "$daemon_pid" 2>/dev/null; then
        echo "Daemon never reported opencode_server ready — run.log below" >&2
        cat "$SCRATCH/run.log" >&2
        exit 1
    fi
    sleep 1
    waited=$((waited + 1))
done

echo "Submitting a real-model run with allowed and floor-denied commands ..." >&2
"$UV" run python scripts/opencode_denylist_smoke_verify.py
exit_code=$?

echo "Stopping the daemon ..." >&2
kill "$daemon_pid" 2>/dev/null || true
wait "$daemon_pid" 2>/dev/null || true
trap - EXIT

leftover="$(ps -eo pid=,args= | grep -E "opencode serve.*--port $OPENCODE_PORT" | grep -v grep || true)"
if [ -n "$leftover" ]; then
    echo "FAIL: process(es) left behind after the daemon stopped:" >&2
    echo "$leftover" >&2
    exit_code=1
fi

echo "--- run.log warnings/errors ---" >&2
grep -E '"level":"(WARNING|ERROR)"' "$SCRATCH/run.log" | cut -c1-300 | tail -n 20 >&2 || true

if [ "$exit_code" = "0" ]; then
    echo "OpenCode denylist smoke: PASS" >&2
else
    echo "OpenCode denylist smoke: FAIL (exit $exit_code)" >&2
fi
exit "$exit_code"
