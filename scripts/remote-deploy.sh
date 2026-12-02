#!/usr/bin/env bash
# Local driver for `make remote-deploy` (issue #84): on-demand deploy of origin/main
# to the Mac Mini service, with health check and automatic rollback. Same shape as
# `scripts/remote-heart.sh`: config from the gitignored `.envrc`, every ssh command
# string lives here. Refuses a dirty worktree or an unpushed HEAD *before any ssh*.
#
# The remote half (`scripts/remote-deploy-run.sh`) is streamed over ssh stdin so a
# first deploy works even though the Mac Mini's checkout does not have it yet.
#
# Needs a one-time sudoers rule on the Mac Mini allowing exactly
#   launchctl kickstart -k system/com.ansina.daemon
# without a password (see docs/service.md).
set -euo pipefail

cd "$(dirname "$0")/.."

ANSINA_REMOTE_SHELL="${ANSINA_REMOTE_SHELL:-zsh}"
DEPLOY_REF="${DEPLOY_REF:-origin/main}"
DEPLOY_TIMEOUT="${DEPLOY_TIMEOUT:-60}"

if [ -z "${ANSINA_REMOTE_HOST:-}" ]; then
    cat >&2 <<'MSG'
ANSINA_REMOTE_HOST is not set.

Add to your .envrc (gitignored — not written by this script):

  export ANSINA_REMOTE_HOST=<user@host>
  export ANSINA_REMOTE_PATH=<path to the ansina checkout on that host>

Optional: ANSINA_DEPLOY_PATH (deploy checkout, defaults to ANSINA_REMOTE_PATH),
ANSINA_URL (default http://127.0.0.1:8000, as seen from the host), DEPLOY_TIMEOUT.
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

if [ -n "$(git status --porcelain)" ]; then
    echo "Local worktree is dirty. Commit or stash before deploying." >&2
    exit 2
fi

branch="$(git rev-parse --abbrev-ref HEAD)"
git fetch origin "$branch" >&2
local_sha="$(git rev-parse HEAD)"
pushed_sha="$(git rev-parse "origin/$branch")"
if [ "$local_sha" != "$pushed_sha" ]; then
    echo "HEAD ($local_sha) is not pushed to origin/$branch ($pushed_sha)." >&2
    echo "Run 'git push' first." >&2
    exit 2
fi

echo "Deploying $DEPLOY_REF to $ANSINA_REMOTE_HOST:$DEPLOY_PATH ..." >&2
remote_env="DEPLOY_PATH=$(squote "$DEPLOY_PATH") DEPLOY_REF=$(squote "$DEPLOY_REF")"
remote_env+=" DEPLOY_TIMEOUT=$(squote "$DEPLOY_TIMEOUT")"
[ -n "${ANSINA_URL:-}" ] && remote_env+=" ANSINA_URL=$(squote "$ANSINA_URL")"
remote_cmd="env $remote_env bash -s"
exec ssh "$ANSINA_REMOTE_HOST" "$ANSINA_REMOTE_SHELL -lc $(squote "$remote_cmd")" \
    < scripts/remote-deploy-run.sh
