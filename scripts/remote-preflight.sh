#!/usr/bin/env bash
# Local driver for `make remote-preflight` (issue #85): runs the daemon's real Vector
# and OpenCode `preflight()` on the Mac Mini and prints each check's verdict, so a
# silently skipped sidecar/executor is a visible answer before the service is started.
# Same shape as `scripts/remote-deploy.sh`: config from the gitignored `.envrc`, every
# ssh command string lives here.
#
# Read-only and checks what is *installed*: it runs against the deploy checkout as it
# currently stands, so `make remote-deploy` first if you want the latest commit judged.
# The remote half (`scripts/remote-preflight-run.sh`) is streamed over ssh stdin, so it
# works even before the host's checkout contains it.
set -euo pipefail

cd "$(dirname "$0")/.."

ANSINA_REMOTE_SHELL="${ANSINA_REMOTE_SHELL:-zsh}"

if [ -z "${ANSINA_REMOTE_HOST:-}" ]; then
    cat >&2 <<'MSG'
ANSINA_REMOTE_HOST is not set.

Add to your .envrc (gitignored — not written by this script):

  export ANSINA_REMOTE_HOST=<user@host>
  export ANSINA_REMOTE_PATH=<path to the ansina checkout on that host>

Optional: ANSINA_DEPLOY_PATH (deploy checkout, defaults to ANSINA_REMOTE_PATH).
MSG
    exit 2
fi
DEPLOY_PATH="${ANSINA_DEPLOY_PATH:-${ANSINA_REMOTE_PATH:-}}"
if [ -z "$DEPLOY_PATH" ]; then
    echo "Set ANSINA_DEPLOY_PATH (or ANSINA_REMOTE_PATH) to the deploy checkout." >&2
    exit 2
fi

squote() {
    printf "'%s'" "$(printf '%s' "$1" | sed "s/'/'\\\\''/g")"
}

echo "Preflighting $ANSINA_REMOTE_HOST:$DEPLOY_PATH ..." >&2
remote_cmd="env DEPLOY_PATH=$(squote "$DEPLOY_PATH") bash -s"
exec ssh "$ANSINA_REMOTE_HOST" "$ANSINA_REMOTE_SHELL -lc $(squote "$remote_cmd")" \
    < scripts/remote-preflight-run.sh
