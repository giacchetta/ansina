# Telemetry, Dev Mode, corpus contract

Current state only. Human walkthroughs: `docs/dev-mode.md`, `docs/heart/bench.md`, `docs/heart/soak.md`. Consumer contract: `docs/ml/corpus-contract.md`.

## `src/ansina/telemetry/` (producer, files only, never SQLite, never uploads)
- `rotation.py`: `SpooledRotatingWriter`, stateless and restart-safe. Active file `<spool_dir>/<prefix>.jsonl` rotates to `<prefix>-<clock-ms>.jsonl` at `max_file_bytes`; sweep removes by age (`retention_hours`) then oldest-first to fit `max_spool_bytes`, never the active file. Each family (`samples`, `log`, `opencode`) has its own budget. `OSError` propagates; callers wrap in swallow-and-log.
- `sampler.py`: `TelemetrySampler` (start/stop/is_healthy, one sample per `sample_interval_seconds`), `TelemetrySample` fields: `t, elapsed_s, rss_kib, ticks, paused, paused_reason, last_decision, last_duration_seconds`, breaker counters, and lifetime `idle_total/act_total/escalate_total` (diff two samples for exact window counts). `collect_sample()` is pure; tick fields are `null` when no tick loop (sampling is independent of Heart). `rss_kib` is `getrusage(...).ru_maxrss`, a **peak**, not instantaneous: the daemon does not shell out per sample.
- `log_mirror.py`: `TelemetryLogHandler`, built by `dictConfig`'s `"()"` factory from `[telemetry]`, using the **same** `json` formatter instance as the primary handler so redaction can't diverge.
- `__init__.py` re-exports only `rotation`/`log_mirror`, never `sampler` (would create an import cycle through `heart.tick.loop` -> `ansina.logging`). `api/app.py` imports `ansina.telemetry.sampler` directly. `build_telemetry_sampler(settings, tick=)`.
- Lifespan: telemetry starts last, stops first. No readiness check.

## `src/ansina/dev/` (Dev Mode, `ansina --dev`)
- Established in `__main__.py` before uvicorn binds a port (never in `create_app()`), so the app factory and e2e tests are unaffected. `main(*, argv=None)`; `--dev` -> `load_settings(overrides={"dev": {"enabled": True}})`.
- `sidecar.py`: `SupervisedProcess`: `start()` spawns, waits `liveness_delay_seconds`, one bounded retry on spawn `OSError`/immediate death, never raises; `stop()` is `terminate` -> bounded wait -> `kill`, idempotent.
- `vector.py`: `build_vector_env()` is a narrow allow-list (`PATH/HOME/TMPDIR`, `ANSINA_TELEMETRY_*`, `AWS_*`, `ANSINA_TELEMETRY_HOST_ID`); never the daemon's whole environment. `preflight()` runs four logged-skip checks cheapest first: `telemetry.enabled`, `telemetry.s3` configured, `vector_binary` on PATH, `vector validate --skip-healthchecks` exits 0. `resolve_host_id()` = `[telemetry] host_id` else `socket.gethostname()`, sanitized to `[A-Za-z0-9._-]` (pasted unescaped into `key_prefix`). `build_vector_sidecar()` is `None` on any failed check. A sidecar failure never affects daemon health.
- **Vector is pinned to 0.45.x**: later releases send a checksum header combination Cloudflare R2 rejects. 0.45.0 has no `--dangerously-allow-env-var-interpolation` flag (passing it is a hard error). Known upstream risk: `aws_s3` disk buffer can grow in memory during a long outage.
- `posture.py`: `dev_mode(settings)` context manager wrapping `uvicorn.run`. Disabled -> immediate yield, nothing created. Enabled -> warning banner, start sidecar, `_install_shutdown_hook`, yield, teardown. **The signal hook is what stops the sidecar:** `uvicorn.run()` never returns on SIGINT/SIGTERM (uvicorn restores the previous handler and re-raises the signal), so the hook is installed before `uvicorn.run`, stops the sidecar, restores the prior disposition and re-sends the signal via `os.kill`. The `finally` is the backstop for other exits.
- This and `ansina.opencode` (`--version`, the supervised server, `ps` lookups) are the only places the daemon shells out.

## `deploy/vector.toml`
Static, hand-edited, never daemon-generated. Three `file` source / `aws_s3` sink pairs (disk buffer, 5s batch timeout): `samples*.jsonl` -> `host=<id>/kind=telemetry/dt=<date>/`, `log*.jsonl` -> `host=<id>/kind=runlog/dt=<date>/`, `opencode*.jsonl` -> `host=<id>/kind=opencode/dt=<date>/`. Validate with `make vector-validate`.

## `src/ansina/ml/` and `docs/ml/`
- `ml/contract.py`: `SCHEMA_VERSION` (currently 5), `SCHEMA_PATH` -> `docs/ml/corpus-schema-v5.json`, `contract_key()`, `publish_contract_schema(storage)` (depends only on the `ReportStorage` Protocol; no analysis code lives here).
- `docs/ml/corpus-contract.md` is the authoritative versioned schema for every bucket family (bench, soak, telemetry sample, runlog line, opencode run event, bench sub-families 1b/1c/1d). `corpus-schema-vN.json` is its hand-maintained byte-for-byte mirror; review both together. `v1..v4` stay committed unmodified (never delete). Key-layout changes are breaking and bump the version; additive fields don't need to but bumps are made for discoverability.
- Do not commit analysis-layer strategy (OSS tool verdicts, playbooks) to this public repo. Do not recreate a standing findings document; analysis is the external consumer's job, delivered back as a GitHub issue.
- ML-readiness caveat: the live corpus is essentially all `idle`, so it supports regression/A-B/anomaly detection but not learning a better tick policy; fault-injection schedules are how non-idle ground truth is produced.
