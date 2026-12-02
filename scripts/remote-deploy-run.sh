#!/usr/bin/env bash
# The half of `make remote-deploy` (issue #84) that runs ON the Mac Mini. The local
# driver (`scripts/remote-deploy.sh`) streams this file over ssh stdin, so the version
# that runs is always the one in the commit being driven — never whatever the deploy
# checkout currently holds, which this script is about to overwrite.
#
# Order: record the deployed commit -> fetch + check out the target ref -> `uv sync`
# -> restart the service -> poll /healthz + /readyz. On any failure after the
# checkout, check out the recorded commit, re-sync, restart, and exit non-zero.
# Untracked/ignored files (`ansina.toml`) are never touched: no `git clean`.
#
# Env (all optional except DEPLOY_PATH):
#   DEPLOY_PATH       deploy checkout
#   DEPLOY_REF        ref to deploy                  (default origin/main)
#   ANSINA_URL        daemon base URL                (default http://127.0.0.1:8000)
#   DEPLOY_TIMEOUT    seconds to wait for health     (default 60)
#   SYNC_CMD          dependency sync                (default uv sync --locked --extra mlx)
#   RESTART_CMD       service restart; the sudoers rule allows exactly this command
#                     (default sudo -n launchctl kickstart -k system/com.ansina.daemon)
set -euo pipefail

DEPLOY_REF="${DEPLOY_REF:-origin/main}"
ANSINA_URL="${ANSINA_URL:-http://127.0.0.1:8000}"
DEPLOY_TIMEOUT="${DEPLOY_TIMEOUT:-60}"
SYNC_CMD="${SYNC_CMD:-uv sync --locked --extra mlx}"
RESTART_CMD="${RESTART_CMD:-sudo -n launchctl kickstart -k system/com.ansina.daemon}"
POLL_INTERVAL_SECONDS="${POLL_INTERVAL_SECONDS:-2}"

log() { echo "[deploy] $*"; }

# Wait until /healthz and /readyz both answer 2xx; 0 = healthy, 1 = timed out.
wait_healthy() {
    local waited=0
    while true; do
        if curl -fsS --max-time 5 "$ANSINA_URL/healthz" >/dev/null 2>&1 \
            && curl -fsS --max-time 5 "$ANSINA_URL/readyz" >/dev/null 2>&1; then
            return 0
        fi
        if [ "$waited" -ge "$DEPLOY_TIMEOUT" ]; then
            return 1
        fi
        sleep "$POLL_INTERVAL_SECONDS"
        waited=$((waited + POLL_INTERVAL_SECONDS))
    done
}

# Check out $1 exactly (discarding tracked edits; ignored files survive), sync, restart.
install_commit() {
    git checkout --force --detach "$1"
    $SYNC_CMD
    $RESTART_CMD
}

main() {
    [ -n "${DEPLOY_PATH:-}" ] || { echo "DEPLOY_PATH is not set." >&2; return 2; }
    cd "$DEPLOY_PATH"

    local old_sha new_sha
    old_sha="$(git rev-parse HEAD)"
    git fetch --prune origin
    new_sha="$(git rev-parse "$DEPLOY_REF^{commit}")"
    log "old commit: $old_sha"
    log "new commit: $new_sha"

    if install_commit "$new_sha" && wait_healthy; then
        log "healthy: $ANSINA_URL/healthz + /readyz"
        log "deployed $old_sha -> $new_sha"
        return 0
    fi

    log "deploy of $new_sha FAILED (not healthy within ${DEPLOY_TIMEOUT}s); rolling back to $old_sha"
    if install_commit "$old_sha" && wait_healthy; then
        log "rolled back: $old_sha is serving again ($ANSINA_URL healthy)"
    else
        log "ROLLBACK FAILED: $old_sha is not healthy either; manual intervention needed"
    fi
    return 1
}

# Run inside a function and exit explicitly so bash never re-reads this file after
# the checkout rewrites it on disk.
main "$@"
exit $?
