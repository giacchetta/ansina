#!/usr/bin/env bash
# `make opencode-mcp-smoke` — the real-model check for `[opencode.mcp]`: boots a plain
# `ansina` daemon with [opencode] enabled against a REAL `opencode` binary and a REAL
# model, with two fake MCP servers configured (one local/stdio fed a secret through
# `environment`, one remote/HTTP that demands an `Authorization` header built from a
# second secret), submits one run that must call a tool of each, and has
# `opencode_mcp_smoke_verify.py` check what actually happened — never the HTTP 202 or
# the model's own words.
#
# Why a real model: OpenCode only offers MCP tools to the model when its permission
# set allows Code Mode's `execute` tool. A connected server (`GET /api/mcp` says
# `connected`) with no usable tools looks fine without a model; only a real run
# proves the model is offered and can call them.
#
# Where the model and its key come from: the same place the daemon gets them. The
# base config is `ansina.toml` (provider/model; override ANSINA_SMOKE_BASE_CONFIG)
# and secrets are sourced from `.env` (override ANSINA_SMOKE_ENV_FILE), exactly as the
# launchd service does. Heart, Brain, dev mode and the S3 upload are forced off and
# the database, spool, workspace and ports are scratch ones, so this never touches a
# running service. The two MCP secrets are random per run and exported only to this
# script's own environment (standing in for `.env`); nothing is written to `.env`.
#
# Needs a real `opencode` on PATH and a reachable model, which neither CI leg has, so
# it stays out of `check`. `make remote-opencode-mcp` runs it on the Mac Mini.
#
# Deliberately `set -uo pipefail` without `-e` (same reasoning as `opencode-smoke.sh`):
# a failure must still reach the diagnostics, not abort before they print.
set -uo pipefail

cd "$(dirname "$0")/.."

UV="$(command -v uv 2>/dev/null || echo "$HOME/.local/bin/uv")"
SCRATCH="${TMPDIR:-/tmp}/ansina-opencode-mcp-smoke"
PORT="${ANSINA_SMOKE_PORT:-8098}"
OPENCODE_PORT="${ANSINA_SMOKE_OPENCODE_PORT:-4577}"
MCP_PORT="${ANSINA_SMOKE_MCP_PORT:-4572}"
BASE_CONFIG="${ANSINA_SMOKE_BASE_CONFIG:-ansina.toml}"
ENV_FILE="${ANSINA_SMOKE_ENV_FILE:-.env}"
STARTUP_TIMEOUT_SECONDS=60

if ! command -v openssl >/dev/null 2>&1; then
    echo "openssl is required (generates the per-run MCP secrets)." >&2
    exit 2
fi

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

MULTICA_SECRET="$(openssl rand -hex 16)"
HTTP_MCP_TOKEN="$(openssl rand -hex 16)"
export MULTICA_SECRET HTTP_MCP_TOKEN
export PROBE_OUT="$SCRATCH/probe.txt"
export ANSINA_SMOKE_SCRATCH="$SCRATCH"
: >"$SCRATCH/http.log"

PY="$("$UV" run python -c 'import sys; print(sys.executable)')"

# The base config's [opencode]/[brain] provider settings carry over; the MCP tables
# are appended. (Env vars below override anything the base sets for paths/ports.)
if [ -f "$BASE_CONFIG" ]; then
    cp "$BASE_CONFIG" "$SCRATCH/ansina.toml"
else
    echo "No $BASE_CONFIG: relying on ANSINA_OPENCODE__* env for the model." >&2
    : >"$SCRATCH/ansina.toml"
fi
cat >>"$SCRATCH/ansina.toml" <<TOML

[opencode.mcp.fakestdio]
type = "local"
command = ["$PY", "$PWD/scripts/opencode_mcp_fake_stdio.py"]
environment = { PROBE_OUT = "$PROBE_OUT", MULTICA_SECRET = "{env:MULTICA_SECRET}" }

[opencode.mcp.fakehttp]
type = "remote"
url = "http://127.0.0.1:$MCP_PORT/mcp"
headers = { Authorization = "Bearer {env:HTTP_MCP_TOKEN}" }
TOML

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

base="http://127.0.0.1:$PORT"

"$PY" scripts/opencode_mcp_fake_http.py "$MCP_PORT" "$SCRATCH/http.log" \
    >"$SCRATCH/fake_http.out" 2>&1 &
http_pid=$!
"$UV" run python -m ansina >"$SCRATCH/run.log" 2>&1 &
daemon_pid=$!
trap 'kill "$daemon_pid" "$http_pid" 2>/dev/null || true' EXIT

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
# readyz only proves the server answers; give it a moment to finish connecting MCP.
sleep 5

echo "Submitting a real-model run that must call both MCP tools ..." >&2
"$UV" run python scripts/opencode_mcp_smoke_verify.py
exit_code=$?

echo "Stopping the daemon ..." >&2
kill "$daemon_pid" 2>/dev/null || true
wait "$daemon_pid" 2>/dev/null || true
kill "$http_pid" 2>/dev/null || true
wait "$http_pid" 2>/dev/null || true
trap - EXIT

# Nothing of ours may outlive the daemon: no supervised server, no MCP child, nothing
# on the ports it used.
leftover="$(ps -eo pid=,args= | grep -E "opencode serve.*--port $OPENCODE_PORT|opencode_mcp_fake_" | grep -v grep || true)"
if [ -n "$leftover" ]; then
    echo "FAIL: process(es) left behind after the daemon stopped:" >&2
    echo "$leftover" >&2
    exit_code=1
fi
for port in "$OPENCODE_PORT" "$MCP_PORT"; do
    if (exec 3<>"/dev/tcp/127.0.0.1/$port") 2>/dev/null; then
        echo "FAIL: something still listens on 127.0.0.1:$port after the daemon stopped" >&2
        exit_code=1
    fi
done

echo "--- run.log warnings/errors ---" >&2
grep -E '"level":"(WARNING|ERROR)"' "$SCRATCH/run.log" | cut -c1-300 | tail -n 20 >&2 || true

if [ "$exit_code" = "0" ]; then
    echo "OpenCode MCP smoke: PASS" >&2
else
    echo "OpenCode MCP smoke: FAIL (exit $exit_code)" >&2
fi
exit "$exit_code"
