# Tooling, scripts, CI, tests

Current state only. Everything here is dev workflow; none of it ships in the daemon.

## Makefile (bootstraps `uv` if missing)
- Daemon: `sync lint format typecheck test check clean`. `check` mirrors the CI `server` job exactly (e2e is run locally before pushing).
- TUI: `tui-sync tui-lint tui-format tui-typecheck tui-test tui-check`. `check-all` runs both.
- Excluded from `check`/`check-all` (need real hardware, a real binary, or real network writes):
  - `heart-bench` (`ARGS=` forwarded; Mac-only MLX), `heart-bench-sync`, `heart-bench-publish` (uploads to the bucket; not Mac-only).
  - `remote-heart` / `-tail` / `-attach`: remote bench driver. `remote-heart-journal-smoke` (+`-tail`/`-attach`). `remote-heart-soak-start|status|fetch|tail|attach|stop`: multi-hour soak, separate invocations because it can't block one `make`.
  - `vector-validate` (needs `vector`), `dev-mode-smoke` (needs `vector` + real bucket creds; runs on any Linux/Mac host), `remote-dev-mode` (+`-tail`/`-attach`).
  - `service-status` (read-only: launchd state + `/healthz` + `/readyz`; needs launchd).
  - `remote-preflight`: read-only; runs the daemon's real Vector + OpenCode `preflight()` on the Mac Mini and prints a verdict per check (needs the host).
  - `remote-deploy`: on-demand deploy of `origin/main` to the Mac Mini service with health check and auto-rollback (needs the host + sudoers rule).
  - `opencode-install` (`ARGS='--version <v>'` required, never installs "latest"), `opencode-smoke`, `remote-opencode` (+`-tail`/`-attach`), `opencode-mcp-smoke` (real-model `[opencode.mcp]` check; needs opencode + a model + its key) and `remote-opencode-mcp` (+`-tail`/`-attach`), which runs it from a throwaway `git worktree` of the pushed branch and never touches the host's main checkout (host `ansina.toml`/`.env` read from it). `opencode-denylist-smoke` (real-model `bash = "denylist"` check: `make`/`uv`/`git` run, `sudo`/`ssh` refused with a visible denial, verified from telemetry) and `remote-opencode-denylist` (+`-tail`/`-attach`): same worktree approach, but it tests the **local working tree** (worktree of HEAD, which must already be on origin, with modified/untracked files tar-overlaid), so it runs before anything is committed or pushed.

## `scripts/` (shell + helper Python; not pytest-collected or mypy-checked, but ruff-clean)
- Every ssh/pipe/`tmux new-session -d` command string lives in a script behind one plain `make` target, never typed ad hoc (auto-mode classifier blocks hand-typed shapes).
- Local/remote pairs (same shape: local driver force-syncs a **pushed** branch to the bench host, launches in tmux, polls a `.exit` sentinel, scp's results back with never-overwrite auto-suffixing): `remote-heart.sh`/`remote-heart-run.sh`, `heart-journal-smoke.sh`/`-run.sh`, `heart-soak.sh`/`-run.sh` (optional fault schedule as 2nd positional arg), `remote-dev-mode.sh`/`-run.sh`, `remote-opencode.sh`/`-run.sh` (the last two just wrap one `make` target remotely), `remote-opencode-mcp.sh`/`-run.sh` (same, but worktree instead of force-sync), `remote-opencode-denylist.sh`/`-run.sh` (worktree plus a local-changes overlay). The MCP smoke's fake servers and verifier are `opencode_mcp_fake_stdio.py`, `opencode_mcp_fake_http.py`, `opencode_mcp_smoke_verify.py`; the denylist smoke's verifier is `opencode_denylist_smoke_verify.py`.
- Remote config comes from a gitignored `.envrc` the scripts read but never write (host from `ANSINA_REMOTE_HOST`, etc.). `remote-heart-run.sh` sources the host's `.envrc` because tmux spawns through the server's environment.
- Verifiers: `heart_soak_report.py` (renders soak report, fault-injection scoring), `heart_journal_smoke_verify.py`, `heart_log.py` (shared JSON-log parsing), `dev_mode_verify.py` (reads uploaded objects back from the bucket, never trusts Vector's exit code), `opencode_smoke_verify.py`. `dev-mode-smoke.sh` uploads under an isolated `_devmode-smoke/<host>-<utc-ts>/` prefix.
- `remote-deploy.sh` (local) streams `remote-deploy-run.sh` over ssh stdin (so the running version is the driven commit's, and a first deploy works before the host has it). Local side aborts before any ssh on a dirty worktree or unpushed HEAD. Remote side: record HEAD -> `git checkout --detach` target (no `git clean`, so gitignored `ansina.toml` survives) -> `uv sync --locked --extra mlx` -> `sudo -n launchctl kickstart -k system/com.ansina.daemon` -> poll `/healthz`+`/readyz` (`DEPLOY_TIMEOUT`, default 60s) -> on failure re-install the recorded commit and exit 1. Deploy checkout is `ANSINA_DEPLOY_PATH` (defaults to `ANSINA_REMOTE_PATH`).
- `remote-preflight.sh` (local) streams `remote-preflight-run.sh` over ssh stdin, which runs `preflight_report.py` via `uv run --extra mlx` under `env -i` the way the service starts: `HOME`, the service `PATH`, then `/bin/sh -c 'set -a; . ./.env; set +a; ...'` (exits 2 if `.env` is missing). The report lists required secret *names* set/unset (never values), a per-check ladder, then the real `vector.preflight()`/`opencode.preflight.preflight()` verdicts with every external command run and its exit code; exit 0 only if both pass, 2 on invalid config. It judges the *deployed* commit and never syncs.
- `install-service.sh` is human-run with sudo, never behind `make`: renders `deploy/launchd/com.ansina.daemon.plist` (placeholders `@X@`, nothing host-specific committed), installs root:wheel 0600, idempotent. Secrets are never in the template: the plist runs `/bin/sh -c 'set -a; . ./.env; set +a; exec uv run ...'`, and the script refuses to install unless the gitignored `.env` (template `.env.example`) exists, is mode 600 and owned by the service user. `.env` changes need a restart, not a reinstall. User docs: `docs/service.md`.
- `opencode-install.sh` calls `https://opencode.ai/v2/install` (the bare `/install` serves v1).
- Auto-suffixing of reports (`-2`, `-3`) means a report is never silently overwritten.

## CI (`.github/workflows/`)
- Tiered by PR stage, one workflow per concern (Python 3.14, `uv sync --locked --all-groups`):
  - **Draft PR**: `server.yml` (ruff, ruff format, `mypy --strict`, `pytest tests/unit`) and `tui.yml` (same for `tui/` against `tui/uv.lock`), `ubuntu-24.04` only. E2E is run locally by the developer before pushing.
  - **Ready PR** (`ready_for_review` and every later push) and **push to `main`**: `e2e-ubuntu.yml` and `e2e-macos.yml` (`macos-26`, arm64 required), both thin callers of reusable `_e2e.yml` (`pytest tests/e2e --no-cov`). One workflow per OS so each has its own README badge (badges are per workflow, pinned to `branch=main&event=push`).
  - Draft/ready gating is `github.event.pull_request.draft` (null on push/`workflow_dispatch`, so those run E2E). A PR opened directly as ready skips server/tui.
- `.pre-commit-config.yaml` runs the same checks through `uv run`; never pin a tool separately there. `tui-*` hooks use `--project tui` (file-driven ruff) or `--directory tui` (mypy/pytest with `pass_filenames: false`).
- `post-on-merge.yml`: thin caller into a reusable workflow in `giacchetta/giacchetta.github.io` (blog generation); this repo only owns the trigger and `merged == true` gate.
- `.githooks/post-merge` runs `sync.sh`, which re-pulls the gitignored `.agents/` from `giacchetta/lead-agentic-ai-coding`.

## Tests
- `tests/unit/` mirrors `src/ansina/` 1:1 (one test module per source module); coverage `fail_under = 100`. `tui/tests/unit/` the same for `src/ansina_tui` at 100%.
- `tests/e2e/`: black-box, launches `python -m ansina` as a subprocess, `--no-cov`. `tests/e2e/fixtures/fake_opencode.py` stands in for the real binary (answers `--version` and `serve`, with the supervised-server routes incl. `GET /api/config`; `FAKE_OPENCODE_LOOSE` makes the served config looser to prove the refusal).
- Shared helpers are `conftest.py` **fixtures**, not importable modules (`tests/` has no `__init__.py`, `--import-mode=importlib`).
- Real-binary / real-hardware / real-bucket behavior is verified by the hand-run `make` targets above, not CI.
- Heart bench reports and soak output are gitignored (`docs/heart/bench/`, `docs/heart/soak/`).
