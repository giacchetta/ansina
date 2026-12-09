#!/usr/bin/env bash
# `make opencode-github-mcp-smoke` — the real-server, real-token check for the GitHub
# MCP server behind `[opencode.mcp.github]` (issue #109). Ansina has no GitHub-specific
# code; this proves the operator configuration end to end: a plain `ansina` daemon with
# [opencode] enabled against a REAL `opencode`, a REAL model and the REAL
# `github-mcp-server`, then `opencode_github_mcp_smoke_verify.py` checks what actually
# happened (see its docstring for the list), never the HTTP 202 or the model's words.
#
# Unlike `opencode-mcp-smoke.sh` it adds no MCP table: it tests the base config's own
# `[opencode.mcp.github]` (`ANSINA_SMOKE_BASE_CONFIG`, default `ansina.toml`), exactly
# as the service would load it. The token and the model's key come from the env file
# (`ANSINA_SMOKE_ENV_FILE`, default `.env`), sourced as the launchd service does and
# never printed. Besides the token variable the config's `{env:VARNAME}` names, the
# env file (or environment) must set:
#
#   ANSINA_SMOKE_GITHUB_ALLOWED_REPOS  comma-separated owner/name: every repo the
#                                      token is meant to reach (the first one is read)
#   ANSINA_SMOKE_GITHUB_DENIED_REPOS   comma-separated PRIVATE owner/name the token
#                                      is not granted (a public repo is readable by
#                                      any token, so it would prove nothing)
#
# Before anything boots, the verifier's `preflight` refuses a token that cannot read an
# allowed repo or that can read a denied one. Heart, Brain, dev mode and the S3 upload
# are forced off and the database, spool, workspace and ports are scratch ones, so this
# never touches a running service.
#
# Needs a real `opencode`, `github-mcp-server`, a model and the network, which neither
# CI leg has, so it stays out of `check`. `make remote-opencode-github-mcp` runs it on
# the Mac Mini.
#
# Deliberately `set -uo pipefail` without `-e` (same reasoning as `opencode-smoke.sh`):
# a failure must still reach the diagnostics, not abort before they print.
set -uo pipefail

cd "$(dirname "$0")/.."

UV="$(command -v uv 2>/dev/null || echo "$HOME/.local/bin/uv")"
SCRATCH="${TMPDIR:-/tmp}/ansina-opencode-github-mcp-smoke"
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
    echo "No $ENV_FILE: the token and the model's key must already be in the environment." >&2
fi

if [ ! -f "$BASE_CONFIG" ]; then
    echo "No $BASE_CONFIG: the check needs the host's real [opencode.mcp.github]." >&2
    exit 2
fi
cp "$BASE_CONFIG" "$SCRATCH/ansina.toml"

export ANSINA_SMOKE_SCRATCH="$SCRATCH"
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

VERIFY=("$UV" run python scripts/opencode_github_mcp_smoke_verify.py)

echo "Probing the token against the allowed and denied repos before booting anything ..." >&2
"${VERIFY[@]}" preflight
preflight_code=$?
if [ "$preflight_code" -ne 0 ]; then
    echo "OpenCode GitHub MCP smoke: not run (preflight exit $preflight_code)" >&2
    exit "$preflight_code"
fi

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

echo "Verifying the GitHub MCP server with a real-model run ..." >&2
"${VERIFY[@]}" run
exit_code=$?

echo "Stopping the daemon ..." >&2
kill "$daemon_pid" 2>/dev/null || true
wait "$daemon_pid" 2>/dev/null || true
trap - EXIT

# Nothing of ours may outlive the daemon: no supervised server, nothing on its port.
leftover="$(ps -eo pid=,args= | grep -E "opencode serve.*--port $OPENCODE_PORT" | grep -v grep || true)"
if [ -n "$leftover" ]; then
    echo "FAIL: process(es) left behind after the daemon stopped:" >&2
    echo "$leftover" >&2
    exit_code=1
fi
if (exec 3<>"/dev/tcp/127.0.0.1/$OPENCODE_PORT") 2>/dev/null; then
    echo "FAIL: something still listens on 127.0.0.1:$OPENCODE_PORT after the daemon stopped" >&2
    exit_code=1
fi

echo "--- run.log warnings/errors ---" >&2
grep -E '"level":"(WARNING|ERROR)"' "$SCRATCH/run.log" | cut -c1-300 | tail -n 20 >&2 || true

if [ "$exit_code" = "0" ]; then
    echo "OpenCode GitHub MCP smoke: PASS" >&2
else
    echo "OpenCode GitHub MCP smoke: FAIL (exit $exit_code)" >&2
fi
exit "$exit_code"
