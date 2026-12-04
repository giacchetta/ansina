#!/usr/bin/env bash
# Runs ON the remote host, inside the throwaway worktree `remote-opencode-denylist.sh`
# created: `scripts/remote-opencode-denylist-run.sh <main-checkout-path>`. Mirrors
# `remote-opencode-run.sh`: tee the smoke to a fixed log and leave its exit code in a
# sentinel file the local driver polls.
#
# The worktree has no gitignored files, so the host's real `ansina.toml` and `.env`
# are taken from the main checkout (named by $1) — read-only, never copied back.
set -uo pipefail

main_checkout="${1:?usage: remote-opencode-denylist-run.sh <main-checkout-path>}"
scratch="/tmp/ansina-opencode-denylist-remote"

cd "$(dirname "$0")/.."
mkdir -p "$scratch"

export ANSINA_SMOKE_BASE_CONFIG="$main_checkout/ansina.toml"
export ANSINA_SMOKE_ENV_FILE="$main_checkout/.env"

{
    git log -1 --format='opencode-denylist-smoking %h (%s)'
    scripts/opencode-denylist-smoke.sh
} 2>&1 | tee "$scratch/run.log"

echo "${PIPESTATUS[0]}" >"$scratch/.exit"
