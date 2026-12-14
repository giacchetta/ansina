# 🛑 SYSTEM DIRECTIVE & EXECUTION SEQUENCE (MANDATORY)

## 🚫 HUMAN-ONLY: COMMIT & PUSH (MANDATORY, NO EXCEPTIONS)

No agent — Claude Code or any other — may ever run `git commit` (in any form, including `--amend`) or `git push` (in any form, including `--force`/`--force-with-lease`) in this repository. That is a human action only. Stage changes, show diffs, run checks, open a PR body/comment draft for the human to review — then **stop** and let the human commit and push themselves. This holds even if a user explicitly asks the agent to commit or push in the moment; the answer is to hand back a ready-to-commit working tree, not to run the command. (Root cause: a past session posted a private session URL into a public commit message and PR body — see `docs/architecture/blueprint.md` history/PR #36 discussion. Review-before-publish is the fix, not just careful wording next time.)

This is enforced technically, not just documented: `.claude/settings.json`'s `permissions.deny` blocks `Bash(git commit *)` and `Bash(git push *)` outright. This paragraph is the documented half of that same rule — if you ever find yourself about to run either command, that is a signal to stop and hand off to the human, not to look for a workaround.

Before reading user requests or modifying ANY file, you MUST follow this exact execution sequence:

1. **STEP 1 — GUARDRAILS CHECK**: Read `.agents/guardrails/*.md`. Any violation results in immediate execution termination.
2. **STEP 2 — SYSTEM CORE RULES**: Read `.agents/core/*.md` to establish non-negotiable coding and quality standards.
3. **STEP 3 — READ LOCAL ARCHITECTURE**: Read Section 2 below (`# Local Architecture Blueprint`). DO NOT execute recursive directory exploration scripts or spawn sub-agents to explore the codebase.
4. **STEP 4 — EXECUTE TASK**: Perform the task adhering strictly to the above.
5. **STEP 5 — ARCHITECTURE PROTOCOL**: Read `.agents/protocols/agents-md-protocol.md`. If your changes modified system boundaries, directory structures, or APIs, you MUST update Section 2 of this `AGENTS.md` file before completing your task.
6. **STEP 6 — PR PROTOCOL**: If the task involves creating, updating, or commenting on a pull request, you MUST read `.agents/protocols/pr-scope-protocol.md` before taking any PR action (editing a PR body, posting a PR comment, changing draft/ready state).
7. **STEP 7 — ISSUE DEPENDENCY PROTOCOL**: If the task involves creating issues with an execution order, or moving/reordering issues across milestones, you MUST read `.agents/protocols/issue-dependencies-protocol.md` before creating, editing, or moving any issue, and encode the order as native GitHub issue dependencies (`blocked_by`/`blocking`), not only as prose.

---

# 🏛️ Local Architecture Blueprint

Current state only. Subsystem depth lives in `docs/agents/`; read the routed doc for the area you touch (Layer 2 table).

## Layer 1: Foundations
- **Purpose**: Ansina is a self-owned AI agent exposing a single internal REST API (no chat channels, no WebUI) built around a small always-on "Heart" model (in-process, ≤4B/8k-ctx) and a large remote "Brain" model (35B+) for reasoning, plus an OpenCode-driven "Hands" executor. Rationale: `docs/architecture/blueprint.md`.
- **Stack**: Python ≥ 3.14 / FastAPI / SQLite. Heart inference in-process via MLX (only adapter; Apple-Silicon-only, optional `ansina[mlx]`). Primary deployment target: Mac Mini (M4, 16 GB).

## Layer 2: Directory Layout
- `src/ansina/` (src-layout, `py.typed`): `__main__.py` entry (`--dev` flag), then the packages below.
- `tui/`: standalone `ansina-tui` client (own `pyproject.toml`/lock/CI). **Never imports `ansina`.**
- `tests/unit/` mirrors `src/ansina/` 1:1 at 100% coverage; `tests/e2e/` boots `python -m ansina` (`--no-cov`).
- `Makefile` (dev workflow; hardware/network targets are excluded from `check`), `scripts/` (remote/bench/smoke drivers), `deploy/vector.toml` (Vector sidecar config), `deploy/launchd/` (LaunchDaemon plist template, rendered by `scripts/install-service.sh`), `.github/workflows/` (`server.yml`, `tui.yml`, `e2e-ubuntu.yml`/`e2e-macos.yml` via reusable `_e2e.yml`, `claude-review.yml`, and the generated `actions.lock`), `ansina.example.toml` (config shape; copy to gitignored `ansina.toml`).
- `docs/`: `architecture/blueprint.md` (rationale/roadmap), `agents/` (this routing target), `heart/`, `ml/` (corpus contract + schemas), `deploy/` (Mac Mini install doc + production `ansina.toml` template), `dev-mode.md`, `opencode.md`, `opencode-agents.example.md` (generic example of OpenCode's own AGENTS.md), `service.md` (user-facing). `README.md` is a lean front door.
- `.agents/` and `.githooks/`: hub-synced rules (gitignored; re-synced by `post-merge`). Never edit `.agents/` locally.

| Touching | Read |
|---|---|
| `src/ansina/api/` (routes, middleware, authz, CORS) | `docs/agents/api.md` |
| `src/ansina/auth/` (RBAC, sudo, TOTP, OIDC, login) | `docs/agents/auth.md` |
| `src/ansina/config/`, `src/ansina/storage/`, `errors.py`, migrations | `docs/agents/config-storage.md` |
| `src/ansina/heart/` (runtime, tick loop, journal, eval, experiments) | `docs/agents/heart.md` |
| `src/ansina/brain/` | `docs/agents/brain.md` |
| `src/ansina/opencode/`, `src/ansina/process/` | `docs/agents/opencode.md` |
| `src/ansina/opencode/events.py`, `progress.py` (run events, progress signals) | `docs/agents/opencode-events.md` |
| `src/ansina/telemetry/`, `dev/`, `ml/`, `deploy/`, `logging/` | `docs/agents/telemetry-dev.md` |
| `tui/` | `docs/agents/tui.md` |
| `Makefile`, `scripts/`, CI, tests | `docs/agents/tooling.md` |

Package one-liners (not in a routed doc):
- `src/ansina/logging/`: JSON structured logging via `dictConfig`; redaction runs inside `JsonFormatter` (never format log strings yourself to bypass it); use `configure_logging(settings)` then `get_logger(__name__)`, never bare `logging.getLogger()`. Request/correlation ids via contextvars. When telemetry is enabled a second handler mirrors the same formatter instance.
- `src/ansina/errors.py`: `AnsinaError` base with a stable `code` ClassVar every subclass must declare.

## Layer 3: Data Flow & Entry Points
- **Entry points**: `python -m ansina` / `ansina` console script -> `src/ansina/__main__.py:main` (daemon); `python -m ansina_tui` / `ansina-tui` -> `tui/src/ansina_tui/main:app` (bare on a TTY opens the TUI, any argument is the CLI, bare on a non-TTY exits 2).
- **Boot**: parse argv (`--dev`) -> `load_settings(overrides=)` -> `configure_logging` -> `create_app(settings)` -> `uvicorn.run`, wrapped in `ansina.dev.dev_mode(settings)` (no-op unless `--dev`). A `ConfigError` prints a report to stderr and exits non-zero, never a traceback.
- **`create_app`** builds, in order and failing loudly before uvicorn binds a port: route-coverage audit (`RouteCoverageError`), `heart` (`HeartUnavailableError`), `brain` (`BrainUnavailableError`), `opencode` (`None` if off or preflight fails), `opencode_server` (only if `opencode`; spawns nothing at build), `day_closer` (only if `opencode`; `None` unless `[opencode.agenda] enabled`), `tick_loop` (needs heart + `[heart.tick] enabled`), `oidc` (no network at build), telemetry sampler. `brain` and `opencode` are built before `tick_loop` because it takes both.
- **Lifespan startup**: open DB -> `run_migrations()` -> `sync_resources()` -> `reconcile_builtin_roles()` -> `ensure_bootstrap_admin()` -> `ensure_configured_admin()` -> encryption key guard -> heart `load()` -> tick loop `start()` -> telemetry `start()` -> opencode stale-run sweep -> `opencode_server.start()` -> `day_closer.start()`, then readiness checks register (`database`, `heart`, `heart_tick`, `opencode`, `opencode_server`). Shutdown: telemetry stop first, tick loop, `day_closer.stop()`, `heart.unload()`, `brain.aclose()`, `opencode.stop()`, `opencode_server.stop()`, `db.close()`.
- **Request flow**: `CORSMiddleware` (outermost; only if enabled) -> `RequestIdMiddleware` -> `BearerAuthMiddleware` (401 unless public path or token resolves a `Principal`; live `X-Sudo-Token` elevates) -> route's `require(resource)` (403 forbidden / 403 sudo-required) -> route -> RFC 9457 problem+json on errors.

## Layer 4: External Integrations
- **SQLite**: only datastore; one file, WAL; `[database] path`.
- **Base deps** (installed on every CI leg): `argon2-cffi` (password hashing), `cryptography` (AES-GCM for TOTP secrets), `pyjwt[crypto]` (OIDC ID tokens), `httpx` (OIDC exchange), `openai` SDK (Brain, any OpenAI-compatible endpoint; never hardcode a vendor).
- **Optional extras, never installed in CI**: `ansina[mlx]` (`mlx-lm`, `huggingface-hub`; Heart) and `ansina[s3]` (`boto3`; dev-tooling bucket upload, S3-compatible via `endpoint_url`, Cloudflare R2 verified; no ambient AWS credential chain).
- **Vector** (external binary, Dev Mode sidecar): **pinned to 0.45.x** (later releases are rejected by R2).
- **OpenCode** v2 (external binary, Hands): `--version` via argv plus one supervised loopback-only `opencode serve` driven over HTTP + SSE (`httpx`); never a Python import.
- **`tui/` deps**: Typer, httpx, Textual, rich (client-only; never share a dependency graph with the daemon).
- **Claude Code action** (CI-time only, `claude-review.yml`): automatic read-only PR review via `anthropics/claude-code-action`; auth is the `CLAUDE_CODE_OAUTH_TOKEN` secret. Action commits are locked in `.github/workflows/actions.lock` (`gh actions-lock`).
- **Cross-repo CI**: `post-on-merge.yml` calls a reusable workflow in `giacchetta/giacchetta.github.io` (CI-time only).
- Secrets are env-only everywhere (`SecretStr`; a secret in the TOML is a startup error).

## Layer 5: Domain Blueprint
- **Heart** (≤4B, 8k ctx, in-process): owns the autonomic tick loop only (idle / act / escalate); never answers user requests. Hard 8k prompt budget. Handlers compose additively: journal always; Brain escalation behind `[heart.tick] escalate_to_brain`; OpenCode interventions behind `opencode_interventions`; the gated start of the day's work behind `agenda_start`; all default off. Inside deterministic gates (window, intake, no active run, cooldown, daily caps) the Heart's `act` means "start work now"; its output is consumed only as act / don't act and never chooses the prompt, session or time.
- **Brain** (35B+, remote via `BrainProvider`): owns all real reasoning. `stream()` never throws after invocation (failures arrive as terminal events).
- **Hands** (OpenCode via `AgentRunner`; `OpencodeHttpRunner` is the only runner): workspace-confined, deny-by-default, every run telemetried (a `submitted` line is written before `POST /opencode/runs` returns). The Heart supervises through a fixed five-action enum, never free-form or model-authored content. Ansina runs exactly two kinds of `opencode` process, `--version` and one supervised loopback-only `opencode serve` (`OpencodeServer`); never `opencode run`/`debug config` (they start OpenCode's own unowned background service). The server: fixed port (an occupied one is a refusal, never reused or killed), restarted if it dies, stopped with its descendants, its own crash-orphan reaped by the next boot from a SQLite record, and refused (intake paused) if its `GET /api/config` permissions are looser than configured or unreadable. Its failure never affects daemon health, only `/readyz` `opencode_server`. The day ends on Ansina's own clock, not a Heart judgment: `DayCloser` runs the handoff and compacts the day's session at `work_end`, and the next day's session forks it (a failed close starts the next day fresh).
- **Gated Heart experiments** (request triage, context curation, structured extraction) are bench-only and wired into nothing. Curation and extraction benchmarks resulted in REJECT; triage has no adopted verdict and no inbound request surface exists. Do not fold any into the tick loop or a live route without that duty's own passing benchmark.
- **Authorization**: RBAC where a `role_permissions` row (role, resource, verb) is the whole question. Three resource policy classes: ordinary (Read=GET, Write=+POST/PUT/PATCH, Maintain/Admin=all), `auth.*` (Maintain/Admin only, mutations sudo-gated for non-admin), `me.*` (every verb, every role; subject is always the caller). Bootstrap identity (permanent, one api token ever) is distinct from the configured admin.
- **Telemetry/corpus**: opt-in producer writes rotated files; Dev Mode's Vector sidecar ships them; versioned consumer contract in `docs/ml/`. Ansina reads nothing back from consumers; do not commit competitive analysis strategy here.
- **Control surface**: `ansina-tui` is the only operator UI, read-only in the TUI, with `ansina-tui api` reaching every route.
- **Refused by design**: any chat channel / `ChannelId` abstraction, any Ansina-hosted WebUI (`docs/architecture/blueprint.md` §2).
- **Subprocess policy**: the daemon shells out only in `ansina.dev` (once at boot) and `ansina.opencode` (`--version`, the supervised server, `ps` lookups). `telemetry` never shells out (`getrusage`, not `ps`); `heart.eval` (dev-tooling, shells to git) is never imported by the daemon runtime.
- **Defaults**: `[heart]`, `[brain]`, `[opencode]`, `[opencode.agenda]`, `[telemetry]`, `[dev]`, `[security.oidc]`, `[security.cors]`, `[telemetry.s3]` are all `enabled = false` in the repository/CI default, as are `[heart.tick]`'s `escalate_to_brain`, `opencode_interventions` and `agenda_start`.
- **Open gaps** (details in subsystem docs): no portable non-Apple Heart adapter, so a non-Apple host with Heart enabled fails at boot.
