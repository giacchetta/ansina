# OpenCode: the confined "Hands" foundation

`[opencode] enabled = true` — Ansina hosting [OpenCode](https://opencode.ai)
(`anomalyco/opencode`) as an external, workspace-confined executor rather than building
one. The foundation is workspace provisioning, generated per-run config, an allow-list
child environment and a logged-skip preflight. Runs are executed by
`ansina.opencode.http_runner.OpencodeHttpRunner`, which drives the one `opencode serve`
Ansina supervises (see "The supervised `opencode serve`" below): never raising once a
run is under way, enforcing a wall-clock timeout and a concurrency/backlog bound, and
resolving every failure into a typed `RunOutcome`. `build_opencode_service(settings)` is
the one factory: `None` on a failed preflight, the runner on a clean pass.

**Ansina starts exactly two kinds of `opencode` process:** `opencode --version` (the
preflight) and its one supervised `opencode serve`. It never runs `opencode run` or
`opencode debug config`: every `opencode` command other than `serve` is routed through
OpenCode's *own* auto-started background service (`opencode serve --service`, one per
`HOME`, fixed port 49374), a daemon that caches its config at first spawn, outlives
Ansina and is not Ansina's to stop. See "Clearing a legacy background service" below.

`[opencode] enabled = false` (the default) is a byte-for-byte no-op: no directory is
created, no file is written, nothing is logged, and no subprocess is ever spawned.

**Ansina targets OpenCode v2**, not v1 — the two are materially different CLIs (see
"Installing it" below for why that matters even at install time, before any Ansina
code runs).

## Installing it

Neither CI leg installs `opencode` (same posture as Vector — see `docs/dev-mode.md`),
and the real binary isn't needed for anything in this repository to boot, test, or
pass `make check`. On a Mac Mini or dev machine that will actually run an executor:

```bash
make opencode-install ARGS='--version 2.1.1'   # pick a real, current v2 release
```

This wraps the official installer (`curl -fsSL https://opencode.ai/v2/install | bash`)
via `scripts/opencode-install.sh` — never typed ad hoc, the same "complexity lives in
one script behind one `make` target" discipline every other real-network/real-binary
tool in this codebase follows. It refuses to run with no `--version`/`-v` (or
`--binary`/`-b`) given: **no OpenCode release has been validated against Ansina yet**
(`[opencode] required_version_prefix` defaults to `""`, meaning nothing is pinned), so
this script will not silently install "latest" and let an unreviewed upgrade happen by
accident. Two things worth knowing, verified against the real v2 install script rather
than assumed:

- `https://opencode.ai/install` (no `/v2/`) redirects to the **v1** branch's own
  installer — a different CLI, including a different `--version` output shape (v1
  prints a bare `"1.19.3"`; v2 prints `"opencode v2.1.1"`). Always use the `/v2/`
  endpoint, which is what `opencode-install.sh` calls.
- The downloaded artifact is a single self-contained binary built via `bun build
  --compile`, which bundles the Bun runtime *inside* the executable. **No separate
  Bun or Node.js install is needed** on the target machine, despite OpenCode itself
  being written in TypeScript.

The script prints the real `opencode --version` output once the install finishes —
copy that straight into `ANSINA_OPENCODE__REQUIRED_VERSION_PREFIX` once you've
actually run and validated against it (the same "pin only what you've proven,"
Vector-0.45.x-lesson discipline this codebase applies everywhere else).

## Why `enabled = true` also requires `[telemetry] enabled = true`

Unlike every other `[section] enabled` flag in this codebase, turning OpenCode on
requires `[telemetry] enabled = true` too — refused at boot with a `ConfigError`,
not a logged skip, if it isn't. Every other "degrade gracefully" subsystem here
(`[telemetry.s3]`, `[dev]`) only ever ships something that was already captured: a
missing bucket or a dead sidecar leaves a bench/soak report or a telemetry file
sitting unshipped, recoverable later. An unobserved OpenCode run is different in
kind — a follow-up issue emits every tool call, permission denial, and outcome as
telemetry or nothing at all, so a run that happens with telemetry off never existed
anywhere Ansina can account for it. That's the one thing this milestone refuses to
allow for an executor with real `bash`/`edit` reach.

## The confinement model

- **A dedicated workspace** (`[opencode] workspace_dir`, default
  `~/.local/state/ansina/opencode`) — refused at boot if it is, is inside, or
  contains this ansina checkout itself (walking up from `workspace_dir` for a
  `pyproject.toml` naming `"ansina"`, and checking whether this running code's own
  checkout sits inside `workspace_dir` the other way around).
- **An isolated `HOME`** (`[opencode] isolate_home = true`, the default) — redirects
  the child's `HOME` into a subdirectory of `workspace_dir`. This is a security
  finding, not tidiness: see "The config-merge finding" below.
- **Operator skills** (`[opencode] skills_dir`, default none) — because the isolated
  `HOME` hides `~/.config/opencode`, skills live in a folder of yours **outside** the
  workspace and the checkout (each skill a subfolder with a `SKILL.md`). On every
  Ansina start, before the supervised server spawns, that folder is mirrored
  verbatim and one-way into `<workspace_dir>/.opencode/skills/`: add a skill and
  restart to get it, remove it at the source and restart to lose it. A symlink that
  escapes the folder (or points at a directory) gets that whole skill refused and
  logged, never followed; other skills still sync. Unset leaves the workspace
  untouched. Ansina has no skill-specific logic; what a skill's commands need comes
  from the child's environment.
- **OpenCode's own AGENTS.md** (`[opencode] agents_md_path`, default none) — a rules
  file of yours, **outside** the workspace and the checkout, that OpenCode loads as
  project rules. It is deliberately not Ansina's own `AGENTS.md`: yours can let the
  agent branch, commit, push and open PRs on the repos it works on, while Ansina's
  repo stays human-only and is never reachable by it. On every Ansina start, before
  the supervised server spawns, the file is copied byte for byte to
  `<workspace_dir>/AGENTS.md` and its SHA-256 is logged
  (`opencode AGENTS.md provisioned`), so you can tell which version a run saw. Edit
  the source and restart to change it. A path that is not a file, is inside the
  workspace, or is inside an ansina checkout fails at load. Unset leaves the
  workspace untouched. One workspace-level file is the default; a clone's own
  `AGENTS.md` stays the agent's business. A generic starting point:
  [`opencode-agents.example.md`](opencode-agents.example.md).
- **Operator MCP servers** (`[opencode.mcp.<name>]`, default none) — `type = "local"`
  (`command` argv list, optional `environment`) or `type = "remote"` (`url`, optional
  `headers`, e.g. for auth), plus `enabled` (default true), mirroring OpenCode's own
  `mcp` config and emitted verbatim into the same `OPENCODE_CONFIG_CONTENT`. Ansina
  knows nothing about any server. **Secrets never go in the TOML, and the way a
  credential reaches a server is the service's `.env`:** put `MULTICA_TOKEN=...` in
  `.env` (which the service sources into Ansina's environment) and reference it as
  `headers = { Authorization = "Bearer {env:MULTICA_TOKEN}" }` or
  `environment = { MULTICA_TOKEN = "{env:MULTICA_TOKEN}" }`. The rendered config
  names the variable, never the value, and **Ansina copies exactly the variables the
  enabled servers' templates name** from its own environment into the OpenCode
  child's (nothing else; a variable that is not set is logged **by name** and that
  server runs without it). Each forwarded value is registered with the log/telemetry
  redactor. At load, a secret-shaped literal in `command`/`url`/`environment`/
  `headers`, a literal under a secret-shaped name (`*_TOKEN`, `Authorization`,
  `X-Api-Key`, `Cookie`, ...), credentials in the URL, or a template naming an
  `ANSINA_*` variable (Ansina's own API token, Brain key, S3 keys) is an error; the
  error report never echoes values under `opencode.mcp`. **Configured = allowed:**
  listing an enabled server is consent to its tools, so the renderer adds
  `"<name>_*": "allow"` to `permission` (OpenCode names an MCP tool
  `<server>_<tool>`; `<name>` is limited to `[A-Za-z0-9][A-Za-z0-9_-]*` so it can
  never widen the glob) and, once, `"execute": "allow"`: OpenCode v2 reaches MCP
  tools through its Code Mode `execute` tool, which the deny floor would otherwise
  hide from the model (so a connected server would offer it nothing). `execute`
  only orchestrates calls; each one is still checked under its own
  `<server>_<tool>` action. A disabled or unconfigured server gets no rule and stays
  behind the `"*": "deny"` floor. This is a deliberate softening of
  deny-by-default for MCP only: a configured server's tools run without a
  per-call gate, so the detection layer is the Heart's tool-name/denial signals
  and the `kind=opencode/` telemetry. An operator-named deny in
  `[opencode.permission] additional` (e.g. `"multica_delete*" = "deny"`, or
  `execute = "deny"` to switch MCP off) is emitted after the allow and still wins. Changing the set, or a token in `.env`,
  takes an Ansina restart (config and environment are snapshotted when the server
  is built). Check what OpenCode actually loaded with `GET /api/mcp` on the
  supervised server (status `connected` / `needs_auth` / `failed`).
  **Example: GitHub's MCP server** (`github-mcp-server`, run locally over stdio;
  confirm flags and tool names against its own README, they change). Put
  `GITHUB_TOKEN=...` in `.env` and configure:

  ```toml
  [opencode.mcp.github]
  type = "local"
  command = ["/path/to/github-mcp-server", "stdio", "--read-only", "--toolsets", "repos,issues,pull_requests"]
  environment = { GITHUB_PERSONAL_ACCESS_TOKEN = "{env:GITHUB_TOKEN}" }
  ```

  The server reads its token from `GITHUB_PERSONAL_ACCESS_TOKEN`; the template fills it
  from the `.env` name, so the TOML never holds the value. Give `command` an absolute
  path (a LaunchDaemon's `PATH` is the one fixed at install time). `--read-only` and a
  narrow `--toolsets` keep the model's menu small; they are not the security boundary,
  **the token is**: because a configured server's tools run without a per-call gate,
  use a fine-grained token granted only the repos OpenCode works on, with read-only
  permissions (grant write only when you want the agent to write). A token that can
  reach more than that hands every repo it reaches to an autonomous agent. Tools are
  named `github_<tool>` (`github_get_file_contents`, ...). Ansina knows nothing about
  GitHub; this is configuration only.
- **A deny-by-default permission block** (`[opencode.permission]`) — `"*": "deny"` is
  always the floor; `edit`/`bash` are Ansina's own typed modes (`workspace`/
  `allowlist`/`denylist`), translated into OpenCode's native glob-map shape by
  `ansina.opencode.config`. `"ask"` is unrepresentable anywhere in this section by
  construction — a headless `--auto` run has nobody to answer a prompt, so an `"ask"`
  value would hang a real run until its own timeout.
- **A broad shell with a mandatory denylist** (`bash = "denylist"`) — for work that
  needs more than a handful of commands: `"*": "allow"` first, then a built-in floor,
  then your `bash_deny` globs, all denies, so each one wins (last match wins). The
  floor is not a setting and `bash_deny` only adds to it: `sudo*`/`su *`/`doas*`,
  `launchctl*`/`systemctl*`, `rm -rf /*` and `rm -rf ~*`, `chmod -R*`/`chown*`,
  `curl*|*sh*`/`wget*|*sh*`/`*| bash*`/`*| sh*`, `ssh*`/`scp*`, and any command
  naming the ansina checkout the daemon runs from. `make`, `uv`, `git` (including
  `git push`: repository scope is the token's job, not a glob's) and `multica`
  run. A denied command fails with a visible permission denial. **This is
  best-effort, not a sandbox** — a shell has endless ways round a pattern; the real
  boundaries are the OS user having no sudo, workspace confinement and OpenCode's
  `external_directory` check. `additional` may not name `bash`/`shell` in this mode
  (it would replace the floor).
- **An explicit env allow-list** (`ansina.opencode.env.build_opencode_env`) — only
  `PATH`/`TMPDIR` are inherited unfiltered; everything else (the provider API key,
  operator-named `inherit_env_names` entries) is named explicitly. Any
  `ANSINA_`-prefixed or secret-shaped name (`AWS_*`, `*_API_KEY`, `*SECRET*`,
  `*TOKEN*`) is refused outright at config-load time — `inherit_env_names` can never
  be used to smuggle a real secret into the child's environment under cover of a
  legitimate-looking name.
- **Explicit credentials** (`[opencode] secret_env_names`, default none) — for a token
  a run's own commands need (e.g. `["MULTICA_TOKEN", "GITHUB_TOKEN"]` so `multica` and
  `gh` work): put the value in the service's `.env`, list only the **name** here.
  Ansina copies each named variable from its own environment into the OpenCode child's
  and registers the value with the log/telemetry redactor, so a command that echoes it
  comes out as `***` in `opencode_runs`, telemetry and logs. A name that is not set is
  logged by name at startup and the run proceeds without it. It is a separate list from
  `inherit_env_names` on purpose (ordinary configuration vs. credentials handed over
  deliberately): an `ANSINA_*` name is refused in both, and a name listed in both is a
  load error. Read once at startup — a changed variable means restarting Ansina. The
  set is shared by every run (no per-run scoping). Scope a GitHub token to the repos
  OpenCode works on, with no access to the ansina repo.

## The config-merge finding (and its residual risk)

OpenCode's own documented config precedence **merges** every source together rather
than replacing one with another: remote → global (`~/.config/opencode/opencode.json`)
→ `OPENCODE_CONFIG` → project (`opencode.json`) → `.opencode/` dirs →
`OPENCODE_CONFIG_CONTENT` → managed config files → macOS managed preferences (later
wins). Project config does rank above the global file — but because sources *merge*
rather than override wholesale, any permission key an operator set in their own
global config that Ansina's own rendered config doesn't also name survives into the
effective, resolved configuration. Redirecting the child's `HOME` removes the global
file from the merge chain entirely; `OPENCODE_CONFIG_CONTENT` (set to the identical
rendered permission block) then carries the whole load, since it ranks above project
config too.

**A second, more serious bug, found by issue #14's own real-hardware verification**:
Ansina originally shipped *both* mitigations at once — the identical rendered config
set as `OPENCODE_CONFIG_CONTENT` **and** written to disk as a project `opencode.json`
file (`write_opencode_config`, since removed). With both present, even carrying
byte-identical content, real `edit`/`write` tool calls were denied outright. A
controlled A/B test against the real Ansina workspace directory and OpenCode's own
shared background service isolated the cause: removing the on-disk file (env
unchanged) made the exact same write succeed. The root cause inside OpenCode's own
project-config-plus-`OPENCODE_CONFIG_CONTENT` merge path was not pinned down further;
the fix taken is the structurally safe one — `ansina.opencode.config` no longer writes
a project `opencode.json` file at all, so there is nothing for it to merge badly with.
`OPENCODE_CONFIG_CONTENT` alone already ranks above project config in the precedence
list above, so this loses no coverage of the common case. Not re-tested: whether an
*operator*-authored project `opencode.json` placed by hand inside `workspace_dir`
(never written by Ansina itself) reintroduces the identical denial — the A/B test
above only isolated the file Ansina used to write.

**Residual risk, named rather than solved**: managed config files and macOS managed
preferences outrank even `OPENCODE_CONFIG_CONTENT`, and redirecting `HOME` does not
remove either from the merge chain — neither lives at a path this module can read and
account for directly. Once the supervised server is up, `ansina.opencode.permission_check` re-reads the
*effective*, fully-resolved permissions from that server's own `GET /api/config` and
refuses it if anything looser than configured — or a literal `"ask"` anywhere — crept
in from a layer above Ansina's own, or if the answer cannot be read at all (it fails
closed). This is the check that actually catches that case;
everything else here only makes the *common* case (an ordinary global config file)
unreachable.

## Verifying it

Preflight-only, with no real binary (works on any machine, including CI):

```bash
uv run python -c "
from ansina.config import load_settings
from ansina.opencode import build_opencode_service

settings = load_settings()
print(build_opencode_service(settings))
"
```

With `[opencode] enabled = false` (the default), this prints `None` and creates no
directory — it does log one `WARNING` line naming the skip reason, the same way
`ansina.dev.vector.preflight()` already logs a specific reason for *every* skip,
including "disabled." That's calling the preflight function directly, though; nothing
in the daemon's own boot sequence calls it yet (no route or tick-loop caller exists),
so an ordinary `uv run ansina` with the default config logs nothing about OpenCode at
all. With `enabled = true` and `[telemetry] enabled = true`, the preflight checks, for
real: binary resolution, an optional pinned-version check (`opencode --version`),
workspace provisioning and the generated config's own in-memory JSON round-trip —
returning `None` (with a specific logged skip reason) on any failed check. Neither CI
leg installs `opencode` (same reasoning as Vector — see `docs/dev-mode.md`), so both
always exercise the "binary not found" skip path for real. The effective-permission
check is not part of the preflight: it needs the running server (see below).

To drive a real run end to end, with a real `opencode` installed (see "Installing it")
use `make opencode-smoke` (or `make remote-opencode` for the Mac Mini). It boots the
daemon, writes a file into the workspace, submits a prompt that forces a `read` tool
call, and checks that the run succeeded, that `tool_call_count` is at least 1, that the
telemetry lines landed, and — after a clean daemon stop — that no `opencode serve` is
left behind and nothing listens on the server port or on 49374.

For `[opencode.mcp]`, `make opencode-mcp-smoke` (or `make remote-opencode-mcp` for the
Mac Mini) needs a real model as well: OpenCode offers MCP tools to the model only when
its permission set allows Code Mode's `execute`, so a server that `GET /api/mcp` shows
as `connected` can still be useless. It configures two fake MCP servers (a stdio one
fed a secret through `environment`, an HTTP one that returns 401 without the
`Authorization` header built from a second secret), submits a run that must call a
tool of each, and checks that both results reached telemetry, that the HTTP server saw
the right header on `tools/call`, that the stdio server got its secret and no
`ANSINA_*` variable, and that neither secret appears in telemetry, the daemon log or
SQLite. The model and key come from the same `ansina.toml`/`.env` the service uses;
the remote form runs from a throwaway `git worktree` so a daemon already running from
the host's checkout is never disturbed.

`make opencode-github-mcp-smoke` (or `make remote-opencode-github-mcp`, same worktree
driver) does the same for the real GitHub MCP server: it adds no table, it tests the
host's own `[opencode.mcp.github]` with the token from `.env`. Besides the token, the
env file sets `ANSINA_SMOKE_GITHUB_ALLOWED_REPOS` (comma-separated `owner/name`, every
repo the token is meant to reach) and `ANSINA_SMOKE_GITHUB_DENIED_REPOS` (comma-separated
**private** `owner/name` the token is not granted; a public repo is readable by any
token, so it would prove nothing and is refused). Before anything boots it probes GitHub directly
and refuses a token that cannot read an allowed repo or that can read a denied one. It then checks that `GET /api/mcp` on the
supervised server shows `github` as `connected`; that a real run calls the read-only
`get_file_contents` on an allowed repo, succeeds, counts the tool call, has zero
permission denials, and that an entry name GitHub itself lists for that repo reached
its telemetry; that the token appears in no telemetry file, daemon log or SQLite file;
and, over the configured server's own stdio, that the token reads the allowed repo
(control) and cannot read the denied ones.

Every classified event is recorded (`RunEvent.type`/`raw_type`/`payload` — `payload`
truncated to `[opencode] max_event_bytes` and redacted). `RunEventType` has only the
members real v2.1.4 captures justified (`tool_call`, `tool_result`, `permission_denied`,
`error`, `text`, else `other` with `raw_type` kept); see `ansina.opencode.events`.
`GET /opencode/runs/{id}` reports real `tool_call_count`/`permission_denied_count`.

## The supervised `opencode serve`

With `[opencode] enabled = true` and a clean preflight, Ansina runs its own
`opencode serve --hostname 127.0.0.1 --port <server_port>`, spawned at daemon boot with
the allow-list environment and rendered config (the isolated `HOME`,
`OPENCODE_CONFIG_CONTENT`, `cwd = workspace_dir`). The config is captured when the
daemon builds, so **restarting Ansina is what applies a changed setting** — for example
a tightened `[opencode.permission]` — to the server.

- **Loopback only.** The hostname is fixed at `127.0.0.1`; there is no setting for it.
- **Fixed port, never reused, never killed.** `[opencode] server_port` (default `4096`,
  OpenCode's own default; range 1024-65535) is checked before every spawn. If something
  that is *not* Ansina's own recorded server holds it, Ansina logs `server_port <n> is
  already in use ... refusing to reuse it` and starts nothing. Free the port (e.g.
  `lsof -iTCP:4096 -sTCP:LISTEN`, then stop that process) or change `server_port`; the
  monitor starts the server once the port frees.
- **Crash recovery.** Ansina records the server it started (pid, start time and full
  command line, in its SQLite database). If the daemon dies uncleanly the server keeps
  running; the next boot recognises *that exact process* (a recycled pid never matches),
  terminates it and its descendants (logging `reaping the server a previous daemon left
  running`) and starts its own. One limit: if the server itself is already gone, tool
  processes it had started were re-parented to init and cannot be traced back to it.
- **Restarts.** If the server dies it is restarted: immediately the first time, then
  after 1s, 2s, 4s ... (capped at 30s) while restarts keep failing.
- **Shutdown.** Stopping the daemon first cancels in-flight runs (so each can interrupt
  its session while the server is still up), then terminates the server, waits up to
  `[opencode] shutdown_timeout_seconds`, then kills it **and every process it started**.
  On a plain `SIGTERM` the real server cleans up its own tool shells; the explicit kill
  covers a server that has to be killed (the timeout, the reap above, a crash), because
  its tool shells run in their own session and would otherwise survive.
- **Permission check, fail closed.** Once the server answers, Ansina reads its
  `GET /api/config` and compares the effective permissions to what it rendered. A
  looser, `ask`-bearing, unreadable or rule-less answer stops the server, keeps
  `opencode_server` false, **pauses run intake** and does not restart it in this
  process: a fresh server from the same inputs would answer the same. Fix the cause (a
  global or managed OpenCode config layer) and restart Ansina.
- **Readiness.** `GET /readyz` includes an `opencode_server` check: `true` once the
  server answers an authenticated `GET /api/info` with 200, passed the permission check
  and its process is alive. A server that cannot start never takes the daemon down; it
  shows up as `opencode_server: false` and a 503 from `/readyz`, and runs fail fast. A
  spawn counts only if that succeeds within `[opencode] server_startup_timeout_seconds`
  (default 30).
- **Its password.** The server's `/api/*` routes require HTTP basic auth (username
  `opencode`). Ansina generates one password per daemon process, in memory only, and
  gives it to the server as `OPENCODE_SERVER_PASSWORD`; it never appears in argv or
  logs. (Without one the real server invents its own and prints it to stdout, i.e. into
  the daemon's log.)

**Verified against a real `opencode` v2.1.4** (not only the fake): ready in about 0.5s;
loopback-only; neither `--version` nor `serve` starts the background service (port 49374
stays free); a real run reports `tool_call_count >= 1`; a clean stop leaves no `opencode
serve` and frees the port; with the daemon `SIGKILL`ed, the orphaned server is reaped by
the next boot; a tool shell started by the server survives a `SIGKILL` of the server
unless its descendants are killed explicitly.

### Clearing a legacy background service

Earlier Ansina versions ran `opencode run` and `opencode debug config`, each of which
auto-starts OpenCode's own background service and leaves it running. Nothing in Ansina
starts one now, and nothing stops one either, so clear any leftover **once**:

```bash
ps -eo pid,args | grep "opencode serve --service"   # any listed? it is a leftover
HOME=<workspace_dir>/.home opencode service stop    # the HOME Ansina used
lsof -iTCP:49374 -sTCP:LISTEN                       # expect no output
```

If more than one `HOME` was ever used, stop each (or `kill` the listed pids). Until it is
gone, a leftover can still collide on port 49374 with any `opencode` CLI command run
from a different `HOME`.

## The HTTP runner

`OpencodeHttpRunner` is the only runner. A run creates (or reuses) a session with `POST
/api/session`, subscribes to the server's `GET /api/event` stream, sends the prompt with
`POST /api/session/{id}/prompt`, and ends when the session's `session.execution.succeeded`
/ `.failed` / `.interrupted` event arrives. Because the server is Ansina's own, a run
always sees Ansina's current config.

- **One API.** `POST /opencode/runs`, `queue_max_depth` / `max_concurrent_runs` / size
  caps / `run_timeout_seconds` and the `kind=opencode/` telemetry apply as documented
  here. Every event of the run's session is recorded — an event Ansina does not
  recognise is kept as `other` with its raw type, never dropped.
- **Timeout and cancel interrupt the turn.** Ansina calls the session's `interrupt`
  endpoint (best effort) so the server does not keep running a model turn nobody awaits;
  a timeout then ends the run as `timeout`.
- **Needs a healthy server.** If `/readyz` `opencode_server` is false the run fails fast
  with a connection error instead of waiting.
- **It never approves a permission request.** Ansina's deny-by-default config is the
  policy; `auto_approve` is accepted but has no effect.
- **The server's API is self-described as experimental.** The behavior above was
  verified against OpenCode v2.1.4 (a captured `/openapi.json` and SSE streams are
  pinned in `tests/unit/opencode/fixtures/`), so pin `required_version_prefix`.


## Run telemetry: `kind=opencode/`

`ansina.opencode.telemetry.OpencodeTelemetryWriter` is the third telemetry *shape*
alongside the interval sampler and log mirror (see `docs/dev-mode.md`): one JSON line
per lifecycle event (`submitted`, `started`, each in-run event, a terminal
`completed`/`failed`/`timeout`/`cancelled`, an `intervention` line for each Heart
intervention, and a `day_close` line for each closed working day), through the same
generic `SpooledRotatingWriter` under its own `"opencode"` file family, shipped by
Vector's third source/sink pair (`deploy/vector.toml`) to
`host=<id>/kind=opencode/dt=<date>/`. This is a deliberate, load-bearing sequencing
decision, not an afterthought: a run must not be submittable over HTTP before its own
trace is already shipping. `build_opencode_telemetry_writer(settings)` is the
telemetry half `ansina.opencode.service.build_opencode_run_service` constructs
alongside the runner; see "Submitting a run over HTTP" below for the route that drives
both, and `docs/ml/corpus-contract.md`'s "Opencode run event" family for the full field
reference and its `seq`-based gap-detection property.

The `run_event` lines are the server's own events (`session.*` types over its SSE
stream), recorded with their raw type and classified by one lookup table. The older
CLI `--format json` shapes remain in that table from real captures, but no runner
produces them.

## Submitting a run over HTTP

Issue #77 is what actually exposes OpenCode as an inbound surface: `POST
/opencode/runs`, `GET /opencode/runs`, `GET /opencode/runs/{id}`, `POST
/opencode/runs/{id}/cancel` (resource `opencode.runs`), plus `GET
/opencode/status`, `POST /opencode/intake/pause`, `POST /opencode/intake/resume`
(resource `opencode.intake`) — all gated `require(...)` like every other route in
this codebase, and all answer 503 `problem+json` (`ansina.opencode.disabled`)
when `app.state.opencode` is `None` (`[opencode] enabled = false`, or a failed
preflight), checked only *after* authorization has already passed. `POST
/opencode/runs`/`.../cancel`/`.../intake/pause`/`.../intake/resume` are
`sensitive=True` — launching, or killing, an autonomous coding agent demands a
live sudo grant for every role but `Admin`, the same discipline `auth.*` mutations
already use for a different reason.

`POST /opencode/runs` returns `202` with the newly created, `queued` run — the
actual execution happens in a tracked background task, never inside the request
itself. **Every run produces its `submitted` telemetry line before the route
returns**, not merely "eventually" — `ansina.opencode.service.OpencodeRunService
.submit()` writes it synchronously before handing the run back, a tested
property (`tests/e2e/test_server.py`'s own fake-executor test reads the spooled
file back immediately after the `202`, before polling anything). `opencode_runs`
is this codebase's first *mutable* status table — every other one
(`heart_journal`, `login_attempts`, …) is deliberately append-only; see
`storage/migrations/0012_opencode_runs.sql`'s own header comment for why a run's
real lifecycle (`queued` → `running` → one of `succeeded`/`failed`/`timeout`/
`cancelled`) earns the exception, with the *append-only* trace of that same
lifecycle living in the `kind=opencode/` telemetry stream instead. A row left
`queued`/`running` by a crashed or killed daemon is swept to `failed` on the next
boot (`error_detail = "daemon restarted"`), so a restart can never poison a
later active-run count.

`GET /opencode/runs` pages newest-first with `limit`/`since`, byte-for-byte the
`GET /heart/journal` shape (`has_more` via one extra row, a malformed `since` →
400 `ansina.request.invalid`). `POST /opencode/intake/pause` is the operator-
facing half of the one intake kill switch issue #79's own bounded
`OpencodeAction.PAUSE_INTAKE` intervention also calls (`OpencodeRunService
.pause_intake()`, the exact same method) — `POST /opencode/runs` refuses with
409 `ansina.opencode.intake_paused` while it's set, independently of whether
`[opencode] enabled` itself is `true`. See "The Heart's bounded interventions"
below for the full mechanism.

Hand-run verification, since neither CI leg installs a real `opencode` binary:

```bash
make opencode-install ARGS='--version 2.1.1'   # once, if not already installed
make opencode-smoke                             # boots ansina, submits a real run, verifies telemetry
```

`make remote-opencode`/`-tail`/`-attach` run the identical check on a remote
host over ssh (see `.envrc`'s `ANSINA_REMOTE_HOST`/`ANSINA_REMOTE_PATH`, the same
two variables `make remote-heart`/`make remote-dev-mode` already use) — the same
force-sync-then-tmux shape `scripts/remote-dev-mode.sh` established, just
wrapping `make opencode-smoke` instead.

## The Heart's bounded interventions

The Heart can act on OpenCode within a fixed, enumerable set, never free-form and
never with model-authored text reaching a prompt, session id or path. Gated by `[heart.tick] opencode_interventions`
(default `false`, a byte-for-byte no-op — `build_tick_loop` never constructs the
handler at all), composed alongside `JournalDecisionHandler`/
`BrainEscalationHandler`/`FaultInjector` in `heart.tick.loop.build_tick_loop`.

`ansina.opencode.interventions.OpencodeAction` is the closed set:

- **`retry`** — resubmits a `failed`/`timeout` run's own prompt as a fresh run
  (no session continuation), up to `[heart.tick] opencode_max_retries_per_run`
  attempts per run.
- **`nudge`** — resubmits a fixed, code-generated continuation prompt against a
  stalled run's own session, since `run()` is one call per turn and a turn that is
  still running cannot be sent more input.
- **`compact`** — compacts the run's session on the supervised server
  (`POST /api/session/{id}/compact`, then a wait for the compaction to finish). It is
  `applied` when the compaction completes, `error` (with the reason) when it fails or
  times out, and `declined` for a run that has no session. The policy selects it only
  for a run past its soft time limit that was already nudged and has made at least
  `opencode_compact_min_tool_calls` tool calls; the end of the working day uses the same
  call (see "End of day" below).
- **`pause_intake`** — calls the exact same `OpencodeRunService.pause_intake()`
  method `POST /opencode/intake/pause` does.
- **`escalate_to_brain`** — reuses `BrainEscalationHandler`'s own
  `BrainProvider.stream()` call/journal-column pattern, gated *additionally* by
  `[heart.tick] escalate_to_brain` (the older, M7 flag) — the Brain is never
  reachable through this new path while that flag stays off.

*Which* action fires, if any, is chosen by `DeterministicInterventionPolicy` — a
documented priority ladder over real `OpencodeStateProbe` signals (the same ones
issue #78's `OpencodeStateSource` already reports), bounded by three budgets
(`opencode_max_retries_per_run`, `opencode_intervention_cooldown_ticks`,
`opencode_max_interventions_per_hour`) so no feedback loop can amplify. The
Heart's own model output is consumed only as "act / don't act"
(`TickDecision.ACT`) — never as the action or the target run id.

The ladder also reacts to the progress signals the Heart sees (`OpencodeStateSource`):

| Signal | Action |
|---|---|
| Stuck loop (identical tool call repeated `opencode_stuck_loop_repeats` times in a row) | `nudge` once per run; `escalate_to_brain` if it persists |
| Repeated tool failure (`opencode_tool_failure_repeats` within `opencode_tool_failure_window_seconds`) | `escalate_to_brain` once (a retry would repeat it) |
| Over the soft limit (`opencode_run_soft_limit_seconds`) | `nudge` once; then `compact` once if the run has made `opencode_compact_min_tool_calls` calls; never cancel |
| Agenda runs that succeeded with no edits | `escalate_to_brain` as a report, once per rise of the count; never an automatic retry |

The cooldown, the hourly ceiling and the per-run "once" rule all still apply, and when
two signals fire the less disruptive action goes first. An `escalate_to_brain` carries
only a code-generated summary (signal name, run id, count, elapsed seconds): no
transcript, no tick prompt, no model text. While `[heart.tick] escalate_to_brain` is
off, an escalation is journaled as declined and calls nothing.

Every attempt — applied, declined, or errored — is journaled as a
second `heart_journal` row (sharing the triggering tick's `tick_number`,
`decision=act`; see `0013_heart_journal_opencode_intervention.sql`) and emitted
as the `intervention` line in the `kind=opencode/` telemetry stream — see
`docs/ml/corpus-contract.md`'s "Opencode run event" family for the full field
reference.

## Agenda

`[opencode.agenda]` is the operator's work window and prompt templates for the daily
autonomy loop. It is **configuration only**: nothing in it starts a run (the Heart's
gated start, below, is what acts on it), and with `enabled = false` (the default)
nothing in it is required.

```toml
[opencode]
timezone = "Europe/Madrid"          # the zone the window below is read in

[opencode.agenda]
enabled = true
work_days = ["mon", "tue", "wed", "thu", "fri"]
work_start = "09:00"                # inclusive, 24-hour "HH:MM"
work_end = "18:00"                  # exclusive; must be later than work_start
kickoff_prompt = "It is {weekday} {date}. Use the `daily-plan` skill to pick up today's work."
continue_prompt = "Continue today's work ({weekday} {date}) where you left off."
handoff_prompt = "The work day ({date}) is ending. Summarize what is done and what is next."
```

- **The window** is the listed `work_days`, from `work_start` up to (not including)
  `work_end`, on the wall clock of `[opencode] timezone` (empty = the host's zone).
  `ansina.opencode.agenda.Agenda.in_work_window(now)` answers it for an aware
  datetime: the instant is converted to the zone first, so the local weekday counts
  (late Monday in UTC can already be Tuesday in Tokyo) and a daylight-saving change
  moves the window with the clock, not with the UTC offset. A window cannot cross
  midnight.
- **The prompts** are plain text from `ansina.toml`, never altered by a model, and
  Ansina has no knowledge of any tool they name: they refer to whatever skill you
  installed (see `skills_dir`). `kickoff_prompt` is sent when the day's session is
  created, `continue_prompt` on every later start that day, `handoff_prompt` by the
  end-of-day handoff run.
- **Exactly two placeholders**: `{date}` (`YYYY-MM-DD` in the zone) and `{weekday}`
  (English, e.g. `Monday`). Any other `{` or `}` is a load error, so a typo like
  `{dat}` cannot ship; there is no escape, so a prompt cannot contain literal braces.
- **Refused at load** (a `ConfigError` naming the key): a time that is not `"HH:MM"`,
  an unknown weekday or an empty `work_days`, `work_start` not earlier than
  `work_end`, an unknown placeholder (checked even while disabled), an empty prompt
  while `enabled = true`, and a prompt whose longest rendering exceeds
  `max_prompt_chars`.

## Daily budget

The same `[opencode.agenda]` table carries the hard ceiling behind the Heart's
decision to start work on its own. Like the window it is **configuration plus a
pure check**: `ansina.opencode.budget.AgendaBudget.check()` returns which gate (if
any) refuses a Heart-started run, and nothing here starts or stops a run.

```toml
[opencode.agenda]
max_runs_per_day = 6               # runs created today
max_run_minutes_per_day = 240      # wall-clock minutes of today's runs
min_gap_minutes = 15               # cooldown after a run ends; 0 = off
```

- **What is counted:** every run in `opencode_runs` created today, whatever its
  origin (Heart-started, `POST /opencode/runs`, retries, nudges), so the cap cannot
  be sidestepped. It reads the table on every call, so a restart loses nothing.
  "Today" is the calendar day in `[opencode] timezone`, the daily session's day.
- **What is gated:** Heart-started runs only. Manual runs, `pause_intake` and
  interventions are counted and never blocked, and a cap never cancels a run that is
  already in progress (a running run's elapsed time still counts, so it can push the
  *next* start over the cap).
- **Gate names**, checked in this order, first one wins: `daily_run_cap` (runs today
  >= `max_runs_per_day`: the Nth run starts, the N+1th is refused),
  `daily_minutes_cap` (minutes today >= `max_run_minutes_per_day`) and `cooldown`
  (the newest run ended less than `min_gap_minutes` ago; a run still running is not
  a cooldown, whether the executor is busy is a separate question).
- **Minutes** are a run's recorded duration; a queued run counts none, a running one
  its time so far. A run swept to `failed` after a crash has no duration and counts
  from its start to the boot-time sweep, which can overstate by the downtime (the
  safe direction for a ceiling).
- `AgendaBudget.usage().runs_summary` renders `"N of M runs used today"` for the
  Heart's state snapshot.

## Gated Heart start

Inside deterministic gates, the Heart's `act` decision means **"start work now"**.
This is the one place the Heart creates work (it amends the earlier rule that the
Heart never starts new work), so it is deliberately narrow:

- **The Heart decides *whether*, nothing else.** Its reply is consumed only as
  act / don't act. It never chooses the prompt (your `kickoff_prompt` /
  `continue_prompt`), the session (today's) or the time (the gates). Its raw output
  is never given to the handler, so it cannot reach a prompt, a session id or an
  argv.
- **Off by default.** It needs both `[opencode.agenda] enabled = true` and
  `[heart.tick] agenda_start = true`; either one off leaves the daemon exactly as it
  was (same handlers, same snapshot).

```toml
[heart.tick]
agenda_start = true
```

- **The gates**, checked on every `act`, first failure wins and is named in the
  journal: `disabled` (agenda off), `outside_window` (not a work day, or outside
  `work_start`..`work_end`), `intake_paused`, `run_active` (a run is queued or
  running), then the daily budget's `cooldown`, `daily_run_cap`, `daily_minutes_cap`.
  If any fails, nothing starts.
- **When every gate is open** the handler sends `kickoff_prompt` when today has no
  session yet, else `continue_prompt`, as a run in the daily session, recorded as
  `origin = "agenda"` (runs through the API are `manual`, a Heart retry or nudge is
  `intervention`, the end-of-day handoff run is `handoff`; `GET /opencode/runs` shows it).
- **What the Heart sees** (`agenda_state` in its snapshot): whether the window is
  open, whether the executor is idle or busy, whether today's session started, how
  many of the day's runs are used, and how long ago the last run ended and how it
  went. "Window open, executor idle" reads as work pending. It sees nothing about
  the board.
- **The journal** (`GET /heart/journal`) gets a second row on the same tick for
  every `act`: `agenda_outcome` is `started` (`opencode_run_id` is the run and
  `opencode_detail` says which prompt), `gated` (`agenda_gate` names the gate) or
  `error` (every gate passed but the run was still refused, for example intake was
  paused a moment later; `opencode_detail` has the reason).

## End of day

When `[opencode.agenda] enabled = true`, Ansina closes each working day by itself.
This is a fixed time, not a Heart decision, and it runs even with the Heart off.

- **At `work_end`** (checked every 30 seconds, and only while no run is queued or
  running) Ansina sends your `handoff_prompt` as one run into that day's session, waits
  for it, compacts the session, and records it as `compacted`. A day that ended while
  the daemon was down is closed the same way when it comes back.
- **The next morning's first run forks the compacted session**, so yesterday's
  context carries over natively; no summary text is copied. The new session records
  the one it came from (`opencode_sessions.seeded_from`).
- **If the handoff run or the compaction fails, the day still closes.** The session is
  recorded as `closed` with the reason (`close_detail`), the failure is logged as a
  warning (`end of day: the day closed without a summary`), and nothing is retried.
  The next kickoff starts a fresh session and its prompt ends with a fixed note that
  no summary of the previous day exists. If you pause intake, the handoff is refused
  and the day closes this way.
- **If the daemon stops mid-handoff** the session stays `active` and the next boot
  closes it.

The handoff run counts toward the daily run and minutes caps like any run, but is
never blocked by them.

**Telemetry for a day.** Each run's `submitted` line in the `kind=opencode/` stream
says who started it (`origin`: `manual`, `intervention` or `agenda`; the handoff is
`agenda` here, though `GET /opencode/runs` lists it as `handoff`). Every close writes one `day_close` line: `compacted` or `closed`, the reason,
the handoff run's id and how long the compaction took. A run's lines name the session it
ran in once it is known, so a fork's `submitted` line carries yesterday's session and
its events carry the new one. Together these answer "did the day close, how, and did
the next day continue from it" without opening the database. The live views are still
`GET /opencode/runs`, `GET /heart/journal` and the `opencode_sessions` table.

## A day on the Mac Mini

What the settings above add up to once everything is on. The example is a weekday on the
deployment target (`docs/deploy/mac-mini.md` installs it; `docs/service.md` runs it). The
Heart, Brain, telemetry and OpenCode are already on in `docs/deploy/mac-mini-production.toml`;
the daily loop is two more switches, both off in that profile:

```toml
[opencode]
timezone = "Europe/Madrid"

[opencode.agenda]
enabled = true
work_days = ["mon", "tue", "wed", "thu", "fri"]
work_start = "09:00"
work_end = "18:00"
kickoff_prompt = "It is {weekday} {date}. Use the `daily-plan` skill to pick up today's work."
continue_prompt = "Continue today's work ({weekday} {date}) where you left off."
handoff_prompt = "The work day ({date}) is ending. Summarize what is done and what is next."

[heart.tick]
agenda_start = true
```

Restart the service to apply it. Then, on a normal day:

1. **Before 09:00.** The Heart ticks every 30 seconds and says `idle`; the daily window
   is closed, so even an `act` would be refused (`outside_window` in the journal). Nothing
   is spawned by the loop; the one supervised `opencode serve` is already up
   (`/readyz` `opencode_server: true`).
2. **09:00 onward.** The window opens and the executor is idle, so the Heart's snapshot
   reads as work pending. When the Heart answers `act` (the bench fixtures check that it
   does), every gate is open, and Ansina submits your `kickoff_prompt` as a run with `origin = "agenda"`. The run creates
   the day's session. On a Tuesday that follows a compacted Monday, it forks Monday's
   session instead, so yesterday's context carries over.
3. **While the run works.** `run_active` keeps the Heart from starting a second one. When
   it ends, the cooldown (`min_gap_minutes`) holds off the next start; after that, an
   `act` starts `continue_prompt` in the same session. Each of those is a second row in
   `GET /heart/journal` (`agenda_outcome` `started`, or `gated` with the gate's name).
4. **The ceiling.** After `max_runs_per_day` runs or `max_run_minutes_per_day` minutes the
   Heart's `act` is refused (`daily_run_cap` / `daily_minutes_cap`) until tomorrow. A run
   you submit yourself through `POST /opencode/runs` is counted but never blocked.
5. **Stepping in.** `POST /opencode/intake/pause` stops any new run, the Heart's included
   (`intake_paused`); `resume` undoes it. `GET /opencode/runs` shows each run's origin.
6. **18:00.** The next time no run is active, Ansina sends your `handoff_prompt` into the
   day's session, compacts it and marks it `compacted`. Any `act` after `work_end` is
   refused with `outside_window`.
7. **The next morning** step 2 repeats from the compacted session.

To see the day afterwards: `GET /heart/journal` (the starts and the gates that refused),
`GET /opencode/runs` (the runs), and the `kind=opencode/` lines in the bucket
(`origin` on each `submitted`, one `day_close` per day).

## Config reference

`ansina.example.toml`'s `[opencode]`, `[opencode.permission]`, `[opencode.mcp]` and
`[opencode.agenda]` blocks document every setting inline, including why
`enabled = true` requires `[telemetry] enabled = true` and how to pin
`required_version_prefix` against a specific OpenCode v2 release (a raw-prefix match
against the trimmed `--version` output, e.g. `"opencode v2."`, never a v1 release, which
this project does not target and whose `--version` output shape differs, as "Installing
it" above explains).

- **Run limits:** `run_timeout_seconds` / `shutdown_timeout_seconds` (the per-run
  wall-clock cap and the grace window before a kill), `max_concurrent_runs` /
  `queue_max_depth` (how many runs execute at once, and how large an admitted backlog is
  allowed before a further call is refused with `OpencodeBusyError`), and
  `max_prompt_chars` / `max_event_bytes` / `max_run_output_bytes` (three independent size
  caps: the request, one captured event, the whole run's output).
- **Defaults per run:** `model` / `agent` / `auto_approve`, overridable per call via
  `RunRequest` (`auto_approve` has no effect on the HTTP runner).
- **Run history and intake:** `max_runs_retained` / `run_retention_days` (the same
  two-bound sweep `[heart.journal]` uses) and `intake_paused_on_boot` (whether the run
  service starts with intake paused, independent of `enabled`).
- **The supervised server:** `server_port` and `server_startup_timeout_seconds` (see "The
  supervised `opencode serve`" above); `preflight_timeout_seconds` bounds the one
  `opencode --version` call.
- **The workspace passthroughs:** `skills_dir`, `agents_md_path`, `[opencode.mcp.<name>]`,
  `secret_env_names` and `inherit_env_names` (see "The confinement model").
- **The daily loop:** `timezone`, `[opencode.agenda]` (window, prompts, budget caps) and
  `[heart.tick] agenda_start`, all documented in the sections above.
