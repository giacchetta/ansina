#!/usr/bin/env bash
# The half of `make remote-preflight` (issue #85) that runs ON the Mac Mini, streamed
# over ssh stdin by `scripts/remote-preflight.sh`. Runs `scripts/preflight_report.py`
# from the deploy checkout and propagates its exit status (0 both pass, 1 a check
# skipped, 2 invalid config).
#
# Environment: the service gets its secrets from its launchd plist, which is root-only
# and unreadable here. To make the report see the same variables, this sources the
# host's gitignored `.envrc` from the deploy checkout if one exists — it reads a file
# the human placed there and never writes one. Without it the report still runs and
# lists which secret names are unset in this shell.
#
# Env: DEPLOY_PATH (required) the deploy checkout.
set -euo pipefail

main() {
    [ -n "${DEPLOY_PATH:-}" ] || { echo "DEPLOY_PATH is not set." >&2; return 2; }
    cd "$DEPLOY_PATH"

    if [ ! -f scripts/preflight_report.py ]; then
        echo "scripts/preflight_report.py is missing from $DEPLOY_PATH." >&2
        echo "Run 'make remote-deploy' so the host has this commit, then retry." >&2
        return 2
    fi

    if [ -f .envrc ]; then
        echo "[preflight] sourcing $DEPLOY_PATH/.envrc" >&2
        # shellcheck disable=SC1091
        . ./.envrc
    fi

    # `--extra mlx` matches the service's own `uv run`, so this never flips the
    # environment the daemon uses.
    uv run --extra mlx python scripts/preflight_report.py
}

main "$@"
exit $?
