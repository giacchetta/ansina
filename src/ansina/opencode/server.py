"""`OpencodeServer` — Ansina supervises its own `opencode serve`. See issue #88.

Why this exists: without it, `opencode run` auto-spawns a shared `opencode serve
--service` that reads `OPENCODE_CONFIG_CONTENT` once, at spawn, and serves that
config forever — a settings change silently never takes effect, and OpenCode's own
service CLI can't see an auto-started instance to stop it. Here the daemon owns the
server's whole lifecycle instead: it is spawned at boot with the same allow-list
environment and rendered config the CLI runner uses (`build_opencode_env`,
`isolate_home`, `cwd=workspace_dir`), restarted if it dies, and stopped
(terminate -> bounded wait -> kill) at shutdown — so restarting Ansina is what makes
a changed permission setting effective.

Built on `ansina.dev.sidecar.SupervisedProcess` (the Vector pattern: spawn, liveness
delay, terminate->kill stop), which this module adds three things to:

- a **pre-spawn free-port check** — the port is fixed (`[opencode] server_port`), so
  an occupied one is an orphan or a stranger and is refused with a specific error
  (`OpencodeServerPortInUseError`, logged), never silently reused;
- a **readiness wait** — a spawn only counts once the child answers an authenticated
  `GET /api/info` with 200 within `[opencode] server_startup_timeout_seconds`. (A bare
  TCP accept is not enough: measured against a real v2.1.4 binary it precedes the API
  answering by ~80ms, and it would not prove the credential below was accepted.);
- a **monitor task** that restarts a dead server, with exponential backoff while it
  keeps failing so a crash loop or a port that stays occupied cannot spam the log.

Loopback only: the hostname is hardcoded to `127.0.0.1`, deliberately not a setting.

The server's `/api/*` routes are behind HTTP basic auth (username `opencode`). Left to
itself the server invents a password per start and **prints it to stdout** — which here
is the daemon's own stdout (launchd's log file). So Ansina generates the password
itself (`secrets.token_urlsafe`, once per daemon process, held only in memory), hands
it to the child as `OPENCODE_SERVER_PASSWORD` (which stops the server printing one), and
never puts it in argv, a log line, or the CLI runner's environment.

Like the Vector sidecar, a failure here never takes the daemon down (the CLI runner
does not depend on the server): the failure is logged and `/readyz`'s
`opencode_server` check stays `false`, which is the operator-visible signal. The
`AgentRunner` the CLI path uses is untouched by this module.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import http.client
import secrets
import shutil
import socket
import time
from collections.abc import Awaitable, Callable
from functools import cache
from pathlib import Path
from typing import Protocol

import anyio.to_thread

from ansina.config.settings import Settings
from ansina.dev.sidecar import SupervisedProcess
from ansina.errors import OpencodeServerPortInUseError
from ansina.logging import get_logger
from ansina.opencode.env import build_opencode_env
from ansina.process.handles import Spawner, spawn_subprocess

logger = get_logger(__name__)

LOOPBACK_HOST = "127.0.0.1"
SERVER_USERNAME = "opencode"
ENV_SERVER_PASSWORD = "OPENCODE_SERVER_PASSWORD"
_READY_PATH = "/api/info"

_LOG_LABEL = "opencode server"
# How often the monitor checks that the child is still alive.
_MONITOR_INTERVAL_SECONDS = 1.0
# How often a freshly spawned child is probed for readiness.
_READY_POLL_INTERVAL_SECONDS = 0.2
# `SupervisedProcess`'s own post-spawn "did it die immediately" check; the readiness
# wait below is the real gate, so this only needs to be long enough to catch an
# instant exit (e.g. a bad flag) before the first probe.
_LIVENESS_DELAY_SECONDS = 0.5
# Restart backoff while consecutive restarts keep failing: 1s, 2s, 4s ... capped.
_RESTART_BACKOFF_INITIAL_SECONDS = 1.0
_RESTART_BACKOFF_MAX_SECONDS = 30.0
_PROBE_TIMEOUT_SECONDS = 0.5


@cache
def process_password() -> str:
    """The one server password of this daemon process, generated on first use and
    held only in memory (`secrets.token_urlsafe`) — never logged, never in argv.

    `build_opencode_server` hands it to the child as `OPENCODE_SERVER_PASSWORD`, and
    `OpencodeHttpRunner` reads it here to authenticate. A function rather than an
    attribute on `OpencodeServer`, so there is no public password attribute and the
    runner and server need no wiring between them in `create_app`.
    """
    return secrets.token_urlsafe(32)


PortProbe = Callable[[int], bool]
ReadyProbe = Callable[[int, str], bool]
Sleep = Callable[[float], Awaitable[None]]
Clock = Callable[[], float]


def accepts_connections(port: int) -> bool:
    """`True` when something on loopback accepts a TCP connection at `port`."""
    try:
        with socket.create_connection(
            (LOOPBACK_HOST, port), timeout=_PROBE_TIMEOUT_SECONDS
        ):
            return True
    except OSError:
        return False


def api_is_ready(port: int, password: str) -> bool:
    """`True` when the server's API answers an authenticated `GET /api/info` with
    200 — i.e. it is up *and* accepted the password Ansina gave it.
    """
    token = base64.b64encode(f"{SERVER_USERNAME}:{password}".encode()).decode()
    connection = http.client.HTTPConnection(
        LOOPBACK_HOST, port, timeout=_PROBE_TIMEOUT_SECONDS
    )
    try:
        connection.request(
            "GET", _READY_PATH, headers={"Authorization": f"Basic {token}"}
        )
        return connection.getresponse().status == 200
    except OSError, http.client.HTTPException:
        return False
    finally:
        connection.close()


def port_is_free(port: int) -> bool:
    """`True` when nothing is listening on loopback at `port` and it can be bound.

    Two independent probes, because neither alone is enough: a connect catches any
    live listener (including one bound to the wildcard address, which a BSD-style
    `SO_REUSEADDR` bind to `127.0.0.1` would not notice); a bind catches a socket
    that holds the port without accepting. `SO_REUSEADDR` on the bind keeps a
    `TIME_WAIT` left by our own just-stopped server from reading as "occupied".
    """
    if accepts_connections(port):
        return False
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind((LOOPBACK_HOST, port))
        except OSError:
            return False
    return True


def _restart_backoff(consecutive_restarts: int) -> float:
    """Delay before restart number `consecutive_restarts` (0 = the first one:
    no delay, since a one-off crash should recover immediately).
    """
    if consecutive_restarts == 0:
        return 0.0
    return min(
        _RESTART_BACKOFF_MAX_SECONDS,
        _RESTART_BACKOFF_INITIAL_SECONDS * 2.0 ** (consecutive_restarts - 1),
    )


class OpencodeServer:
    """Lifecycle owner of the one supervised `opencode serve`: `start()`/`stop()`/
    `is_healthy()`, the same shape `OpencodeRunService`/`TickLoop` have.
    """

    def __init__(
        self,
        *,
        process: SupervisedProcess,
        port: int,
        password: str,
        startup_timeout_seconds: float,
        port_is_free: PortProbe = port_is_free,
        api_is_ready: ReadyProbe = api_is_ready,
        sleep: Sleep = asyncio.sleep,
        clock: Clock = time.monotonic,
    ) -> None:
        self._process = process
        self._port = port
        self._password = password
        self._startup_timeout_seconds = startup_timeout_seconds
        self._port_is_free = port_is_free
        self._api_is_ready = api_is_ready
        self._sleep = sleep
        self._clock = clock
        self._ready = False
        self._monitor: asyncio.Task[None] | None = None

    @property
    def port(self) -> int:
        return self._port

    def is_healthy(self) -> bool:
        """`/readyz`'s `opencode_server` check: spawned, its API answered, and the
        child has not died since.
        """
        return self._ready and self._process.is_alive()

    async def start(self) -> None:
        """One bounded launch attempt (bounded by `server_startup_timeout_seconds`),
        then the monitor takes over — a failed first attempt is retried by it, so
        this never raises and never leaves the daemon without a supervisor.
        Idempotent.
        """
        if self._monitor is not None:
            return
        await self._launch()
        self._monitor = asyncio.create_task(
            self._supervise(), name="opencode-server-monitor"
        )

    async def stop(self) -> None:
        """Stops the monitor first (so it cannot restart what is being stopped),
        then terminates -> waits -> kills the child. Idempotent.
        """
        monitor, self._monitor = self._monitor, None
        if monitor is not None:
            monitor.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await monitor
        self._ready = False
        await anyio.to_thread.run_sync(self._process.stop)

    async def _supervise(self) -> None:
        consecutive_restarts = 0
        while True:
            await self._sleep(_MONITOR_INTERVAL_SECONDS)
            if self._process.is_alive():
                consecutive_restarts = 0
                continue
            self._ready = False
            delay = _restart_backoff(consecutive_restarts)
            consecutive_restarts += 1
            logger.warning(
                f"{_LOG_LABEL} is not running, restarting",
                extra={"port": self._port, "backoff_seconds": delay},
            )
            if delay:
                await self._sleep(delay)
            try:
                await self._launch()
            except Exception:
                # A supervisor that dies silently is worse than none: whatever
                # went wrong, log it and try again on the next pass.
                logger.exception(f"{_LOG_LABEL} restart attempt crashed")

    async def _launch(self) -> bool:
        """Port check -> spawn -> wait until the API answers. `True` only on a fully
        ready server; on any failure the child (if one was spawned) is stopped,
        so a half-started process is never left behind.
        """
        self._ready = False
        try:
            await anyio.to_thread.run_sync(self._require_free_port)
        except OpencodeServerPortInUseError as exc:
            logger.error(str(exc), extra={"port": self._port, "code": exc.code})
            return False
        if not await anyio.to_thread.run_sync(self._process.start):
            return False
        if not await self._wait_until_ready():
            logger.error(
                f"{_LOG_LABEL} did not become ready in time, stopping it",
                extra={
                    "port": self._port,
                    "timeout_seconds": self._startup_timeout_seconds,
                },
            )
            await anyio.to_thread.run_sync(self._process.stop)
            return False
        self._ready = True
        logger.info(
            f"{_LOG_LABEL} ready",
            extra={"port": self._port, "pid": self._process.pid},
        )
        return True

    def _require_free_port(self) -> None:
        if not self._port_is_free(self._port):
            raise OpencodeServerPortInUseError(
                f"[opencode] server_port {self._port} is already in use on "
                f"{LOOPBACK_HOST} (an orphaned opencode server, or another "
                "process) — refusing to reuse it, since it would serve stale "
                "config; stop whatever holds the port or change server_port"
            )

    async def _wait_until_ready(self) -> bool:
        deadline = self._clock() + self._startup_timeout_seconds
        while self._process.is_alive():
            if await anyio.to_thread.run_sync(
                self._api_is_ready, self._port, self._password
            ):
                return True
            if self._clock() >= deadline:
                return False
            await self._sleep(_READY_POLL_INTERVAL_SECONDS)
        return False


class OpencodeServerFactory(Protocol):
    """The shape of `build_opencode_server` (and any test double) — `create_app`'s
    `opencode_server_factory` parameter. `settings` is positional-only, the same
    `OpencodeRunServiceFactory` reasoning.
    """

    def __call__(self, settings: Settings, /) -> OpencodeServer | None: ...


def build_opencode_server(
    settings: Settings,
    *,
    which: Callable[[str], str | None] = shutil.which,
    spawner: Spawner = spawn_subprocess,
    password_factory: Callable[[], str] = process_password,
) -> OpencodeServer | None:
    """`None` when `[opencode] enabled` is false, or the binary can't be resolved
    (preflight already confirmed it for any caller that got this far; kept as a
    defensive check rather than an assumption). Environment and rendered config are
    captured **here, once, at build time**: that snapshot is what every (re)start of
    the child uses, which is precisely why a changed setting needs an Ansina restart
    — and why it is guaranteed to take effect after one.
    """
    opencode = settings.opencode
    if not opencode.enabled:
        return None
    binary = which(opencode.binary)
    if binary is None:
        logger.warning(
            f"{_LOG_LABEL} not started",
            extra={"reason": f"opencode binary {opencode.binary!r} not found on PATH"},
        )
        return None
    workspace: Path = opencode.workspace_dir
    password = password_factory()
    # The password goes in the child's environment only (never argv, never a
    # log line) and is deliberately *not* added by `build_opencode_env`, so the
    # one-shot CLI runner's environment never carries it.
    env = {**build_opencode_env(settings), ENV_SERVER_PASSWORD: password}
    process = SupervisedProcess(
        argv=(
            binary,
            "serve",
            "--hostname",
            LOOPBACK_HOST,
            "--port",
            str(opencode.server_port),
        ),
        env=env,
        cwd=workspace,
        liveness_delay_seconds=_LIVENESS_DELAY_SECONDS,
        shutdown_timeout_seconds=opencode.shutdown_timeout_seconds,
        spawner=spawner,
        label=_LOG_LABEL,
    )
    return OpencodeServer(
        process=process,
        port=opencode.server_port,
        password=password,
        startup_timeout_seconds=opencode.server_startup_timeout_seconds,
    )
