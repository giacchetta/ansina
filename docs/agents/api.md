# API surface (`src/ansina/api/`)

Current state only. Route-by-route reference is `GET /openapi.json`; this file records structure and invariants.

## Structure
- `app.py`: `create_app()` FastAPI factory. Passes `openapi_url=None, docs_url=None, redoc_url=None` (default docs routes can't carry `require(...)`). Lifespan owns DB/migrations/seeding/service start-stop (see AGENTS.md Layer 3 for order).
- `middleware.py`: `RequestIdMiddleware`, assigns/echoes request id and feeds the logging correlation-id contextvar.
- `auth.py`: `BearerAuthMiddleware`, deny-by-default. Walks the `Authenticator` chain (`auth.authenticator.build_authenticators(db, settings)`), puts a `Principal` on `request.state.principal`. Blocking DB work is offloaded with `anyio.to_thread.run_sync`. `X-Sudo-Token` is checked against `app.state.sudo`; a live match elevates via `Principal.with_sudo()`. A bad or absent grant never causes a 401 by itself, it just fails to elevate.
- `PUBLIC_PATHS` (no token needed): `/healthz`, `/readyz`, `/auth/oidc/login`, `/auth/oidc/callback`, `/auth/login`. Anything else needs a bearer token.
- `security.enabled = False` is the only way to disable enforcement. `config.settings` refuses a non-loopback bind when it is off.
- `authorization.py`: `require(resource, *, sensitive=False)` dependency declared by every non-public route. The verb comes from `request.method`. Denial: `ForbiddenError` (403 `CODE_FORBIDDEN`) or `SudoRequiredError` (403 `CODE_SUDO_REQUIRED`). Every decision is audit-logged. 401 (`CODE_UNAUTHORIZED`) is only for no/invalid identity.
- `route_audit.py`: `audit_route_coverage(app)` runs at `create_app()` time. `RouteCoverageError` aborts boot if a non-public route lacks exactly one `require(...)`. Its surviving declarations are the **only** source of the `resources` catalog (name, description, served-verb set from `route.methods`, ignoring non-`Verb` methods like `OPTIONS`).
- `problems.py` + `exception_handlers.py`: every error maps to RFC 9457 `application/problem+json`. `_STATUS_BY_ERROR_TYPE` maps domain errors to statuses (e.g. lockouts/throttles 429 with `Retry-After`, `OpencodeBusyError` 429, `OpencodeIntakePausedError` 409).
- `readiness.py`: named-check registry behind `GET /readyz`; subsystems register their own checks.
- `identity.py`: `current_principal(request)` and `no_identity_response()` shared helpers.
- `tokens.py`: `issue_token()/list_tokens()/revoke_token()` plus request/response models, shared by `users.py` and `me.py`. `issue_token(..., ttl_seconds=, clock=)` mints short-lived tokens (OIDC and password login use it); `ttl_seconds <= 0` raises `ValueError`. Both issue/revoke call `assert_not_bootstrap_identity`.
- `cors.py`: `add_cors_middleware(app, settings)`, only when `[security.cors] enabled`. Methods derive from `auth.models.Verb` plus `OPTIONS`; `allow_credentials` always False; exposes `X-Request-ID` and `Retry-After`. CORS is the outermost middleware so preflights (no `Authorization`) are never 401'd.

## Routes (module -> resource)
| Module | Routes | Resource(s) |
|---|---|---|
| `health.py` | `/healthz`, `/readyz` (public), `GET /version` | `system.version` |
| `openapi.py` | `GET /openapi.json` | `system.openapi` |
| `heart.py` | `GET /heart/tick`, `POST /heart/tick/{pause,resume}` | `heart.tick` (503 `CODE_HEART_DISABLED` after authz when no tick loop) |
| `heart_journal.py` | `GET /heart/journal` (`limit`/`since`, newest first, `has_more`) | `heart.journal` (no 503 branch; serves history when Heart is off) |
| `opencode_runs.py` | `POST/GET /opencode/runs`, `GET /opencode/runs/{id}`, `POST .../cancel` | `opencode.runs` (POST/cancel sensitive; 503 `CODE_OPENCODE_DISABLED`) |
| `opencode_intake.py` | `GET /opencode/status`, `POST /opencode/intake/{pause,resume}` | `opencode.intake` (POSTs sensitive) |
| `sudo.py` | `POST/DELETE /auth/sudo`, `DELETE /auth/sudo/grants` | `auth.sudo`, `auth.sudo.grants` (sensitive) |
| `users.py` | `/auth/users[/{id}]`, password, tokens, `DELETE /auth/users/{id}/totp` | `auth.users` (GET non-sensitive, mutations sensitive) |
| `groups.py` | `/auth/groups[/{id}]`, members | `auth.groups` |
| `role_assignments.py` | attach/detach role on user/group | `auth.role_assignments` (always sensitive) |
| `roles.py` | `GET/POST/PATCH/DELETE /auth/roles` | `auth.roles` (builtin roles read-only) |
| `permissions.py` | `GET /auth/permissions` | catalog with served verbs, `PolicyClass`, `grantable` |
| `role_mappings.py` | `GET/POST/DELETE /auth/role-mappings` | `auth.role_mappings` |
| `oidc.py` | `POST /auth/oidc/login`, `GET /auth/oidc/callback` | public, no `require`, 503 `ansina.auth.oidc_disabled` when off |
| `login.py` | `POST /auth/login` | public, throttled |
| `me.py` | `/auth/me`, `/auth/me/tokens`, `/auth/me/totp`, `/auth/me/password` | `me.profile`, `me.tokens`, `me.totp`, `me.password` |

## Invariants
- A route that is not in `PUBLIC_PATHS` must declare exactly one `require(...)`. Resource names are stable dotted names, never URL paths.
- `sensitive` is a per-`require()` flag, set per route (not by name pattern). `auth.*` mutations are sensitive; `GET`s are not. `me.*` is never sensitive except `DELETE /auth/me/totp`.
- Disabled-feature 503s (`heart`, `opencode`, `oidc`) are returned only **after** authorization passes, so a caller without a grant never learns whether a feature is enabled.
- User delete is a one-way tombstone (`UserRepository.soft_delete`), never a row removal. Last active Admin can't be removed (`assert_admin_remains`).
- `POST /auth/users/{id}/tokens` mints a user's *first* api token only (409 after). Beyond that users self-mint via `/auth/me/tokens`. The bootstrap identity holds exactly one token ever (403 `ansina.auth.bootstrap_identity` on mint/revoke).
- `POST /auth/login`: one `problem_response` call site yields the single 401 body for every failure mode, and every failure path runs a real argon2 verify (`dummy_password_hash` when there is no credential) so timing can't enumerate usernames. Strict order: `LoginThrottle.check` -> user lookup -> refusals -> verify -> `record_success/failure`. The bootstrap identity is refused explicitly ahead of `issue_token`.
- OIDC routes validate callback query params first (400 `ansina.auth.oidc_callback_failed`), then call `OidcLoginService`; the route mints the token, never the service (avoids an `ansina.auth` -> `ansina.api` import cycle; `ansina.auth` never imports `ansina.api`).
- Every password-setting path calls `auth.password_policy.assert_password_acceptable` first (400 `ansina.auth.weak_password`).
- Opencode run routes: oversized prompt / bad `session_id`/`continue_last`/`fork` combos are rendered as the shared 400 `ansina.request.invalid` at the route. `POST /opencode/runs/{id}/cancel` 404s for an unknown or already-terminal run.
- `me.totp` enroll refuses 409 if already enrolled and 503 `ansina.auth.encryption_key_missing` without `[security.encryption] key`; returns the secret/otpauth URI once.
- Roles: `PATCH`/`DELETE` refuse `builtin=1` (409 `BuiltinRoleError`); `DELETE` refuses a role still assigned (`RoleInUseError`). Grant sets run `assert_grants_grantable` then `assert_may_grant_permissions`.
