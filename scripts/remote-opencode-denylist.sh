#!/usr/bin/env bash
# Local driver for `make remote-opencode-denylist` / `-tail` / `-attach`: the real-model
# `bash = "denylist"` check (`scripts/opencode-denylist-smoke.sh`, issue #95) on the
# remote host.
# Same shape and config as `scripts/remote-opencode.sh` (ssh/pipe/tmux command strings
# live in a script, never typed ad hoc; `ANSINA_REMOTE_HOST`/`ANSINA_REMOTE_PATH` from
# `.envrc`), with one deliberate difference: it never touches the host's main
# checkout. `remote-opencode.sh` force-syncs it (`reset --hard`/`clean -fd`), which is
# wrong when a long-running daemon (a soak, the service) runs from that checkout.
# This driver only fetches there, checks the pushed branch out into a throwaway
# `git worktree` in /tmp, runs the smoke from it (taking the host's `ansina.toml` and
# `.env` from the main checkout, read-only), and removes the worktree afterwards.
# The smoke itself uses scratch ports/DB/workspace and forces Heart/Brain/dev off.
set -euo pipefail

SUBCOMMAND="${1:-run}"
[ $# -gt 0 ] && shift || true

REMOTE_SCRATCH="/tmp/ansina-opencode-denylist-remote"
REMOTE_WORKTREE="${ANSINA_REMOTE_DENYLIST_WORKTREE:-/tmp/ansina-opencode-denylist-worktree}"
REMOTE_OVERLAY="/tmp/ansina-opencode-denylist-overlay.tar"
POLL_INTERVAL_SECONDS=5

ANSINA_REMOTE_SHELL="${ANSINA_REMOTE_SHELL:-zsh}"
ANSINA_REMOTE_SESSION="${ANSINA_OPENCODE_DENYLIST_SESSION:-ansina-opencode-denylist}"
# First run builds a venv in the worktree (network), then a real model call.
ANSINA_REMOTE_TIMEOUT="${ANSINA_REMOTE_TIMEOUT:-600}"

require_config() {
    local missing=0
    if [ -z "${ANSINA_REMOTE_HOST:-}" ]; then
        echo "ANSINA_REMOTE_HOST is not set." >&2
        missing=1
    fi
    if [ -z "${ANSINA_REMOTE_PATH:-}" ]; then
        echo "ANSINA_REMOTE_PATH is not set." >&2
        missing=1
    fi
    if [ "$missing" -ne 0 ]; then
        cat >&2 <<'EOF2'

Add the following to your .envrc (gitignored — not written by this script; the same
two variables scripts/remote-opencode.sh already requires):

  export ANSINA_REMOTE_HOST=<user@host>
  export ANSINA_REMOTE_PATH=<path to the ansina checkout on that host>

The host needs a real `opencode` binary, `uv`, `openssl`, and in that checkout an
`ansina.toml` (provider + model) and `.env` (the model's API key).
EOF2
        exit 2
    fi
}

squote() {
    printf "'%s'" "$(printf '%s' "$1" | sed "s/'/'\\\\''/g")"
}

remote_sh() {
    ssh "$ANSINA_REMOTE_HOST" "$ANSINA_REMOTE_SHELL -lc $(squote "$1")"
}

remove_worktree() {
    remote_sh "cd $(squote "$ANSINA_REMOTE_PATH") && (git worktree remove --force $(squote "$REMOTE_WORKTREE") || true) && git worktree prune"
}

cmd_run() {
    require_config

    # Unlike the other remote drivers this one tests the LOCAL working tree, so it can
    # run before anything is committed or pushed: HEAD must already be on origin (the
    # base the host checks out), and every modified or untracked file is copied over it.
    local branch local_sha
    branch="$(git rev-parse --abbrev-ref HEAD)"
    git fetch origin "$branch" >&2
    local_sha="$(git rev-parse HEAD)"
    if ! git merge-base --is-ancestor "$local_sha" "origin/$branch"; then
        echo "HEAD ($local_sha) is not on origin/$branch: the host cannot check it out." >&2
        exit 2
    fi
    if git ls-files --deleted | grep -q .; then
        echo "A tracked file is deleted locally; this driver only overlays added/modified files." >&2
        exit 2
    fi
    local overlay_list overlay_tar
    overlay_list="$(mktemp)"
    overlay_tar="$(mktemp)"
    trap 'rm -f "$overlay_list" "$overlay_tar"' EXIT
    git ls-files --modified --others --exclude-standard >"$overlay_list"
    echo "Overlaying $(wc -l <"$overlay_list") local file(s) on ${local_sha:0:12}:" >&2
    cat "$overlay_list" >&2

    echo "Preparing a throwaway worktree of ${local_sha:0:12} on $ANSINA_REMOTE_HOST (main checkout left untouched) ..." >&2
    local prep_cmd
    prep_cmd="cd $(squote "$ANSINA_REMOTE_PATH") && git fetch --prune origin $(squote "$branch")"
    prep_cmd+=" && (git worktree remove --force $(squote "$REMOTE_WORKTREE") || true)"
    prep_cmd+=" && git worktree prune"
    prep_cmd+=" && git worktree add --detach $(squote "$REMOTE_WORKTREE") $(squote "$local_sha")"
    remote_sh "$prep_cmd"

    tar -cf "$overlay_tar" -T "$overlay_list"
    scp -q "$overlay_tar" "$ANSINA_REMOTE_HOST:$REMOTE_OVERLAY"
    remote_sh "cd $(squote "$REMOTE_WORKTREE") && tar -xf $(squote "$REMOTE_OVERLAY") && rm -f $(squote "$REMOTE_OVERLAY")"

    echo "Launching the denylist smoke in tmux session '$ANSINA_REMOTE_SESSION' ..." >&2
    local launch_cmd
    launch_cmd="rm -rf $(squote "$REMOTE_SCRATCH") && mkdir -p $(squote "$REMOTE_SCRATCH")"
    launch_cmd+=" && (tmux kill-session -t $(squote "$ANSINA_REMOTE_SESSION") || true)"
    launch_cmd+=" && tmux new-session -d -s $(squote "$ANSINA_REMOTE_SESSION")"
    # tmux's trailing argument is itself a shell-command string handed to a shell:
    # the one place a hand-placed quote pair belongs (see remote-opencode.sh).
    launch_cmd+=" '$REMOTE_WORKTREE/scripts/remote-opencode-denylist-run.sh $ANSINA_REMOTE_PATH'"
    remote_sh "$launch_cmd"

    echo "Waiting for the run to finish (timeout ${ANSINA_REMOTE_TIMEOUT}s) ..." >&2
    local waited=0
    local exit_marker="$REMOTE_SCRATCH/.exit"
    while ! ssh "$ANSINA_REMOTE_HOST" "test -f $(squote "$exit_marker")"; do
        if [ "$waited" -ge "$ANSINA_REMOTE_TIMEOUT" ]; then
            cat >&2 <<EOF2
Timed out after ${ANSINA_REMOTE_TIMEOUT}s waiting for the run to finish.
It is still going on the remote host — never killed, and its worktree is kept.
Check on it with:

  make remote-opencode-denylist-tail
  make remote-opencode-denylist-attach
EOF2
            exit 1
        fi
        sleep "$POLL_INTERVAL_SECONDS"
        waited=$((waited + POLL_INTERVAL_SECONDS))
    done

    local exit_code
    exit_code="$(ssh "$ANSINA_REMOTE_HOST" "cat $(squote "$exit_marker")")"

    echo "--- run.log tail ---" >&2
    ssh "$ANSINA_REMOTE_HOST" "tail -n 60 $(squote "$REMOTE_SCRATCH/run.log")" >&2 || true
    remove_worktree
    echo "denylist-smoked $branch @ ${local_sha:0:12}" >&2
    if [ "$exit_code" = "0" ]; then
        echo "Verdict: PASS" >&2
    else
        echo "Verdict: FAIL (exit $exit_code)" >&2
    fi
    exit "$exit_code"
}

cmd_tail() {
    require_config
    local n="${N:-40}"
    ssh "$ANSINA_REMOTE_HOST" "tail -n $(squote "$n") $(squote "$REMOTE_SCRATCH/run.log")"
}

cmd_attach() {
    require_config
    exec ssh -t "$ANSINA_REMOTE_HOST" \
        "$ANSINA_REMOTE_SHELL -lc $(squote "tmux attach -t $ANSINA_REMOTE_SESSION")"
}

case "$SUBCOMMAND" in
    run) cmd_run "$@" ;;
    tail) cmd_tail "$@" ;;
    attach) cmd_attach "$@" ;;
    *)
        echo "Unknown subcommand: $SUBCOMMAND (expected run|tail|attach)" >&2
        exit 2
        ;;
esac
