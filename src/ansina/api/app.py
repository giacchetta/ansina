"""`create_app()` — the FastAPI application factory. See issue #4.

Boots with zero business logic: health/readiness/version routes, request-id middleware,
an error spine that maps every failure (`AnsinaError`, HTTP errors, validation errors,
unhandled exceptions) to `application/problem+json`, and the SQLite connection +
migration lifecycle from issue #6. Every later endpoint plugs into this shape rather
than growing its own.

Issue #25 adds one more mandatory step at the end of assembly: `audit_route_coverage`
walks every registered route and refuses to build the app at all if any non-public one
lacks a `require(...)` authorization declaration — the same "fail loudly before uvicorn
binds a port" pattern `HeartUnavailableError`/`BrainUnavailableError` already use.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

import anyio.to_thread
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException

from ansina import __version__
from ansina.api.auth import BearerAuthMiddleware
from ansina.api.cors import add_cors_middleware
from ansina.api.exception_handlers import (
    ansina_error_handler,
    http_exception_handler,
    unhandled_exception_handler,
    validation_error_handler,
)
from ansina.api.middleware import RequestIdMiddleware
from ansina.api.readiness import Readiness
from ansina.api.route_audit import audit_route_coverage
from ansina.api.routes.groups import router as groups_router
from ansina.api.routes.health import router as health_router
from ansina.api.routes.heart import router as heart_router
from ansina.api.routes.heart_journal import router as heart_journal_router
from ansina.api.routes.login import router as login_router
from ansina.api.routes.me import router as me_router
from ansina.api.routes.oidc import router as oidc_router
from ansina.api.routes.openapi import router as openapi_router
from ansina.api.routes.opencode_intake import router as opencode_intake_router
from ansina.api.routes.opencode_runs import router as opencode_runs_router
from ansina.api.routes.permissions import router as permissions_router
from ansina.api.routes.role_assignments import router as role_assignments_router
from ansina.api.routes.role_mappings import router as role_mappings_router
from ansina.api.routes.roles import router as roles_router
from ansina.api.routes.sudo import router as sudo_router
from ansina.api.routes.users import router as users_router
from ansina.auth import (
    LoginThrottle,
    OidcLoginService,
    build_authenticators,
    build_oidc_login_service,
    build_sudo_service,
    ensure_bootstrap_admin,
    ensure_configured_admin,
    ensure_key_configured_if_needed,
    reconcile_builtin_roles,
    sync_resources,
    utc_now,
)
from ansina.brain import BrainProvider, build_brain_provider
from ansina.config import Settings, load_settings
from ansina.errors import AnsinaError
from ansina.heart import (
    HeartRuntime,
    TickController,
    TickLoopFactory,
    build_heart_runtime,
    build_tick_loop,
)
from ansina.logging import get_logger
from ansina.opencode import (
    DayCloser,
    DayCloserFactory,
    OpencodeRunRepository,
    OpencodeRunService,
    OpencodeRunServiceFactory,
    OpencodeServer,
    OpencodeServerFactory,
    build_day_closer,
    build_opencode_run_service,
    build_opencode_server,
)
from ansina.storage import Database, run_migrations
from ansina.telemetry.sampler import (
    TelemetrySamplerFactory,
    TelemetrySamplerLifecycle,
    build_telemetry_sampler,
)

logger = get_logger(__name__)


def create_app(
    settings: Settings | None = None,
    *,
    heart_factory: Callable[[Settings], HeartRuntime] = build_heart_runtime,
    tick_loop_factory: TickLoopFactory = build_tick_loop,
    brain_factory: Callable[[Settings], BrainProvider] = build_brain_provider,
    oidc_factory: Callable[
        [Database, Settings], OidcLoginService | None
    ] = build_oidc_login_service,
    telemetry_factory: TelemetrySamplerFactory = build_telemetry_sampler,
    opencode_factory: OpencodeRunServiceFactory = build_opencode_run_service,
    opencode_server_factory: OpencodeServerFactory = build_opencode_server,
    day_closer_factory: DayCloserFactory = build_day_closer,
) -> FastAPI:
    """Build the FastAPI application. Loads `Settings` via `load_settings()` when none
    is given — tests and `python -m ansina` both pass an already-loaded one instead, so
    config is loaded exactly once per process.

    `heart_factory` defaults to `ansina.heart.build_heart_runtime`; tests inject a fake
    so the unit suite never needs a real model or MLX installed. When
    `settings.heart.enabled` is `False` (the default), it's never called at all — no
    probe runs, and `app.state.heart` is `None`. `tick_loop_factory` (default
    `ansina.heart.build_tick_loop`, issue #11, widened to `TickLoopFactory`'s
    `(settings, heart, *, db, readiness)` shape by issue #54's daemon-state snapshot
    source) follows the same shape, gated by both `heart.enabled` and
    `heart.tick.enabled` — `app.state.tick_loop` is `None` unless both are true.
    `brain_factory` (default `ansina.brain.build_brain_provider`, issue
    #12) follows the same shape again, gated by `brain.enabled` alone — the Brain has
    no dependency on the Heart being enabled. Built *before* `tick_loop_factory` is
    called (reordered for issue #64) so it can be passed straight through: when
    `[heart.tick] escalate_to_brain` is `True`, `build_tick_loop` composes a
    `BrainEscalationHandler` that calls `BrainProvider.stream()` on an `escalate`
    decision; when it's `False` (the default), `escalate` stays exactly as
    log-only/journal-only as it always has been.
    `oidc_factory` (default `ansina.auth.build_oidc_login_service`, issue #43) takes
    `(db, settings)` rather than `heart_factory`/`brain_factory`'s bare `(settings,)` —
    unlike either, it needs a repository handle at construction time, not just at
    first use — and, unlike both, is never gated by an external `if .enabled:` here:
    `build_oidc_login_service` already returns `None` internally, so tests can inject
    a factory that swaps in a fake `OidcHttpClient` without duplicating that check.
    `telemetry_factory` (default `ansina.telemetry.sampler.build_telemetry_sampler`,
    issue #61) is gated by `telemetry.enabled` alone, independently of
    `heart.enabled`/`heart.tick.enabled` — an operator may want RSS/uptime telemetry
    on a daemon with the Heart disabled, so `tick_loop` (possibly `None`) is passed
    straight through rather than this factory being skipped whenever the Heart is
    off. `app.state.telemetry` is `None` when `telemetry.enabled` is `False` (the
    default) — the same "`None` when off" shape `heart`/`brain`/`oidc` already use.
    `opencode_factory` (default `ansina.opencode.service.build_opencode_run_service`,
    issue #77) is gated by `opencode.enabled` alone, independently of `heart`/
    `tick_loop`/`telemetry` below — built with `db=db`, the same "needs a repository
    handle at construction time" shape `oidc_factory` already has, rather than
    `heart_factory`/`brain_factory`'s bare `(settings,)`. `None`-when-off is
    enforced twice: here by the `if resolved_settings.opencode.enabled:` gate, and
    again inside `build_opencode_run_service` itself when its own upstream
    preflight/telemetry factories return `None` — `app.state.opencode` is `None`
    either way. Built *before* `tick_loop_factory` is called (reordered for issue
    #78, the same move issue #64 made for `brain`) so it can be passed straight
    through: when `opencode` is not `None`, `build_tick_loop` registers an
    observe-only `OpencodeStateSource` (issue #78) alongside its existing
    `DaemonStateSource`/`RecentJournalSource`.
    `opencode_server_factory` (default `ansina.opencode.server.build_opencode_server`,
    issue #88) builds the supervised `opencode serve`; it is only called when
    `opencode` above is not `None` (so a failed preflight starts no server either),
    and `app.state.opencode_server` is `None` otherwise. Unlike every factory above
    it spawns nothing at build time — the lifespan starts it.
    `day_closer_factory` (default `ansina.opencode.end_of_day.build_day_closer`, issue
    #101) builds the end-of-day handoff and compaction; it is only called when
    `opencode` above is not `None`, returns `None` unless `[opencode.agenda] enabled`,
    and is independent of the Heart. The lifespan starts it after the server.
    """
    resolved_settings = settings if settings is not None else load_settings()
    readiness = Readiness()
    db = Database(resolved_settings.database.path)
    # Issue #26: no boot-time failure mode of its own (unlike heart/brain below) —
    # built unconditionally, always available at `app.state.sudo` for both
    # `BearerAuthMiddleware` (grant resolution) and `routes/sudo.py` (issuance).
    sudo = build_sudo_service(db, resolved_settings)
    # Issue #50: same "no boot-time failure mode, built unconditionally" shape as
    # `sudo` above — always available at `app.state.login_throttle` for
    # `routes/login.py`. No `build_*` factory (see `LoginThrottle`'s own docstring):
    # there's nothing to assemble beyond `db` + settings.
    login_throttle = LoginThrottle(db, resolved_settings.security.login)
    # Issue #28: built here, not left to `BearerAuthMiddleware`'s own default, since
    # the chain now needs `resolved_settings` (the coalesced `last_used_at` write's
    # resolution) — the same "construct once, pass in" shape `sudo` above already
    # uses.
    authenticators = build_authenticators(db, resolved_settings)
    # Issue #43: `None` when `[security.oidc] enabled = false` (the default) — the
    # same "`None` when off" shape `heart`/`brain` below use. Unlike either of those,
    # building this performs no network call at all (not even a capability probe), so
    # there's nothing to fail loudly about at assembly time — an unreachable or
    # misconfigured IdP only ever fails an individual login attempt, never boot.
    oidc = oidc_factory(db, resolved_settings)

    # Built here, not inside `lifespan`, so a `HeartUnavailableError` (issue #10) is
    # raised while the app is still being assembled — before uvicorn ever binds a
    # port — the same "fail loudly at boot" shape a `ConfigError` already has.
    heart: HeartRuntime | None = None
    if resolved_settings.heart.enabled:
        heart = heart_factory(resolved_settings)

    # Same "fail loudly before uvicorn binds a port" shape as `heart` above —
    # `BrainUnavailableError` (issue #12) surfaces here, not on the first `stream()`
    # call. Independent of `heart.enabled`: the Brain has no dependency on the Heart.
    # Built *before* `tick_loop` (reordered for issue #64) so it can be passed
    # straight through to `tick_loop_factory` below.
    brain: BrainProvider | None = None
    if resolved_settings.brain.enabled:
        brain = brain_factory(resolved_settings)

    # Issue #77: independent of `heart`/`tick_loop`/`telemetry` below — built here,
    # the same "assemble up front" shape, though like `telemetry` this never raises
    # at construction time: `build_opencode_run_service` delegates to
    # `build_opencode_service`'s own preflight, which resolves to `None` (a logged
    # skip) on any failed check rather than a boot-time `ConfigError`. Gated on
    # `resolved_settings.opencode.enabled` alone, not re-checked against
    # `telemetry.enabled` here — `Settings._refuse_unobserved_executor` already
    # refuses to construct a `Settings` tree where `opencode.enabled` is `True` and
    # `telemetry.enabled` is `False`, so this gate can never admit an unobserved
    # executor. Built *before* `tick_loop` (reordered for issue #78, the same move
    # #64 made for `brain`) so it can be passed straight through: when `opencode` is
    # not `None`, `build_tick_loop` registers an observe-only `OpencodeStateSource`
    # alongside `DaemonStateSource`/`RecentJournalSource`.
    opencode: OpencodeRunService | None = None
    if resolved_settings.opencode.enabled:
        opencode = opencode_factory(resolved_settings, db=db)

    # Issue #88: the supervised `opencode serve`. Only built when the run service
    # itself is — a failed preflight (no binary, a looser-than-configured effective
    # config) means no server either. Spawns nothing here; the lifespan starts it.
    opencode_server: OpencodeServer | None = None
    if opencode is not None:
        opencode_server = opencode_server_factory(
            resolved_settings, db=db, on_refused=opencode.pause_intake
        )

    # Issue #101: Ansina's own end-of-day step, not a Heart duty, so it needs only the
    # run service. Spawns nothing here; the lifespan starts it.
    day_closer: DayCloser | None = None
    if opencode is not None:
        day_closer = day_closer_factory(resolved_settings, db=db, target=opencode)

    tick_loop: TickController | None = None
    if heart is not None and resolved_settings.heart.tick.enabled:
        tick_loop = tick_loop_factory(
            resolved_settings,
            heart,
            db=db,
            readiness=readiness,
            brain=brain,
            opencode=opencode,
        )

    # Issue #61: independent of `heart.enabled` — see `create_app`'s own docstring
    # above. Built here (never inside `lifespan`), the same "assemble up front"
    # shape `heart`/`tick_loop`/`brain` already use, though unlike those three this
    # never raises at construction time (see `build_telemetry_sampler`'s own
    # docstring) — a bad `spool_dir` only ever fails an individual sample write.
    telemetry: TelemetrySamplerLifecycle | None = None
    if resolved_settings.telemetry.enabled:
        telemetry = telemetry_factory(resolved_settings, tick=tick_loop)

    if not resolved_settings.security.enabled:
        logger.warning(
            "ansina starting with security.enabled = false — every route except "
            "/healthz and /readyz is reachable with no authentication"
        )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        logger.info("ansina starting up")
        db.connect()
        run_migrations(db)
        # Issue #41: refuses to boot (`EncryptionKeyMissingError`, the same "fail
        # loudly before uvicorn binds a port" pattern `HeartUnavailableError` uses,
        # just run here instead since it needs the database open first) if any `totp`
        # credential row already exists with no `[security.encryption] key`
        # configured to decrypt it — e.g. an operator removed the key while TOTP
        # enrollments were still live. Must run after `run_migrations` (it queries
        # `credentials`) and can run before every other RBAC step below, since it
        # depends on none of them.
        ensure_key_configured_if_needed(db, resolved_settings)
        # RBAC identity/permission foundation (issue #24, catalog source replaced by
        # #25): catalog the resources the route-coverage audit already extracted below,
        # reconcile the builtin roles' grants against that catalog, then provision the
        # bootstrap Admin identity and (issue #28) the configured admin — in that
        # order, since a role can't be granted a resource that isn't catalogued yet,
        # and neither identity can be assigned the "admin" role before it exists. No
        # dedicated `/readyz` check: `database` already covers the only failure mode
        # this could have, the same reasoning already recorded for why the Brain has
        # none.
        sync_resources(db, _app.state.resource_specs)
        reconcile_builtin_roles(db)
        ensure_bootstrap_admin(db, resolved_settings)
        # Issue #28: a second, independent identity — see `auth.bootstrap`'s module
        # docstring for why order between the two no longer matters functionally;
        # this runs second only to keep the narrative order (the identity that
        # always exists, then the one that's opt-in).
        ensure_configured_admin(db, resolved_settings)
        readiness.register("database", db.is_healthy)
        if heart is not None:
            heart.load()
            readiness.register("heart", heart.is_healthy)
            if tick_loop is not None:
                await tick_loop.start()
                readiness.register("heart_tick", tick_loop.is_healthy)
        # No `/readyz` check for the Brain: unlike `Database.is_healthy`/`HeartRuntime.
        # is_healthy` (both a cheap local check), the only meaningful liveness signal
        # for a remote provider is a real network round-trip, and paying for one on
        # every `/readyz` poll is the wrong trade. `brain is not None` already tells an
        # operator whether it's configured; issue #12 doesn't ask for more than that.
        # Issue #61: started last, after the heart/tick-loop block — it only ever
        # *observes* `tick_loop`'s state, so there's no reason to start it before
        # there's anything meaningful to observe. No `/readyz` check either, the same
        # "not asked for, not worth it" reasoning as the Brain's own omission above.
        if telemetry is not None:
            await telemetry.start()
        # Issue #77: crash recovery before the service accepts any submission — any
        # row left `queued`/`running` from a previous process (a crash, a kill -9,
        # never reaching a terminal status) is swept to `failed` *before*
        # `readiness.register` below ever makes this service visible as ready, so
        # `count_active()` can never be poisoned by one stale row surviving a
        # restart. Must run after `run_migrations` (it needs the table to exist).
        if opencode is not None:
            await anyio.to_thread.run_sync(
                OpencodeRunRepository(db).sweep_stale_on_boot, utc_now()
            )
            readiness.register("opencode", opencode.is_healthy)
        # Issue #88: after the stale-run sweep, so a daemon that is up but whose
        # server could not start (occupied port, crash loop) is visibly not-ready on
        # `opencode_server` rather than silently degraded. `start()` never raises; a
        # failed first launch is retried by its own monitor.
        if opencode_server is not None:
            await opencode_server.start()
            readiness.register("opencode_server", opencode_server.is_healthy)
        # Issue #101: after the server, since its handoff run and compaction talk to
        # it. A day left open by a daemon that was down at `work_end` is closed on
        # the first pass. No `/readyz` check: its failures are per-day, journaled on
        # the session row, and never affect daemon health.
        if day_closer is not None:
            await day_closer.start()
        readiness.register("startup", lambda: True)
        try:
            yield
        finally:
            logger.info("ansina shutting down")
            # Stopped first (LIFO: last started, first stopped) — the same "stop the
            # observer before the thing it observes" reasoning already governing
            # `brain.aclose()`'s position relative to `heart.unload()` below.
            if telemetry is not None:
                await telemetry.stop()
            if tick_loop is not None:
                await tick_loop.stop()
            # Issue #101: before the run service stops, so a handoff in flight is
            # abandoned (its session stays `active` and the next boot closes it)
            # rather than recorded as a failed day.
            if day_closer is not None:
                await day_closer.stop()
            if heart is not None:
                heart.unload()
            if brain is not None:
                await brain.aclose()
            # Issue #77: cancels every in-flight run and waits (bounded by
            # `[opencode] shutdown_timeout_seconds`) for each one to wind down.
            # Issue #107: this now comes BEFORE the server stops — a cancelled
            # HTTP run interrupts its session on the server, which must still be
            # up to receive it. It still needs a live `db` to record each
            # cancelled run's final status, so it stays ahead of `db.close()`.
            if opencode is not None:
                await opencode.stop()
            # Issue #88/#107: then the server — terminate, bounded wait, kill, plus
            # its descendants, so "no orphan opencode process survives a clean
            # daemon exit" holds for its tool processes too.
            if opencode_server is not None:
                await opencode_server.stop()
            db.close()

    app = FastAPI(
        title="Ansina",
        version=__version__,
        lifespan=lifespan,
        # FastAPI's default `/openapi.json`/`/docs`/`/redoc`/`/docs/oauth2-redirect`
        # are plain Starlette routes that can't carry a `require(...)` dependency, so
        # the route-coverage audit below could never see them — and `/docs`/`/redoc`
        # are non-functional with auth enabled regardless (no `fastapi.security`
        # scheme is declared for Swagger UI's "Authorize" button, since auth here is
        # middleware-level). `routes/openapi.py` serves `/openapi.json` as a real,
        # gated `APIRoute` instead; nothing re-serves the HTML viewers.
        openapi_url=None,
        docs_url=None,
        redoc_url=None,
    )
    app.state.settings = resolved_settings
    app.state.readiness = readiness
    app.state.db = db
    app.state.heart = heart
    app.state.tick_loop = tick_loop
    app.state.brain = brain
    app.state.sudo = sudo
    app.state.login_throttle = login_throttle
    app.state.oidc = oidc
    app.state.telemetry = telemetry
    app.state.opencode = opencode
    app.state.opencode_server = opencode_server

    # `add_middleware` inserts at the front of the stack, so registration order is
    # reversed at request time: the last one added runs outermost. BearerAuthMiddleware
    # goes first (innermost) and RequestIdMiddleware second (outermost of the two) so a
    # rejected request still gets a request id bound in context — a 401's
    # `problem+json` body carries a real `request_id`, the response still echoes
    # `X-Request-ID`, and the "request completed" access-log line still fires for it.
    #
    # Issue #51 adds a third, registered last so it runs outermost of all three:
    # CORSMiddleware (`api/cors.py`, a no-op — nothing added — when
    # `[security.cors] enabled = false`, the default). A CORS preflight `OPTIONS`
    # carries no `Authorization` header by definition, so any inner ordering would let
    # BearerAuthMiddleware 401 it — the browser would surface that as an opaque,
    # undiagnosable CORS failure rather than a real 401. The one cost of running
    # outermost: a preflight short-circuits above RequestIdMiddleware too, so it gets
    # no echoed `X-Request-ID` and no "request completed" access-log line — a
    # deliberate consequence, not a defect, since every *real* request (the
    # browser's actual GET/POST/etc. that follows a preflight) still flows through
    # both.
    app.add_middleware(
        BearerAuthMiddleware,
        enabled=resolved_settings.security.enabled,
        db=db,
        authenticators=authenticators,
        sudo=sudo,
    )
    app.add_middleware(RequestIdMiddleware)
    add_cors_middleware(app, resolved_settings)

    app.add_exception_handler(AnsinaError, ansina_error_handler)
    app.add_exception_handler(StarletteHTTPException, http_exception_handler)
    app.add_exception_handler(RequestValidationError, validation_error_handler)
    app.add_exception_handler(Exception, unhandled_exception_handler)

    app.include_router(health_router)
    app.include_router(heart_router)
    app.include_router(heart_journal_router)
    app.include_router(opencode_runs_router)
    app.include_router(opencode_intake_router)
    app.include_router(openapi_router)
    app.include_router(oidc_router)
    app.include_router(login_router)
    app.include_router(sudo_router)
    app.include_router(users_router)
    app.include_router(groups_router)
    app.include_router(role_assignments_router)
    app.include_router(roles_router)
    app.include_router(role_mappings_router)
    app.include_router(permissions_router)
    app.include_router(me_router)

    # Issue #25: refuses to boot (`RouteCoverageError`, before uvicorn ever binds a
    # port — same "fail loudly" shape as `HeartUnavailableError`) if any non-public
    # route above lacks a `require(...)` declaration. The surviving declarations are
    # also the `resources` catalog's entire source (see `lifespan`'s `sync_resources`
    # call), replacing issue #24's hand-written `BOOTSTRAP_RESOURCES` seed.
    app.state.resource_specs = audit_route_coverage(app)

    return app
