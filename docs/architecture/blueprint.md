# Ansina — Architecture Blueprint

This document distills the OpenClaw codebase (vendored locally at `openclaw-main/`, not tracked by this repo — see `.gitignore`) into a class/function inventory, states what Ansina deliberately takes and refuses from it, and lays out Ansina's own target architecture. It is the primary input for `AGENTS.md` Layer 5 and for every M0/M1 issue.

Ansina is a new, self-owned AI agent replacing day-to-day reliance on OpenClaw. OpenClaw is broad (≈2,900 non-test TypeScript files across `src/` plus 23 workspace packages) and permanently in beta. Ansina trades that breadth for a small, boring, provable core.

| | OpenClaw | Ansina |
|---|---|---|
| Runtime | Node.js / TypeScript | Python ≥ 3.14 |
| Surface | 20+ chat channels + WS gateway + Control UI | One internal REST API. No channels. |
| Models | Cloud providers only | Embedded "Heart" model in-process + remote "Brain" |
| Scale | 158 plugins, 366 RPC methods, ~130 SQLite tables | Small, boring, provable |

---

## §1 OpenClaw structural inventory

Class/function names and file paths only — no parameters, no exhaustive coverage. Paths are relative to `openclaw-main/`.

### Agent loop — `packages/agent-core/`

The path from "user turn" to "model call" to "tool execution" to "repeat":

```
Agent.prompt (agent.ts)
  → runAgentLoop (agent-loop.ts)
    → runLoop                       # THE loop: outer = follow-ups, inner = tool-call cycles
      → streamAssistantResponse     # build context → call model → fold stream into AssistantMessage
      → executeToolCalls            # sequential or parallel batch executor
        → resolveToolCallTool → prepareToolCall → tool.execute(...) → createToolResultMessage
      → prepareNextTurn / shouldStopAfterTurn
```

| Symbol | File | Purpose |
|---|---|---|
| `runLoop`, `runAgentLoop`, `runAgentLoopContinue` | `agent-loop.ts` | The main loop and its two entry modes (new turn vs. resume). |
| `streamAssistantResponse` | `agent-loop.ts` | Applies context transforms, resolves auth, calls the model, folds deltas. |
| `executeToolCalls`, `executeToolCallsSequential`, `executeToolCallsParallel` | `agent-loop.ts` | Tool batch execution, two strategies. |
| `class Agent`, `Agent.prompt`, `Agent.continue`, `Agent.steer` | `agent.ts` | Stateful wrapper: owns messages/model/tools, queues, abort controller. |
| `class PendingMessageQueue` | `agent.ts` | Steering/follow-up message queue. |
| `AgentMessage`, `AgentContext`, `AgentState`, `AgentTool`, `AgentEvent` | `types.ts` | Core data model (see §1 data types below). |

### Sessions — `src/agents/sessions/`, `src/config/sessions/`

`class AgentSession` (mixin chain: Base → Prompting → Tree → …) wraps one agent-core `Agent` plus one `class SessionManager`. **The transcript is a tree, not a list** — `SessionEntry` union with parentId + leaf pointer + branches — persisted to SQLite (`session_nodes`, `transcript_events`, …) with a JSONL mirror for import/export. This is the single biggest structural idea worth stealing: branch-and-summarize instead of linear truncation.

### Context assembly & compaction — `src/context-engine/`

```ts
interface ContextEngine {
  bootstrap?, ingest, ingestBatch?, afterTurn?, commitTurn?,
  assemble,   // → AssembleResult { messages, estimatedTokens, systemPromptAddition?, ... }
  compact,    // → CompactResult
  maintain?, prepareSubagentSpawn?, onSubagentEnded?, dispose?
}
```

Pluggable via a registry (`resolveContextEngine`); a `LegacyContextEngine` no-op is the default. Built-in compaction (`packages/agent-core/src/harness/compaction/compaction.ts`): `shouldCompact` → `findCutPoint` → `prepareCompaction` → `generateSummary` → `compact`.

### Tools — `packages/agent-core/src/types.ts`, `src/agents/tools/`

```ts
interface AgentTool {
  name, label, description, parameters,  // TypeBox schema — described to the model
  execute(toolCallId, args, onUpdate, signal) → AgentToolResult
}
```

**Multi-stage approval layer**, not a single gate:
1. Static allow/deny policy (`tool-policy.ts`) — `collectExplicitAllowlist/Denylist`.
2. Policy pipeline (`tool-policy-pipeline.ts`) — scoped by session/sender/sandbox.
3. Per-call `before_tool_call` hook (`agent-tools.before-tool-call.*`) — can block or defer to human approval.
4. Bash-specific exec approvals (`bash-tools.exec-approval-*.ts`).
5. Durable operator approvals stored in SQLite (`operator_approvals`, `exec_approvals_config`).

### LLM abstraction — `packages/llm-core/`, `packages/ai/`

```ts
interface ApiProvider<TApi> { api, stream, streamSimple }
type StreamFunction = (model, context, options) => AssistantMessageEventStreamContract
```

**The load-bearing rule**: `stream` must return synchronously and **never throw after invocation** — every failure is encoded as a terminal `error` event on the stream, not a thrown exception. Event union: `start | text_delta | thinking_delta | toolcall_delta | done | error`. One adapter per API family (Anthropic, OpenAI completions/responses, Google, Mistral, Azure...), registered lazily into a `createApiRegistry()`.

### Model catalog & fallback — `packages/model-catalog-core/`, `src/agents/`

`ModelCatalogModel` (cost, contextWindow, compat flags) → `normalizeModelCatalog` → `resolveModelCandidateChain` → `runWithModelFallback` → `classifyFailoverReason` (auth / overloaded / context_overflow / …) drives auth-profile rotation, then model fallback, then bounded whole-chain retry.

### The "utility model" — `src/agents/utility-model.ts`

`resolveUtilityModelRefForAgent()` picks a provider-declared cheap model (e.g. `claude-haiku-4-5`) used for session titles, tool-call purpose titles, progress narration, and session digests, with automatic fallback to the primary model. **This is OpenClaw's closest analogue to Ansina's Heart** — worth naming explicitly, because Ansina inverts the relationship: OpenClaw's cheap model does opportunistic text tasks; Ansina's Heart does none of that (see §3) and instead owns the always-on liveness loop.

### Service layer — `src/gateway/`, `src/config/`, `src/cron/`, `src/process/`

- `createGatewayHttpServer()` (`server-http.ts`) — hand-rolled route table over `node:http`, not Express/Fastify. Primary surface is actually a framed WebSocket protocol (`packages/gateway-protocol`, TypeBox schemas, ~366 RPC methods), REST is secondary (`/v1/models`, `/v1/chat/completions`, `/tools/invoke`).
- Config: Zod v4, layered `defaults → $include files → main file → ${ENV} substitution → env vars`, fail-fast validation (`src/config/io.load.ts`).
- `class CronService`, `createProcessSupervisor()` — scheduling and child-process lifecycle.
- Structured logging (`src/logging/`) treats **redaction as first-class**: every formatter path runs through `redactSensitiveText`/`redactToolPayloadText`, not bolted on later.

---

## §2 What Ansina takes, and what it refuses

**Takes:**
- The provider-port shape (`ApiProvider { stream }`) and its never-throw-after-invocation rule for streaming.
- The tool contract (`name/description/parameters/execute`) plus a real approval gate — even a single-stage one in M0.
- Session-as-tree, deferred to a later milestone, but named now so early schema choices don't foreclose it.
- The `ContextEngine` seam (`ingest`/`assemble`/`compact`) as a named interface even before it has more than one implementation.
- Layered config with env substitution and fail-fast validation.
- Structured logging with redaction built into the formatter, not added after a leak.
- (M9) A supervised external executor behind a port, not a library import: `AgentRunner` applies the same `stream`-never-throws-after-invocation discipline §1 and §3 establish for the Brain to a *process* boundary instead of a *network* one. **Architecture amendment**: the "daemon itself never shells out" invariant is narrowed twice, each time to one place. `ansina.dev` shells out once, at boot (the Vector sidecar), and `ansina.opencode` runs exactly two kinds of `opencode` process, `opencode --version` and one supervised loopback-only `opencode serve`, plus `ps` lookups for process-tree bookkeeping. `src/ansina/telemetry/sampler.py` is unaffected: per-sample shelling out stays refused (`getrusage`, not `ps`).

**Refuses:**
- **Channels.** `src/channels` is 261 non-test files and its `ChannelId` type bleeds into 62 files under `src/agents`, into cron (`CronDelivery.channel`), into the config schema, and into the published wire protocol. Removing it post-hoc would break delivery, cron, health reporting, and the protocol simultaneously. This is the concrete cautionary tale: Ansina has **zero** channel concept anywhere, including in naming — there is no `ChannelId`-shaped placeholder to tempt future scope creep.
- The plugin mega-surface (~60 `api.register*` extension points, ~45 lifecycle hooks, 158 bundled plugins).
- The WS gateway + Control UI + MCP-server-hosting layer.
- Worker/node distribution (`src/worker`, `src/gateway/worker-environments`).
- The ~130-table shared state DB. Ansina starts with one table (`schema_version`) and grows it deliberately.

---

## §3 Ansina target architecture

Hexagonal: one HTTP surface, one kernel, named ports, adapters landed only as their milestone arrives.

```mermaid
flowchart LR
    Client["Client\n(internal caller)"] -->|Bearer token, HTTPS/loopback| API["REST API\n(FastAPI)"]
    API --> Kernel["Kernel"]
    Kernel --> Heart["HeartRuntime port\n(in-process: MLX)"]
    Kernel --> Brain["BrainProvider port\n(remote, OpenAI-compatible)"]
    Kernel --> Tools["ToolRegistry"]
    Kernel --> Hands["AgentRunner port\n(HTTP to one supervised opencode serve)\nreached via POST /opencode/runs\nand the Heart's gated start"]
    Kernel --> Store["SessionStore / MemoryStore\n(SQLite)"]
    Kernel --> Clock["Clock / EventBus"]
```

### The Heart/Brain contract

The **Heart** is a ≤4B-parameter, 8k-context model running **in-process** (no subprocess, no HTTP hop) as an always-on autonomic tick loop. Its day-one job is narrow and explicit: **decide idle vs. act vs. escalate**, nothing else. It does not answer user requests, does not summarize, does not route, and never writes anything a model executes (see "The daily autonomy loop" below for the one place its decision starts work). Every prompt the Heart ever sees must fit comfortably inside 8k tokens — that is a hard constraint, not a target, because the model quality at 4B does not tolerate a crowded context.

The `HeartRuntime` port + capability probe (issue #10, `src/ansina/heart/`) ship with **MLX only** as the primary, Apple-Silicon-only adapter. A portable, non-Apple-Silicon adapter was originally scoped as `llama-cpp-python` in issue #10, but was cut to a follow-up issue: the only non-Apple hardware available at the time (a Fedora / AMD RX580 box) has no llama-cpp-python-compatible GPU — Vulkan is the only acceleration path there, and it's out of scope — so a fallback adapter would have shipped unprovable on any machine actually available, the same class of speculative surface §2 refuses for `ChannelId`. Until the follow-up lands, a non-Apple-Silicon host with `[heart] enabled = true` fails loudly at boot with `HeartUnavailableError` rather than silently degrading — that failure mode, not a working fallback, is what issue #10 actually guarantees on non-Apple hardware today.

**M6 (issues #53–#56, #58) is what actually exercises this port for the first time.** Every milestone before it wired the plumbing — the adapter, the tick loop, `BrainProvider` — without ever calling `generate()` outside a unit test. #53 ran a real MLX model (`mlx-community/gemma-4-e2b-it-4bit`, chosen from a bench ladder) against the real Mac Mini M4, measuring 97.2% tick-decision accuracy with zero parse-fallback; #54 fed the daemon's own live state into every tick and added a circuit breaker so an unattended run fails safe; #55 gave every tick a durable, readable trace (`heart_journal`, `GET /heart/journal`); #56 ran the whole loop unattended for hours and found it stable (no unbounded RSS growth, no tick-duration or scheduling drift — see `docs/heart/soak.md` for the procedure; this repo does not carry forward a standing findings/evidence write-up of its own — that analysis, if any, is the external consumer corpus's job, per `docs/ml/corpus-contract.md`'s own lifecycle). The tick loop's `idle`/`act`/`escalate` decision is no longer a plumbing exercise — it is a measured, reproduced behavior on the actual deployment target.

The **Brain** is a 35B+ model reached through a `BrainProvider` port, cloud-backed by default (OpenAI-compatible adapter), with a local adapter possible later. All real reasoning happens here. The Heart never replaces it.

The port + its OpenAI-compatible adapter (issue #12, `src/ansina/brain/`) ship with the same load-bearing invariant OpenClaw's `ApiProvider` has (§1): `stream()` returns synchronously and never throws after invocation — every failure, including one after bounded retry is exhausted, surfaces as a terminal event on the stream, not a raised exception. A local 35B adapter and multi-provider routing/fallback chains are explicitly out of scope for issue #12, the same "cloud is the only fast path proven on hardware at hand" reasoning that scoped the Heart's MLX-only adapter above. `create_app` wires the port into its lifespan the same way it wires `HeartRuntime`, gated by `[brain] enabled` independently of `[heart] enabled`. M6's own multi-hour soak measured the `escalate` rate in a healthy steady state as the evidence input to whether wiring it to `stream()` was safe to do next as-is or needed a dedup/cooldown rung first — the verdict itself isn't carried forward in this repo as a standing write-up, but its conclusion (safe as-is, no dedup/cooldown rung) is what issue #64 acts on: the tick loop's `escalate` decision is the first real caller of `stream()`, gated by its own `[heart.tick] escalate_to_brain` flag (default `false`) independently of `[brain] enabled` itself.

Three further Heart duties, request triage, context curation and structured extraction, were each run as a gated experiment that had to beat a stated baseline before adoption, not be adopted on vibes. Curation and extraction both resulted in REJECT; triage has no adopted verdict, and no inbound request surface exists to triage. All three stay bench-only, wired into the tick loop and into no route.

### The Hands contract

**Hands** is OpenCode (`anomalyco/opencode`, MIT), hosted as an Ansina-supervised, workspace-confined executor rather than built in-house. Unlike the Heart and the Brain, there is no model-quality question to gate behind a benchmark here: Hands does not reason or decide anything on Ansina's behalf, it only *executes* what an operator or the Heart's gated start hands it, inside a dedicated workspace outside this checkout, an isolated `HOME`, a deny-by-default permission block and an allow-list child environment.

The `AgentRunner` port (`src/ansina/opencode/runner.py`) carries the same load-bearing invariant the Brain's `BrainProvider` does (§1, §3 above), applied at a process boundary instead of a network one: `run()` never raises once a run is under way, `asyncio.CancelledError` being the one exception, and every other failure (a refused connection, a timeout, an output-size cap) resolves into a terminal `RunOutcome`. The narrow exception, named here rather than left implicit: `queue_max_depth`, an oversized request and an unavailable runner are rejected synchronously at the very top of `run()`, in an admission phase before anything is started. The port speaks only typed `RunRequest`/`RunEvent`/`RunOutcome`/`CompactOutcome` values, never argv, pids or HTTP. `OpencodeHttpRunner` is its only adapter: it drives the one `opencode serve` Ansina supervises, over HTTP plus the server's SSE event stream (session create, prompt, interrupt, compact).

Why one supervised server instead of a one-shot `opencode run` per call: every `opencode` command other than `serve` is routed through OpenCode's own auto-started background service, one per `HOME`, whose config is cached at first spawn and which outlives Ansina and is not Ansina's to stop. Ansina therefore runs exactly two kinds of `opencode` process (`--version` and its own `serve`) and treats the second as owned infrastructure: loopback-only, on a fixed port (an occupied port is a refusal, never reused or killed), behind a per-process basic-auth password, restarted if it dies, stopped together with its descendants, its crash-orphan reaped by the next boot from a SQLite record, and refused (run intake paused) if the permissions it reports are looser than the config Ansina rendered. Its failure never takes the daemon down; it shows only as `/readyz` `opencode_server`. The workspace is operator-extensible but stays confined: skills, MCP servers, named credentials and OpenCode's own AGENTS.md are passed through verbatim (Ansina stays board-agnostic and knows no tool by name), and `bash` can run as allow-with-a-mandatory-denylist instead of an allowlist.

`POST /opencode/runs` (resource `opencode.runs`, `sensitive=True`: launching an autonomous coding agent demands a live sudo grant for every role but `Admin`) is the inbound route, backed by `ansina.opencode.service.OpencodeRunService`, which owns the queue, the backlog and the concurrent background tasks that drive `AgentRunner.run()` once a run is admitted. `opencode_runs` is this codebase's first **mutable** status table, a deliberate departure from the append-only traces (`heart_journal`, `login_attempts`, ...): a submitted run has a real lifecycle (`queued` -> `running` -> one of `succeeded`/`failed`/`timeout`/`cancelled`), and the *append-only* trace of that same lifecycle is the `kind=opencode/` telemetry stream, not this row. Every run produces its `submitted` telemetry line before the route returns (`OpencodeRunService.submit()` writes it synchronously, never deferred to the background task), which makes "an unobserved executor is refused" load-bearing rather than aspirational. `GET /opencode/status` and `POST /opencode/intake/{pause,resume}` (resource `opencode.intake`) are the one kill switch; an operator and the Heart's bounded `pause_intake` intervention both call the same method. The same `submit()` also serves the Heart: its bounded interventions (a fixed five-action enum: retry, nudge, compact, pause intake, escalate to the Brain, chosen by a deterministic policy and never by model output) and its gated agenda start, below. Every run records who started it (`origin`: `manual`, `intervention` or `agenda`).

### The daily autonomy loop

M12 is where Ansina starts doing work by itself, and it **amends M9's "the Heart never creates new work"**: the Heart now decides *when* a start happens, inside deterministic gates, never *what*. Its output is still consumed only as act / don't act; it never chooses the prompt (the operator's `[opencode.agenda]` template), the session (today's) or the time (the gates). The reason it is safe to say so is that the experiments which would have given a model more authority were measured and REJECTed (context curation, structured extraction), so nothing a model writes ever reaches OpenCode.

The pieces, each deterministic and individually off by default: one OpenCode session per calendar day (`opencode_sessions`, the day read in `[opencode] timezone`); an operator work window and three prompt templates (`Agenda`, pure and side-effect free); daily caps on runs, minutes and cooldown (`AgendaBudget`, applied to Heart-started runs only, never to a manual run or an in-flight one); and the gated start itself. `AgendaStateSource` tells the Heart whether the window is open and the executor idle; on `act`, `AgendaStartHandler` consults `AgendaGates`, the single place that decides (`disabled`, `outside_window`, `intake_paused`, `run_active`, then the budget's gates), and either submits the kickoff or continuation prompt into the daily session or journals which gate refused. The day ends on Ansina's own clock, not a Heart judgment: `DayCloser` runs the handoff prompt into the day's session at `work_end`, compacts the session, and the next day's first run forks the compacted one. If either step fails the day still closes, uncompacted, and the next day starts fresh. Both the start and the close are visible in `heart_journal`, `opencode_runs`, `opencode_sessions` and the `kind=opencode/` corpus (`origin`, the session a run executed in, a `day_close` line).

### Primary target hardware

Mac Mini 2024, Apple M4, 16 GB unified memory — this is the deployment target and it shapes the adapter priority (MLX first). The Fedora/AMD-RX580 development machine is incidental and must not shape design decisions.

### Identity & access control

M2 (`src/ansina/auth/` + `api/authorization.py`/`api/route_audit.py`/`api/routes/{sudo,users,groups,role_assignments,roles,permissions}.py`) replaces the M0 single-shared-secret model with real identity and a permission model keyed on data, not code: **permissions are rows**, not an enum — the entire authorization question is "does one of the caller's roles hold a `role_permissions` row for (this resource, this verb)?", true for both the four builtin roles and any future admin-defined one. A resource is a stable, dotted, URL-independent name a route declares for itself (e.g. `heart.tick`, `auth.users`); a startup-time route-coverage audit walks every registered route and refuses to boot if any lacks exactly one such declaration, and that same walk is the resource catalog's only source — the catalog can never drift from what the API surface actually enforces.

Four fixed roles, strictly increasing: `Read` (GET) → `Write` (+POST/PUT/PATCH) → `Maintain`/`Admin` (+DELETE and every `auth.*` resource, the identity/access-control surface itself). `Maintain` and `Admin` hold identical grants under this fixed policy — they diverge only via **sudo step-up**, mirroring Linux `sudo`: a resource can be marked `sensitive=True`, which requires any role but `Admin` to present a live, short-lived grant obtained by re-verifying a credential through a pluggable `StepUpVerifier` port. Issue #37 made this fail-closed on sensitivity alone rather than on the `Maintain` role slug specifically — the M2-era gate checked `maintain ∈ role_slugs`, which a custom role (below) holding neither builtin slug would have silently bypassed the moment one existed — and generalized `StepUpRegistry.for_principal` from one fixed verifier to every verifier the caller is actually enrolled in (`StepUpVerifier.is_enrolled`), resolved via an optional `factor` field once more than one is enrolled; a caller enrolled in none gets its own 403 (`ansina.auth.step_up_unavailable`) rather than burning a failed-attempt lockout slot against a credential it could never hold. A missing/expired/wrong/revoked grant answers its own 403 (`ansina.auth.sudo_required`), never a misleading 401 — the bearer token is still fine, the caller just hasn't stepped up.

Users/Groups/Roles are exposed over the REST API itself (`/auth/users`, `/auth/groups`, role attach/detach, `GET /auth/roles`/`GET /auth/permissions`), `Admin`/`Maintain` only, every mutation sudo-gated for `Maintain` — the first surface where that mechanism protects something an operator actually cares about, rather than only a break-glass route. Two invariants hold server-side, stated in permission terms so they generalize once non-builtin roles exist: no caller can grant a `role_permissions` row it does not itself effectively hold (only `Admin`, sudo grant or not, may ever mint a new `Admin` assignment or hand out an `auth.*` permission), and the last remaining `Admin` can never be deleted, deactivated, or demoted — there is no route back from a database with zero admins. Deleting a user is a one-way tombstone, not a row removal: every credential, role assignment, group membership, and live sudo grant is purged in one transaction, while the row and its identity record survive for audit attribution — nothing survives that could authenticate or authorize again, so a hand-edited "reactivate" on a deleted row restores nothing. Builtin roles are permanently read-only over this API — their grants are owned by the reconciler that seeds them at every boot — but M2 shipped `GET /auth/roles`/`GET /auth/permissions` specifically so a follow-up custom-roles milestone could add write routes over the same tables rather than a new discovery mechanism; M3's issue #40 is that follow-up.

M4 (issue #30) adds a third resource policy class alongside ordinary and `auth.*` resources: **`me.*`**, a self-resource prefix (`auth.policy.is_self_resource`) granting every verb to every builtin role unconditionally — `Read` included, the one exception to `auth.*`'s "Maintain/Admin only" rule. This is not an escalation: the subject of a `me.*` action is always the authenticated caller themselves, so no `me.*` route can reach another user's data, by construction. `GET /auth/me` (`api/routes/me.py`) is the first route on it — resource `me.profile`, path `/auth/me`, the two deliberately decoupled since a resource is a stable, dotted, URL-independent name, never sudo-gated, returning the `Principal` `BearerAuthMiddleware` already resolved plus, as of issue #37, `step_up_factors` — the one field that costs an extra indexed `credentials` read, since enrollment isn't part of what resolving a `Principal` itself does. Issue #28 (done) adds `me.tokens` on the same prefix — `POST`/`GET`/`DELETE /auth/me/tokens[/{id}]` — for self-service API token issuance/revocation; `last_used_at` bookkeeping on successful authentication is coalesced to at most one write per token per `[security] token_last_used_resolution_seconds` (default 300s), not per request, since the authentication lookup already full-scans `credentials` on every request and a write there would serialize SQLite writers against the tick loop. Issue #39 (done) makes `credentials.expires_at` — present on the table since M2 but never enforced — real: `CredentialRepository.find_api_token_credential`'s query filters `expires_at IS NULL OR expires_at > now`, so an expired token stops authenticating the same way an inactive/tombstoned user's already does, with no distinguishable response; `NULL` (the default for every M2/M4-era token, and still the default with no `ttl_seconds` argument) means never-expiring. This is what lets issue #43's OIDC-minted token honestly call itself short-lived, and stops an IdP-side revoke from leaving a permanent Ansina credential behind.

Issue #38 makes `GET /auth/permissions` a trustworthy input for the custom-role editor above: each entry now carries only the verbs its resource is actually served on (`resources.verbs`, populated from `route_audit.audit_route_coverage`'s own `route.methods` union — a `system.version`-shaped GET-only resource no longer advertises POST/PUT/PATCH/DELETE as if they were grantable) plus its `auth.policy.PolicyClass` (`ordinary`/`auth`/`self`) and a `grantable` flag that's `False` for every `me.*` resource — every builtin role already holds every verb there, so offering one as a grantable row would communicate an escalation that doesn't exist. It also closes a gap in `auth.reconciler.sync_resources`: retiring a resource that's no longer declared cascades away its `role_permissions` rows, and now logs a warning naming any **custom** (non-builtin) role that held a grant there before that cascade runs — builtin-role grants are unaffected, since `reconcile_builtin_roles` rebuilds those unconditionally at every boot regardless of what's retiring.

Issue #40 (M3) opens the write half of the role catalog #38 made trustworthy: `POST`/`PATCH`/`DELETE /auth/roles`, `Admin`-or-sudo'd-`Maintain` only — the fail-closed sudo gate #37 built specifically so a custom role granting an `auth.*` permission couldn't dodge step-up by not being named `maintain` now covers the routes that actually create such a role. `PATCH`/`DELETE` refuse a `builtin=1` role outright, regardless of caller, so the four builtin roles stay exactly as read-only and reconciler-owned as M2 left them. `DELETE` additionally refuses a role still referenced by any `role_assignments` row — an explicit repository-layer check, `RoleRepository.delete()`, that runs *before* any `DELETE` statement, so `role_assignments.role_id`'s `ON DELETE CASCADE` is never the thing deciding whether an in-use role disappears. Every mutation runs the submitted grant set through two checks: first, `auth.management.assert_grants_grantable` — is each `(resource, verb)` actually catalogued, `grantable` (not a `me.*` self-resource), and a verb that resource's routes actually serve, per #38's own fields? — since an uncatalogued or non-grantable resource can never be an escalation and answering a typo with a self-escalation refusal would be misleading; then `assert_may_grant_permissions`, issue #27's self-escalation guard (`assert_may_assign_role`'s own `auth.*`/subset logic) generalized to a raw grant set rather than an existing role's, so the identical check now runs at grant-*edit* time as well as at role-*assignment* time — M3's open consideration #8, resolved.

Issue #42 (M3) gives `role_mappings` — a table that's shipped empty since M2 — a management API and enough provenance for a claims-based login sync to be safe. The gap it closes: without a way to record *who* created a `role_assignments` row, a per-login role refresh would have to choose between never revoking an IdP-side removal or wiping an Admin's manual grant on every login. The fix is one column, not a new table: `role_assignments.source` (`'local'`, the default every historical row backfills to, or a provider identifier), plus a unique index on `role_mappings (provider, claim, value, role_id)` the write routes below rely on for a real 409. `GET`/`POST`/`DELETE /auth/role-mappings` (resource `auth.role_mappings`) need no policy change — they fall under `auth.policy`'s existing `auth.`-prefix rule — and `POST` runs the submitted mapping through the same self-escalation guard `POST /auth/roles` uses (`assert_may_assign_role`, treating a mapping as a deferred assignment onto the role it names), so a sudo'd `Maintain` can't stage a mapping onto `admin` for a later sync to apply. The actual reconciliation logic, `ansina.auth.role_sync.sync_mapped_roles(db, user_id, provider, claims)`, shipped and was tested here with **no caller yet** — deliberately: proving its provenance rules (every read and write scoped to `role_assignments` rows whose `source` equals the calling provider, via the new `RoleAssignmentRepository.role_ids_for_subject`/`assign(source=...)`/`unassign(source=...)`) against a synthetic claims dict kept that logic decoupled from a login-exchange code path that's simultaneously validating a JWT. Issue #43's OIDC login exchange is purely a caller of this function, not a co-author of it — see below.

Issue #43 (M3, done) closes the milestone: federated login via OAuth 2.0/OIDC, shaped as a **login exchange** rather than a per-request authenticator — the resolution to an open design question raised during M3 planning (`Authenticator`'s `authenticate(credential: str) -> User | None` contract is sync and side-effect-free; a code flow involving a network round trip to an IdP and a database write doesn't fit it, and forcing it to would mean either blocking the authenticator chain on an HTTP call for every request or caching a decision somewhere new). The alternative taken: `POST /auth/oidc/login` + `GET /auth/oidc/callback` run the whole authorization-code + PKCE flow once, at login time, and the *only* thing that survives it into the ordinary request path is a plain `api_token` — the exact credential shape `ApiTokenAuthenticator` already knows how to check. `Authenticator`, `BearerAuthMiddleware`, `resolve_principal`, and the entire `tui/` client needed zero changes.

The callback's five steps run in one fixed order, and getting that order right is the acceptance criterion that matters most: single-use `state` lookup (CSRF; `OidcLoginStateRepository.take()` deletes a row the instant it's read, so replay and "never existed" are indistinguishable) → code exchange (PKCE `code_verifier`, proving this process started the login it's completing) → ID-token validation → provision-or-link the user → `sync_mapped_roles`. Every step before "provision" can only ever reject; nothing before it touches `users`, `external_identities`, or `role_assignments`. ID-token validation (`ansina.auth.oidc.validate_id_token`) is one `jwt.decode()` call with `algorithms` pinned to an asymmetric-only tuple (RS/PS/ES families, never `none`, never `HS*`) — the concrete risk that pin closes is "algorithm confusion": if a decode call trusted the token's own `alg` header, a JWKS's public RSA/EC key could be handed back to the same call as an HMAC *secret*, and anyone who can compute HMAC-SHA256 over a known public key can forge a token. `options={"require": [...]}` makes presence of `exp`/`iat`/`iss`/`aud`/`sub` mandatory, not just their value when present; `nonce` has no equivalent in `jwt.decode` itself, so it's checked separately with `hmac.compare_digest`, matching this login's own stored value.

Just-in-time provisioning had a real decision buried in it: what happens when a claims-derived username (`preferred_username` → `email` → `sub`, in that order) matches an *existing local user* with no `(provider, subject)` link of its own? Three options were on the table — refuse outright, auto-disambiguate with a suffix, or link the IdP subject onto the existing account. Linking was chosen: it is what lets an operator migrate a local user onto an IdP with no separate migration step, and it is the only option consistent with how `sync_mapped_roles` already treats roles — a `source='local'` grant on the same user survives a provider sync untouched, so a linked account keeps whatever an Admin gave it plus whatever the IdP now grants. The trade-off is named, not hidden: linking confers the existing account's roles onto whoever the IdP next asserts that username for, so it's narrowed by three refusals (a tombstoned, deactivated, or bootstrap-identity target) and a `logger.warning` naming both identities on every link, and the choice itself is documented in `README.md`'s federated-login paragraph rather than left for an operator to discover by reading code.

`/auth/oidc/login`/`/auth/oidc/callback` are the first entries `api/auth.py`'s `PUBLIC_PATHS` gained beyond the two health probes since issue #5 — a caller cannot hold a bearer token before it has completed a login, so this widening is structural, not an oversight, and it's called out here, in `README.md`, and in the PR that shipped it, per the milestone's own instruction not to slip it in silently. `[security.oidc]` follows the established `enabled: bool = False` + no-boot-time-network-call pattern `[heart]`/`[brain]` set: an unreachable or misconfigured IdP fails an individual login, never startup. New base dependencies, approved during M3 planning: `pyjwt[crypto]` (ID-token signature validation, pulling `cryptography` — already a base dependency since #41's TOTP envelope) and `httpx` (the login exchange's own transport, promoted from a transitive/dev-only dependency to a direct one since it's now used for real). PKCE (RFC 7636, S256) is included though the issue's own written scope never named it — a deliberate widening recorded here rather than silent scope creep, cheap to add while the state table (`oidc_login_states`) was being designed anyway. Out of scope, matching the milestone's own plan: any identity provider beyond OIDC-compliant ones, and an OIDC re-auth `StepUpVerifier` for sudo step-up — dropped during planning once #41's TOTP was reframed as the universal answer to "no local password forced on a federated user," without a second code flow or a browser-to-CLI grant hand-back to design.

**Bootstrap identity vs. configured admin** (issue #28): reviewing how the bootstrap credential's rotation worked while building self-service tokens surfaced a real problem — `ANSINA_SECURITY__API_TOKEN` used to override the bootstrap identity's own credential on every boot, which becomes indistinguishable from "the break-glass root credential lives in an environment variable and gets swapped on every restart" once self-service tokens exist. The fix splits the identity in two. The **bootstrap identity** is now purely a break-glass credential: auto-generated unconditionally on first boot, printed once, never overridable, never rotated — it can hold exactly one `api_token`, ever, enforced at the route layer (`ansina.auth.bootstrap.is_bootstrap_identity`), and `bootstrap_admin_enabled` toggling it off then on regenerates a credential only when it's currently credential-less, never touching a live one. The **configured admin** (`ANSINA_SECURITY__ADMIN_USERNAME` + `API_TOKEN`, required together) is an ordinary `provider='local'` user, provisioned once at first boot specifically so a scripted install or CI gets a known, reproducible Admin credential without ever touching the bootstrap identity or scraping its banner; once created it self-mints and revokes its own tokens the same way any other user does, and any later boot with the same env vars is a silent no-op rather than a startup failure, since a systemd unit or container that keeps the same environment across every restart must not crash on a routine one. Detecting "first boot" for the configured admin has to exclude the bootstrap identity's own `user_id` from the check — `ensure_bootstrap_admin` runs first in the boot lifespan and, on a genuine first boot, has already inserted its own `users` row by the time the configured-admin check runs, so gating on "is `users` empty" would wrongly conclude it's never the first boot.

### Control surface

M4 (`tui/`, issues #30, #28, #31–#35) gives Ansina its first and only operator UI: **why a TUI/CLI over the same REST API, and not an internal WebUI.** §2 already refuses the WS gateway + Control UI wholesale, and Ansina has zero channel concept anywhere — a control surface that added a second way in, or a privileged side channel talking to internals the REST API doesn't expose, would be exactly that refused shape wearing a different name. `ansina-tui` follows the `gh`-CLI precedent instead: a thin client over the *public* API, nothing more. A WebUI is refused **permanently** here, not deferred.

**Why the client is dependency-isolated and never imports `ansina`.** `tui/` is a standalone project — own `pyproject.toml`, `uv.lock`, `.venv`, CI job — that reaches the daemon over HTTP only, the same as any third-party client, and this is load-bearing, not a style choice: it is the proof that the REST API is genuinely sufficient to operate the service. If some operation were only reachable in-process, the client could not do it and the gap would show up immediately as a missing command, not as a documentation omission. `tui/tests/unit/test_isolation.py` pins this mechanically — no `ansina`/`ansina.*` module may appear in `sys.modules` after a full CLI run — so it can't silently regress.

**Why the TUI is the bare-invocation front door.** Ordinarily, "no arguments" prints help; `ansina-tui` inverts that on purpose. Because Ansina will never have a WebUI, the terminal is the honest home for the richer, interactive operator experience later milestones will want, so the TUI should be the thing you get by typing the program's name — any argument at all (a subcommand, `--help`, `--version`) is the CLI instead, and a non-TTY bare invocation prints help to stderr and exits `2` rather than trying to render into a pipe. The TUI is deliberately **read-only** in M4 — no pause/resume, no user/role management — so mutations stay where confirmation and sudo prompting are unambiguous: the CLI. `ansina-tui api` is the universal escape hatch underneath both surfaces, reaching all 28 routes with no per-route special-casing and no allow-list that could drift out of sync with what the daemon actually serves.

### Telemetry, Dev Mode, and the report bucket

M7 ships the Heart's own operational data out of the daemon through three
deliberately separate mechanisms, rather than one merged pipeline:

- **Producer** (issue #61, `src/ansina/telemetry/`): the daemon itself, in-process,
  appends one RSS/tick/decision sample every `[telemetry] sample_interval_seconds`
  and mirrors its own redacted log stream — both to rotated files on local disk only,
  never SQLite, never uploaded by this code path. `[telemetry] enabled = false` (the
  default) is a byte-for-byte no-op.
- **Shipper** (issue #62, `src/ansina/dev/`, `deploy/vector.toml`): under
  `ansina --dev` only — never the ordinary boot path — the daemon preflights and
  supervises Vector (pinned to 0.45.x; every later release defaults to a
  request-checksum behavior Cloudflare R2 rejects outright,
  vectordotdev/vector#23029) as a disk-buffered sidecar that continuously tails
  those same rotated files and ships them to the configured `[telemetry.s3]` bucket
  under `kind=telemetry/`/`kind=runlog/`/`kind=opencode/`. A failed preflight check (missing binary,
  unconfigured bucket, `[telemetry]` itself off) is a logged skip, never a crash;
  `[dev] enabled = false` (the default) is the same no-op shape.
- **One-shot publish** (issue #59, `heart/eval/storage.py`'s `ReportStorage` port;
  issue #63, `src/ansina/ml/contract.py`): whole finished files, not a continuous
  stream — a bench/soak run's own best-effort upload hook, the standalone
  `make heart-bench-publish` backlog migration, and `publish_contract_schema()`'s
  unconditional re-upload of the versioned corpus schema to
  `_contract/corpus-schema-v<N>.json` on every real run. All three share the one
  `ReportStorage` Protocol and the bucket's hive-partitioned key layout; none of
  them run on either CI leg.

`docs/ml/corpus-contract.md` (issue #63) is the schema every one of those bucket
keys answers to — versioned (currently `schema_version: 6`), self-discoverable at
`_contract/corpus-schema-v6.json`, and one-way by design: Ansina publishes it and
reads nothing back, and any future change to the contract is expected to arrive as a
GitHub issue filed against this repo, not a reverse integration this repo builds
toward. Practical how-to detail for all three lives in `docs/heart/bench.md` and
`docs/dev-mode.md`, not here.

---

## §4 Roadmap

```mermaid
flowchart TD
    M0["M0 — Skeleton\npackaging · config · logging · REST API\nauth · persistence · CI · docs\n(zero model code)"]
    M1["M1 — Heart & Brain\nHeartRuntime port + MLX adapter\nautonomic tick loop\nBrainProvider port + OpenAI-compatible adapter"]
    M2["M2 — RBAC & Access Control\nUser/Group/Role data model + permission model\nauthorization enforcement + route-coverage gate\nsudo step-up\nUsers/Groups/Roles management API"]
    M4["M4 — Ansina CLI/TUI\nansina-tui: TUI (bare) + CLI (subcommands)\nme.* self-resources: /auth/me · /auth/me/tokens\ndependency-isolated client, HTTP only"]
    M3["M3 — Custom Roles & Federated Identity\ncustom roles · OIDC · TOTP step-up\n(#37-#45, #47 — shipped)"]
    M5["M5 — Password Login & Third-Party API Clients\npassword policy · login throttle · POST /auth/login · CORS\n(#48-#51 — shipped)"]
    M6["M6 — Heartbeat: First Real Beat\nreal MLX model on the Mac Mini M4\ndaemon self-state + circuit breaker\nheart_journal · multi-hour soak\n(#53-#56, #58 — shipped)"]
    M7["M7 — Heartbeat: First Brain Call\nescalate wired to BrainProvider.stream()\nreport bucket + versioned corpus contract\ntelemetry producer + Dev Mode/Vector sidecar\nHeart as request-triage (bench-only)\n(#59-#64, #13 — shipped)"]
    M8["M8 — Corpus & Telemetry Hardening\nhost attribution · exact decision counts\nfault injection · contract publish"]
    M9["M9 — Hands: OpenCode as Executor\nAgentRunner port · confined workspace\nPOST /opencode/runs · kind=opencode/ telemetry\nbounded Heart interventions"]
    M10["M10 — Service on the Mac Mini\nlaunchd service · make remote-deploy + rollback\nproduction profile · remote preflight"]
    M11["M11 — OpenCode Server & Tool Access\nsupervised opencode serve · HTTP runner\nskills · MCP · secrets · AGENTS.md\nbash denylist profile"]
    M12["M12 — Daily Autonomy Loop\ndaily session · work window · budget caps\nHeart-gated start · end-of-day handoff + compact"]
    M13["M13 — Heart Supervision (planned)\nprogress signals · interventions on\nin the Mac Mini profile"]
    NR["No inbound request surface\nPOST /requests · sessions · ToolRegistry\n(named, not planned)"]
    BL["Backlog — Experiments\nHeart as context curator / extractor\n(both REJECTed on the bench; triage has no adopted verdict)"]
    M0 --> M1
    M0 --> M2
    M2 --> M4
    M4 -->|"runs before M3, despite the number"| M3
    M2 --> M3
    M3 -.scope split off.-> M5
    M1 --> M6
    M1 -.unlocks, not required for.-> BL
    M6 --> M7
    M7 --> M8
    M8 --> M9
    M9 --> M10
    M10 --> M11
    M11 --> M12
    M12 --> M13
    M7 -.names, doesn't open.-> NR
```

M0 exit criterion: `uv run ansina` serves an authenticated REST API with health probes, structured logs, and a migrated SQLite database, green on CI for Linux and macOS-arm64, with zero model code.

M4 depends only on M2's auth model (it adds `GET /auth/me` and self-service tokens on top of the `Principal`/role machinery M2 ships — nothing from M1) and its exit criterion is operational, not a data model: `ansina-tui` can log in against a live daemon, show identity and sudo state, mint/revoke its own credentials, and reach every route via `api`, all without the daemon's own entry point (`ansina`) changing at all.

M5 (#48-#51, shipped) held two things M3's own planning explicitly declined to build alongside custom roles, OIDC, and TOTP: an unauthenticated password-login route for third-party web/API clients (`POST /auth/login`, #50, backed by #48's password policy and #49's login throttle), and CORS (#51) — the browser-side prerequisite without which none of #50's work is reachable from a browser at all. Its exit criterion is operational: a local, password-only user can exchange a password for a bounded-lifetime `api_token` via `POST /auth/login`, throttled per-username and per-IP, and a browser-hosted dashboard on an allowed origin can call that (and every other) route once `[security.cors]` names it — both off by default, so the daemon + `ansina-tui` deployment is unaffected unless explicitly opted in. **This is not a reversal of §2's WebUI refusal above.** §2 refuses *Ansina itself* shipping a WebUI, or any privileged side channel reaching internals the public REST API doesn't expose — the concern is a second, less-audited way in. A third-party dashboard built against M5's password-login route talks to the same public REST API `ansina-tui` already does, nothing more; it is the identical externally-facing-API-only shape, just written by someone other than this project.

M6 (#53-#56, #58, shipped) is M1's own build-measure-learn cycle, closed out: M1 shipped the `HeartRuntime` port, the MLX adapter, and the tick loop's plumbing, but nothing ever called `generate()` outside a unit test before this milestone. Its exit criterion is evidence, not a new route: a real model (`mlx-community/gemma-4-e2b-it-4bit`), chosen from a bench ladder and measured at 97.2% tick-decision accuracy with 0% parse-fallback (#53); the daemon's own live state feeding every tick with a circuit breaker so an unattended run fails safe (#54); a durable, readable trace of every tick's decision (`heart_journal`, `GET /heart/journal`, #55); a repeatable real-hardware bench driver so this evidence is reproducible rather than a one-off (`make remote-heart`, #58); and a multi-hour unattended soak with no unbounded RSS growth and no tick-duration or scheduling drift (#56). This milestone's actual deliverable was an evidence-based verdict on unparking Backlog #15 and on whether `escalate` is safe to wire to `BrainProvider.stream()` next, which M7 plans from — the verdict's substance lives in the issues/PRs that acted on it (#64 for the wiring), not in a standing findings document this repo carries forward. `[heart] enabled` stays `false` as the repository/CI default throughout; `docs/heart/mac-mini-m4.toml` (#56) is the documented, opt-in way to turn it on for the real deployment target.

M7 (#59-#64, #13, shipped) is the Heart/Brain contract's own closing act: M1 wired the `BrainProvider` port but left `escalate` calling nothing; M6 measured the tick loop's real behavior but never let it reach the Brain. Its exit criterion: `[heart.tick] escalate_to_brain` (default `false`) wires `escalate` to a real `BrainProvider.stream()` call (#64) once #60's own soak evidence (zero false `escalate`s over 960 real ticks) showed no dedup/cooldown rung was needed first; the Heart bench/soak corpus moved off a laptop's local disk onto a durable, versioned bucket (#59, `heart/eval/storage.py`'s `ReportStorage` port) with a self-discoverable schema contract (#63, `docs/ml/corpus-contract.md`, `_contract/corpus-schema-v1.json`); the daemon gained a flag-gated telemetry producer (#61, rotated RSS/tick/decision samples + a redacted log mirror, both off by default) and, under `ansina --dev`, a supervised Vector sidecar (#62) that ships those files to the same bucket — the producer/shipper/one-shot-publish split recorded in §3 above; and the first of the three parked Heart duties, request triage, got a port, a labelled fixture set, and a bench gate (#13, moved into M7 from `Backlog — Experiments` on 2026-10-05) — bench-only, wired into no route or the tick loop, its own real-hardware verdict still outstanding (pending a Mac Mini M4 run, to be posted as a comment on #13). `[heart] enabled`/`[heart.tick] escalate_to_brain`/`[telemetry] enabled`/`[dev] enabled` all stay `false` as the repository/CI default throughout.

M7's close-out named, but did not open, the surface #13's triage bench is waiting on: Ansina has no inbound-request path (no `POST /requests`, no session domain, no `ToolRegistry`). M9 resolved the question differently, by hosting an external executor behind a port rather than building a request domain, so that surface stays named and unplanned.

M8 (Corpus & Telemetry Hardening) closed the gaps analysis of the production corpus found after M7: host attribution in the bucket key layout, exact per-decision counts on the telemetry sample, a bench `suite` field, a sampler bug, a one-shot contract publish that had never executed, and the fault-injection schedules a future decision-policy study needs. Six independent fixes, none blocking another.

M9 (Hands: OpenCode as Executor) is Ansina's first inbound-execution surface: the `AgentRunner` port, a confined deny-by-default workspace, `POST /opencode/runs` and the intake kill switch, a telemetry stream that must exist before a run can be submitted, and the Heart's fixed set of bounded interventions behind `[heart.tick] opencode_interventions`. The Hands contract is in §3.

M10 (Service on the Mac Mini) takes Ansina out of the lab: a boot-surviving launchd LaunchDaemon (`deploy/launchd/`, `scripts/install-service.sh`), `make remote-deploy` (sync, restart, health check, automatic rollback), a production `ansina.toml` profile with its install doc and `make remote-preflight`, and a fix to the OpenCode preflight's effective-permission check, which had never run against a real v2 binary.

M11 (OpenCode Server & Tool Access) makes OpenCode usable for real work under Ansina's control: the supervised `opencode serve` and `OpencodeHttpRunner` replaced the one-shot CLI adapter (which could only reach OpenCode's own unowned background service), the event vocabulary was populated so tool-call and denial counts are real, and skills, MCP servers, named secrets and OpenCode's own AGENTS.md pass through to the workspace, with `bash` moving to allow plus a mandatory denylist floor.

M12 (Daily Autonomy Loop) makes Ansina start work by itself, within gates: a persisted daily session, an operator work window and prompt templates, daily budget caps, the Heart's gated start, and an end-of-day handoff and compaction that the next day's session forks. It amends M9's "the Heart never creates new work" as described in "The daily autonomy loop" (§3). Its exit criterion is behavior, not a new route: bench fixtures check the Heart answers `act` when the window is open and the executor idle. Compaction and the fork of a compacted session were verified only against scripted runners and mocked HTTP; a multi-day run on the Mac Mini, which needs a model provider, is what checks them on a real server. Everything it adds is off by default.

M13 (Heart Supervision, planned) adds deterministic progress signals (a stuck loop, a repeated tool failure, no diff produced, over a soft budget) to the Heart's view of OpenCode, extends the intervention policy with them, and turns `opencode_interventions` on in the Mac Mini profile. Model-chosen policies stay rejected: the Heart's output is still consumed only as act / don't act.

Tracking issues live in GitHub milestones `M0 — Skeleton`, `M1 — Heart & Brain`, `M2 — RBAC & Access Control`, `M3 — Custom Roles & Federated Identity`, `M4 — Ansina CLI/TUI`, `M5 — Password Login & Third-Party API Clients`, `M6 — Heartbeat: First Real Beat`, `M7 — Heartbeat: First Brain Call`, `M8 — Corpus & Telemetry Hardening`, `M9 — Hands: OpenCode as Executor`, `M10 — Service on the Mac Mini`, `M11 — OpenCode Server & Tool Access`, `M12 — Daily Autonomy Loop`, `M13 — Heart Supervision`, `Backlog — Experiments`.

---

## §5 Testing strategy

Three layers, mirroring the unit/E2E split familiar from Jest-based JS projects — `pytest` fixtures (`conftest.py`) are the direct analogue of Jest fixture files, with dependency-injected scoping rather than imports.

- **Unit tests** (`tests/unit/`) mirror `src/ansina/` 1:1. Every public function/method gets a direct test, not just incidental coverage through higher-level tests. Coverage is held at 100% (`[tool.coverage.report] fail_under = 100` in `pyproject.toml`) — dropping below it fails the build, not just the report; a handful of statements that are genuinely unreachable (e.g. a `mypy --strict`-mandated fallback `return`) are marked `# unreachable` and excluded rather than gamed with a hollow test.
- **E2E tests** (`tests/e2e/`) are black-box: they launch `python -m ansina` as a real subprocess against a temp config and temp SQLite file, and talk to it only over HTTP — never by importing app internals. This is the gate that answers "does a fresh build actually work," independent of whether the unit tests pass. M0 coverage: boot + readiness, health/version, auth enforcement (401 then 200), migration state, and clean shutdown. Each later milestone's issues extend this suite rather than growing a separate one. Run with `--no-cov` and deliberately excluded from the coverage threshold — instrumenting a subprocess would report a misleading near-zero number; the 100% figure is a `tests/unit` measure only. Issue #43's OIDC test is the first to need a *second* real server: `MockIdp` runs a genuine `ThreadingHTTPServer` on loopback serving discovery/JWKS/token endpoints, so the daemon subprocess actually dials out over a socket to complete a login — the black-box counterpart to `tests/conftest.py`'s `FakeOidcHttpClient`, which stands in for the same three endpoints inside the unit suite with no network at all.
- **Client tests** (`tui/tests/unit/`, issues #31–#34) mirror `tui/src/ansina_tui/` 1:1 at the same `fail_under = 100` bar, in their own CI job on both OS legs. Textual's `App.run_test()` pilot and Click's `CliRunner` (vendored inside Typer) make that bar reachable without gaming it; the HTTP transport is mocked at one seam (`session.build_client`, patched by `tests/conftest.py`'s `patch_transport` fixture), not per test. Two structural pins go beyond line coverage: `test_isolation.py` (no `ansina`/`ansina.*` module in `sys.modules` after a full CLI run — see the Control Surface section above) and `test_argv_safety.py` (no secret-bearing option anywhere in the Click command tree — a token or password can only arrive via `--with-token`/piped stdin/a no-echo prompt, never a flag `ps` could expose).

  **M6's heartbeat soak (issue #56) sits alongside this split, not inside it.** It is neither a `pytest`-collected test (no coverage obligation, no CI job — it needs real MLX on real Mac hardware, which neither CI leg provides) nor a correctness gate the way `tests/e2e/` is; it is a multi-hour operational measurement (RSS/duration/drift over real wall-clock time) that none of the three layers above is shaped to make. `scripts/heart-soak.sh` (the same committed-script-behind-one-`make`-target pattern `scripts/remote-heart.sh`/`heart-journal-smoke.sh` already established) drives it, and `docs/heart/soak.md` documents the procedure; what a given run found is called out in the PR that lands it, not in a standing findings document this repo carries forward.

  Accepted limit, recorded as a decision rather than an oversight: mocked transport only — **no CI job runs the binary against a live daemon** in M4. Nothing automated catches a daemon-side response-shape change breaking the client. If that bites in practice, the fix is a `tui-e2e` job reusing `tests/e2e/`'s existing subprocess harness against a real `python -m ansina`; flag it then, rather than pre-building it against a risk that hasn't materialized.

  **M7's telemetry producer and Dev Mode sidecar (issues #61, #62) split across this structure rather than sitting in one place.** `src/ansina/telemetry/` and `src/ansina/dev/` are ordinary `tests/unit/`-covered modules at the same 100% bar as everything else — the rotation/sampling/preflight/supervision *logic* is a correctness gate like any other, exercised with no real `vector` binary and no real bucket. What stays outside all three layers, the same way M6's soak does, is their real-world behavior: neither CI leg installs `vector` or holds live `[telemetry.s3]` credentials, so `make vector-validate` (`deploy/vector.toml` against the real binary) and `make dev-mode-smoke`/`make remote-dev-mode` (a real boot → spawn → upload → read-back-from-the-bucket loop) are operational checks run by hand — see `docs/dev-mode.md` — not `pytest`-collected tests, the same Mac-Mini-only treatment `heart-bench`/`heart-soak.sh` already get.

  **The OpenCode executor (`src/ansina/opencode/`, `api/routes/opencode_*.py`) adds a fourth layer in between the E2E suite and a hand-run check, rather than fitting cleanly into either.** Its modules are ordinary `tests/unit/`-covered code at the same 100% bar, exercised against a fake `AgentRunner` or `httpx.MockTransport` with no real `opencode` binary; the HTTP runner's shapes are pinned to real v2.1.4 captures in `tests/unit/opencode/fixtures/`. `tests/e2e/test_server.py` goes one step further: `tests/e2e/fixtures/fake_opencode.py`, an executable Python stub answering only `--version` and `serve` (a loopback HTTP + SSE server with the real one's basic auth and a `GET /api/config` derived from the rendered config), stands in for the binary neither CI leg installs, so the E2E suite gets a *real* subprocess spawn, a *real* preflight and permission check, and a *real* submit -> poll -> terminal-status round trip over HTTP. What stays outside even that: a real `opencode` binary's behavior and, for M12, the daily loop over real days (compaction and fork need a model provider). `make opencode-smoke`/`make remote-opencode` (submit a real run, verify the `kind=opencode/` line landed) and a multi-day `ansina --dev` run on the Mac Mini are hand-run operational checks, the same treatment `heart-bench`/`dev-mode-smoke` get.

CI (`.github/workflows/ci.yml`) runs three required jobs — `check` (daemon unit tests), `e2e` (daemon E2E), and `tui` (the client's own lint/format/typecheck/test) — on both OS legs (`ubuntu-24.04`, `macos-26`). `tui` carries no `needs:` on the other two, since `tui/` never imports `ansina` and has nothing to wait on.
