#!/usr/bin/env bash
# Installs Ansina as a boot-surviving launchd system service on macOS (issue #83).
# Human-run, needs sudo:
#
#   sudo scripts/install-service.sh [--user <name>] [--uv <path>] [--log-dir <dir>]
#
# Renders deploy/launchd/com.ansina.daemon.plist (user, checkout, HOME, PATH, uv and
# log paths templated in), installs it into /Library/LaunchDaemons as root:wheel 0600
# (it may come to hold secrets — see docs/service.md), and loads it. Idempotent: if
# the rendered plist is byte-identical to the installed one and the job is loaded, it
# changes nothing. A changed plist is booted out and bootstrapped again.
set -euo pipefail

LABEL="com.ansina.daemon"
DEST="/Library/LaunchDaemons/${LABEL}.plist"

fail() { echo "install-service: $*" >&2; exit 1; }

if [ "$(id -u)" -ne 0 ]; then
    fail "must run as root — re-run with sudo"
fi
if [ "$(uname -s)" != "Darwin" ]; then
    fail "launchd is macOS-only"
fi

REPO="$(cd "$(dirname "$0")/.." && pwd -P)"
SERVICE_USER="${SUDO_USER:-}"
UV_BIN=""
LOG_DIR="/var/log/ansina"

while [ $# -gt 0 ]; do
    case "$1" in
        --user) SERVICE_USER="${2:?--user needs a value}"; shift 2 ;;
        --uv) UV_BIN="${2:?--uv needs a value}"; shift 2 ;;
        --log-dir) LOG_DIR="${2:?--log-dir needs a value}"; shift 2 ;;
        *) fail "unknown argument: $1" ;;
    esac
done

if [ -z "$SERVICE_USER" ] || [ "$SERVICE_USER" = "root" ]; then
    fail "pass --user <non-root service user> (or run via sudo from that user)"
fi
id "$SERVICE_USER" >/dev/null 2>&1 || fail "no such user: $SERVICE_USER"

HOME_DIR="$(dscl . -read "/Users/$SERVICE_USER" NFSHomeDirectory | awk '{print $2}')"
[ -d "$HOME_DIR" ] || fail "home directory not found: $HOME_DIR"

if [ -z "$UV_BIN" ]; then
    for candidate in "$HOME_DIR/.local/bin/uv" /opt/homebrew/bin/uv /usr/local/bin/uv; do
        if [ -x "$candidate" ]; then UV_BIN="$candidate"; break; fi
    done
fi
[ -x "$UV_BIN" ] || fail "uv not found — install it or pass --uv <path>"

PATH_VALUE="$(dirname "$UV_BIN"):/usr/bin:/bin:/usr/sbin:/sbin"

# Values are substituted into XML via sed: reject anything that could break either.
for value in "$SERVICE_USER" "$REPO" "$UV_BIN" "$LOG_DIR" "$HOME_DIR" "$PATH_VALUE"; do
    case "$value" in
        *[!A-Za-z0-9._/:@+-]*) fail "unsupported character in: $value" ;;
    esac
done

# The plist's wrapper sources $REPO/.env (secrets); the service cannot start without it,
# and it must not be readable by other users.
[ -f "$REPO/.env" ] || fail "$REPO/.env not found — create it from .env.example first"
env_mode="$(stat -f '%Lp' "$REPO/.env")"
[ "$env_mode" = "600" ] || fail "$REPO/.env must be mode 600 (is $env_mode): chmod 600 $REPO/.env"
[ "$(stat -f '%Su' "$REPO/.env")" = "$SERVICE_USER" ] || fail "$REPO/.env must be owned by $SERVICE_USER"

RENDERED="$(mktemp)"
trap 'rm -f "$RENDERED"' EXIT
sed \
    -e "s|@SERVICE_USER@|$SERVICE_USER|g" \
    -e "s|@DEPLOY_DIR@|$REPO|g" \
    -e "s|@UV_BIN@|$UV_BIN|g" \
    -e "s|@LOG_DIR@|$LOG_DIR|g" \
    -e "s|@HOME_DIR@|$HOME_DIR|g" \
    -e "s|@PATH_VALUE@|$PATH_VALUE|g" \
    "$REPO/deploy/launchd/${LABEL}.plist" >"$RENDERED"
if grep -q '@[A-Z_]*@' "$RENDERED"; then
    fail "unsubstituted placeholder left in the plist template"
fi
plutil -lint "$RENDERED" >/dev/null || fail "rendered plist is not valid"

# Idempotent: the log dir is created/owned only when missing or wrong.
if [ ! -d "$LOG_DIR" ]; then
    mkdir -p "$LOG_DIR"
fi
chown "$SERVICE_USER" "$LOG_DIR"
chmod 0750 "$LOG_DIR"

loaded() { launchctl print "system/$LABEL" >/dev/null 2>&1; }

if [ -f "$DEST" ] && cmp -s "$RENDERED" "$DEST" && loaded; then
    stat_out="$(stat -f '%Su:%Sg %Lp' "$DEST")"
    if [ "$stat_out" = "root:wheel 600" ]; then
        echo "install-service: already installed and loaded, nothing to do"
        exit 0
    fi
fi

if loaded; then
    launchctl bootout "system/$LABEL"
fi
install -o root -g wheel -m 0600 "$RENDERED" "$DEST"
launchctl bootstrap system "$DEST"
echo "install-service: installed $DEST and loaded $LABEL (user: $SERVICE_USER)"
