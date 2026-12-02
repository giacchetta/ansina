#!/usr/bin/env bash
# The half of `make remote-preflight` (issue #85) that runs ON the Mac Mini, streamed
# over ssh stdin by `scripts/remote-preflight.sh`. Runs `scripts/preflight_report.py`
# from the deploy checkout and propagates its exit status (0 both pass, 1 a check
# skipped, 2 invalid config or no `.env`).
#
# The preflight must see what the *service* sees, not what this ssh shell holds. The
# service is `/bin/sh -c 'set -a; . ./.env; set +a; exec uv run ...'` with only HOME and
# PATH to start from (deploy/launchd/com.ansina.daemon.plist), so this does the same
# under `env -i`: a clean environment, the service's PATH (uv's directory + system
# dirs, as in install-service.sh), then `.env`. A binary that only resolves on an
# interactive PATH therefore fails here the way it would under launchd.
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
    if [ ! -f .env ]; then
        echo "$DEPLOY_PATH/.env not found: the service needs it. See .env.example." >&2
        return 2
    fi

    local uv_bin service_path
    uv_bin="$(command -v uv)" || { echo "uv not found on PATH." >&2; return 2; }
    service_path="$(dirname "$uv_bin"):/usr/bin:/bin:/usr/sbin:/sbin"

    # `--extra mlx` matches the service's own `uv run`, so this never flips the
    # environment the daemon uses.
    env -i HOME="$HOME" PATH="$service_path" /bin/sh -c \
        'set -a; . ./.env; set +a; exec "$0" run --extra mlx python scripts/preflight_report.py' \
        "$uv_bin"
}

main "$@"
exit $?
