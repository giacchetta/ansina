# Config & storage (`src/ansina/config/`, `src/ansina/storage/`)

Current state only.

## Config
- Typed `Settings` (pydantic-settings). Layering: defaults -> `ansina.toml` -> `ANSINA_*` env vars -> `load_settings(overrides=...)` (keyword-only, passed as `Settings(**overrides)`; `--dev` is its one real caller). Never `os.getenv()` directly. `ansina.example.toml` documents the shape.
- Secrets are env-only: a `SecretStr` field set in the TOML is a startup error (`_walk_secret_paths` derives this from the model tree).
- `database.path`, `heart.cache_dir`, `telemetry.spool_dir`, `opencode.workspace_dir`, `fault_injection.schedule_path` go through a `~`-expand + anchor-to-CWD validator.
- Cross-section guards on `Settings`: `_refuse_unsafe_bind` (non-loopback bind with `security.enabled=False`); `_refuse_unobserved_executor` (`opencode.enabled` requires `telemetry.enabled`). `api_token`, if set, must look generated (min length 32, base64url charset, min entropy).
- **Validator posture matters:** sections that fail loudly at boot with a `ConfigError` when `enabled` is misconfigured: `[security.oidc]`, `[security.cors]` (non-empty `allowed_origins`, `"*"` refused), `[heart.tick.fault_injection]` (needs `schedule_path`), `[opencode]` and the unobserved-executor rule. Sections that deliberately degrade to a logged skip instead (no `enabled=True`-requires-X validator): `[telemetry.s3]`, `[dev]`, so a bench/telemetry misconfiguration never blocks boot or changes a bench exit code.
- `[telemetry]`: `enabled`, `spool_dir`, `sample_interval_seconds`, `max_file_bytes`, `max_spool_bytes`, `retention_hours`, `host_id` (raw; `""` means resolve `socket.gethostname()` at env-build time), `[telemetry.s3]` (`bucket`, `endpoint_url`, `key_prefix`, env-only `access_key_id`/`secret_access_key`; boto3's ambient credential chain is never used).
- `[opencode]`: `workspace_dir` (validator refuses a workspace that is, is inside, or contains an ansina checkout), `skills_dir` (`Path | None`, `""`/unset = none; when enabled it must be a directory and must not overlap `workspace_dir` or an ansina checkout, via the shared `_ansina_checkout_conflicts`), `agents_md_path` (`Path | None`, `""`/unset = none; when enabled it must be a file and must not be inside `workspace_dir` or an ansina checkout), `mcp` (`Mapping[str, OpencodeMcpServerSettings]`, `[opencode.mcp.<name>]`: `type` local|remote, `command`/`url`/`enabled`/`environment` (local only)/`headers` (remote only); the name must match `[A-Za-z0-9][A-Za-z0-9_-]*` because it prefixes tool names and the allow glob; `environment`/`headers` values carry `{env:VARNAME}` templates (also inside a larger value, e.g. `Bearer {env:T}`) or are non-secret literals; a secret-shaped literal anywhere (via `ansina.logging.redaction.redact`), a literal under a secret-shaped name, or a template naming `ANSINA_*` is refused; `mcp_secret_env_names` = names referenced by enabled servers; `_format_validation_error` never echoes input under `opencode.mcp`), `inherit_env_names` (refuses `ANSINA_`-prefixed or secret-shaped names), `provider_base_url` (OpenCode's own driving model; separate from `[brain] base_url`), `provider_api_key` (env-only), run limits (`run_timeout_seconds`, `shutdown_timeout_seconds`, `max_concurrent_runs`, `queue_max_depth` >= `max_concurrent_runs`, `max_prompt_chars`, `max_event_bytes` <= `max_run_output_bytes`), `model`/`agent`/`auto_approve` (default True), retention (`max_runs_retained`, `run_retention_days`), `intake_paused_on_boot`, `required_version_prefix`, supervised-server keys `server_port` (fixed loopback port, default 4096, 1024-65535) and `server_startup_timeout_seconds` (30), `timezone` (IANA zone naming the day boundary of the daily session; `""` = host zone; an unknown name is a load error; `OpencodeSettings.zone` resolves it). `[opencode.agenda]` (`OpencodeAgendaSettings`: `enabled`, `work_days` (`mon`..`sun`, non-empty), `work_start`/`work_end` (strict `"HH:MM"`, start < end, no midnight wrap), `kickoff_prompt`/`continue_prompt`/`handoff_prompt`; placeholders are exactly `{date}` and `{weekday}`, any other brace is a load error even while disabled; empty prompts refused when enabled; budget `max_runs_per_day` (>0, 6), `max_run_minutes_per_day` (>0, 240), `min_gap_minutes` (>=0, 15; consumed by `ansina.opencode.budget`); `OpencodeSettings` refuses a prompt whose longest rendering exceeds `max_prompt_chars`; read by `agenda_gates`, never starts anything itself). `[opencode.permission]` is Ansina's own vocabulary (`edit`: deny/allow/workspace, `bash`: deny/allow/allowlist, `additional`: allow/deny only); `"ask"` is unrepresentable.
- `[heart.tick]` extras: `escalate_to_brain`, `opencode_interventions`, `agenda_start` (the gated Heart start; needs `[opencode.agenda] enabled`, silently a no-op without it), `opencode_stall_seconds` (300), `opencode_recent_window_minutes` (15), the progress-signal thresholds `opencode_stuck_loop_repeats` (5), `opencode_tool_failure_repeats` (3), `opencode_tool_failure_window_seconds` (120), `opencode_run_soft_limit_seconds` (600, keep below `[opencode] run_timeout_seconds`), `opencode_compact_min_tool_calls` (100), intervention budgets, circuit-breaker keys.
- `[dev]`: `enabled` (set only by `--dev`), `vector_binary`, `vector_config`, `liveness_delay_seconds`, `shutdown_timeout_seconds`, `validate_timeout_seconds`.
- `[security]` sub-tables: `password`, `sudo`, `login`, `oidc`, `cors`, `encryption`.

## Errors (`errors.py`)
`AnsinaError` base with a stable machine-readable `code` (`ClassVar[str]`); every subclass must declare its own `code` or class creation raises. `ConfigError`, `StorageError`, `TelemetryError` are subclasses.

## Storage
- `Database`: one connection per thread (`threading.local`), WAL, `foreign_keys=ON`, `busy_timeout`. `run_migrations()` is forward-only (`schema_version` table, rejects out-of-order/skipped). Both are driven only from `api/app.py`'s lifespan.
- Migrations are numbered `.sql` under `storage/migrations/`:
  - `0001` schema_version
  - `0002` RBAC (`roles`, `resources`, `role_permissions`, `users`, `"groups"` [always quoted], `user_groups`, `role_assignments`, `credentials`, `external_identities`, `role_mappings`)
  - `0003` `sudo_grants`, `sudo_lockouts`
  - `0004` `users.deleted_at` (tombstone)
  - `0005` `resources.verbs`
  - `0006` totp credential type (12-step table rebuild to widen a CHECK; a totp row reuses `hash` for the AES-GCM envelope and `last_used_at` for the last-accepted step index)
  - `0007` `role_assignments.source` + unique `role_mappings` index
  - `0008` `oidc_login_states`
  - `0009` `login_attempts` (no FK to users, deliberately)
  - `0010` `heart_journal`
  - `0011` `heart_journal` brain_* columns
  - `0012` `opencode_runs`
  - `0013` `heart_journal` opencode_* columns
  - `0014` `opencode_server_process` (single row `id = 1`: pid, `ps` start time, argv, port of the supervised server; crash-recovery proof of ownership)
  - `0015` `opencode_sessions` (one row per local calendar day: `id` = the OpenCode session id, `day` UNIQUE `YYYY-MM-DD` in `[opencode] timezone`, `compacted_at`, `seeded_from`, `status` `active`/`compacted`/`closed`; no FK on `seeded_from`)
  - `0016` `heart_journal.agenda_outcome` (`started`/`gated`/`error`) + `agenda_gate` (a `StartGate` value), and `opencode_runs.origin` (`manual` default / `intervention` / `agenda`)
  - `0017` `opencode_sessions.closed_at` + `close_detail` (how an ended day closed uncompacted; `status = 'closed'`)
  - `0018` rebuilds `opencode_runs` (widening a `CHECK` has no `ALTER`): `origin` gains `handoff` (the end-of-day run) and a new `edit_call_count`
- `opencode_runs` is the one **mutable** status table (lifecycle `queued`/`running`/`succeeded`/`failed`/`timeout`/`cancelled`) apart from the narrow `opencode_sessions.status`; every other table is append-only or a narrow snapshot. The append-only trace of a run is the `kind=opencode/` telemetry stream.
- Add columns with plain `ALTER TABLE ... ADD COLUMN`; widening an existing CHECK needs the table-rebuild procedure.
