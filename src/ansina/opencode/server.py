"""`OpencodeServer` — Ansina supervises its own `opencode serve`. See issues #88, #107.

Why it exists, and why it is the *only* `opencode` process Ansina runs: every other
`opencode` command (`opencode run`, `opencode debug config`) is routed through
OpenCode's own auto-started background service (`opencode serve --service`), one per
`HOME` on a fixed port, which resolves config once, outlives Ansina and was never
ours to stop. Ansina therefore never runs those: runs go over HTTP to this server
(`OpencodeHttpRunner`) and the effective-permission check reads this server's
`GET /api/config`. The daemon owns the server's whole lifecycle: spawned at boot with
the allow-list environment and rendered config (`build_opencode_env`, isolated `HOME`,
`cwd=workspace_dir`), restarted if it dies, and stopped at shutdown, so restarting
Ansina is what makes a changed permission setting effective.

Built on `ansina.dev.sidecar.SupervisedProcess` (spawn, liveness delay, terminate->kill
stop), to which this module adds:

- **a tree kill on stop**: the server's tool processes run in sessions of their own
  (measured on v2.1.4), where neither a terminate nor a group signal reaches them, so
  stop snapshots the descendants first and kills them too;
- **crash recovery**: the started server's pid, start time and argv are recorded in
  SQLite (`opencode_server_process`); a daemon that died uncleanly leaves the server
  running on its port, and the next boot reaps *that exact process* (identity
  re-verified against `ps`, so a recycled pid is never touched) before the port check.
  Something on the port that is not our recorded server is still refused, never
  reused and never killed;
- a **pre-spawn free-port check** — the port is fixed (`[opencode] server_port`), so an
  occupied one is a stranger and is refused with a specific error
  (`OpencodeServerPortInUseError`, logged);
- a **readiness wait** — a spawn only counts once the child answers an authenticated
  `GET /api/info` with 200 within `[opencode] server_startup_timeout_seconds`. (A bare
  TCP accept precedes the API answering by ~80ms on v2.1.4);
- a **permission check** — once ready, `GET /api/config` must show effective
  permissions no looser than what Ansina rendered. It **fails closed**: a looser or
  unreadable answer stops the server, keeps `/readyz` `opencode_server` false, pauses
  run intake and stops the monitor from restarting it (a fresh process from the same
  inputs would answer the same);
- a **monitor task** that restarts a dead server, with exponential backoff while it
  keeps failing so a crash loop or a port that stays occupied cannot spam the log.

Loopback only: the hostname is hardcoded to `127.0.0.1`, deliberately not a setting.

The server's `/api/*` routes are behind HTTP basic auth (username `opencode`). Left to
itself the server invents a password per start and **prints it to stdout** — which here
is the daemon's own stdout (launchd's log file). So Ansina generates the password
itself (`secrets.token_urlsafe`, once per daemon process, held only in memory), hands
it to the child as `OPENCODE_SERVER_PASSWORD` (which stops the server printing one), and
never puts it in argv or a log line.

Like the Vector sidecar, a failure here never takes the daemon down: it is logged and
`/readyz`'s `opencode_server` check stays `false`, the operator-visible signal.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import functools
import http.client
import os
import secrets
import shutil
import signal
import socket
import time
from collections.abc import Awaitable, Callable, Sequence
from functools import cache
from pathlib import Path
from typing import Protocol

import anyio.to_thread

from ansina.auth.clock import iso, utc_now
from ansina.config.settings import Settings
from ansina.dev.sidecar import SupervisedProcess
from ansina.errors import OpencodeServerPortInUseError
from ansina.logging import get_logger
from ansina.opencode.env import (
    build_opencode_env,
    unset_mcp_secret_names,
    unset_secret_env_names,
)
from ansina.opencode.permission_check import check_server_permissions
from ansina.opencode.proctree import (
    IdentityLookup,
    descendants_of,
    process_identity,
)
from ansina.opencode.server_record import (
    OpencodeServerRecordRepository,
    ServerRecord,
)
from ansina.opencode.workspace import provision_workspace
from ansina.process.handles import Spawner, spawn_subprocess
from ansina.process.tree import kill_tree
from ansina.storage.database import Database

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
# How often the reaper re-checks that a SIGTERMed orphan has gone.
_REAP_POLL_INTERVAL_SECONDS = 0.1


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
# `(port, password) -> reasons to refuse the server`; empty means it is acceptable.
PermissionProbe = Callable[[int, str], Sequence[str]]
Sleep = Callable[[float], Awaitable[None]]
Clock = Callable[[], float]
BlockingSleep = Callable[[float], None]
Signaller = Callable[[int, int], None]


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
        shutdown_timeout_seconds: float,
        records: OpencodeServerRecordRepository,
        permission_problems: PermissionProbe,
        on_refused: Callable[[], None],
        prepare_workspace: Callable[[], object],
        port_is_free: PortProbe = port_is_free,
        api_is_ready: ReadyProbe = api_is_ready,
        identity_of: IdentityLookup = process_identity,
        descendants: Callable[[int], Sequence[int]] = descendants_of,
        signal_process: Signaller = os.kill,
        reap_tree: Callable[[int, Sequence[int]], int] = kill_tree,
        sleep: Sleep = asyncio.sleep,
        blocking_sleep: BlockingSleep = time.sleep,
        clock: Clock = time.monotonic,
        now_iso: Callable[[], str] = lambda: iso(utc_now()),
    ) -> None:
        self._process = process
        self._port = port
        self._password = password
        self._startup_timeout_seconds = startup_timeout_seconds
        self._shutdown_timeout_seconds = shutdown_timeout_seconds
        self._records = records
        self._permission_problems = permission_problems
        self._on_refused = on_refused
        self._prepare_workspace = prepare_workspace
        self._port_is_free = port_is_free
        self._api_is_ready = api_is_ready
        self._identity_of = identity_of
        self._descendants = descendants
        self._signal_process = signal_process
        self._reap_tree = reap_tree
        self._sleep = sleep
        self._blocking_sleep = blocking_sleep
        self._clock = clock
        self._now_iso = now_iso
        self._ready = False
        self._refused = False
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

        `prepare_workspace` (the `skills_dir` sync and the `agents_md_path` copy) runs
        once here, before the first spawn and not on a monitor restart, so a skill or
        the rules file changes only on an Ansina restart. A failure is logged and
        never stops the server from starting.
        """
        if self._monitor is not None:
            return
        try:
            await anyio.to_thread.run_sync(self._prepare_workspace)
        except Exception:
            logger.exception(f"{_LOG_LABEL}: workspace preparation failed")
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
        await anyio.to_thread.run_sync(self._forget_process)

    async def _supervise(self) -> None:
        consecutive_restarts = 0
        while True:
            await self._sleep(_MONITOR_INTERVAL_SECONDS)
            if self._refused:
                return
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
        """Reap our own orphan -> port check -> spawn -> wait until the API answers ->
        verify its permissions. `True` only on a fully ready, acceptable server; on any
        failure the child (if one was spawned) is stopped, so a half-started process
        is never left behind. Once refused (see `_refuse`), never launches again.
        """
        self._ready = False
        if self._refused:
            return False
        await anyio.to_thread.run_sync(self._reap_orphan)
        try:
            await anyio.to_thread.run_sync(self._require_free_port)
        except OpencodeServerPortInUseError as exc:
            logger.error(str(exc), extra={"port": self._port, "code": exc.code})
            return False
        if not await anyio.to_thread.run_sync(self._process.start):
            return False
        await anyio.to_thread.run_sync(self._record_process)
        if not await self._wait_until_ready():
            logger.error(
                f"{_LOG_LABEL} did not become ready in time, stopping it",
                extra={
                    "port": self._port,
                    "timeout_seconds": self._startup_timeout_seconds,
                },
            )
            await anyio.to_thread.run_sync(self._process.stop)
            await anyio.to_thread.run_sync(self._forget_process)
            return False
        problems = await anyio.to_thread.run_sync(
            self._permission_problems, self._port, self._password
        )
        if problems:
            await self._refuse(problems)
            return False
        self._ready = True
        logger.info(
            f"{_LOG_LABEL} ready",
            extra={"port": self._port, "pid": self._process.pid},
        )
        return True

    async def _refuse(self, problems: Sequence[str]) -> None:
        """The server's effective permissions are looser than configured, or could
        not be read: stop it, keep it down (the monitor ends, `is_healthy()` stays
        false) and pause run intake, so nothing ever executes against it.
        """
        self._refused = True
        logger.error(
            f"{_LOG_LABEL} refused: its effective permissions are not provably no "
            "looser than [opencode.permission] — stopping it and pausing run intake",
            extra={"port": self._port, "problems": list(problems)},
        )
        await anyio.to_thread.run_sync(self._process.stop)
        await anyio.to_thread.run_sync(self._forget_process)
        self._on_refused()

    def _record_process(self) -> None:
        """Remember the pid + start time + argv of what was just spawned, so a
        daemon crash can be recovered from by the next boot (`_reap_orphan`).
        """
        pid = self._process.pid
        identity = self._identity_of(pid) if pid is not None else None
        if pid is None or identity is None:
            logger.warning(
                f"{_LOG_LABEL}: could not read its process identity, so a daemon "
                "crash would leave it unrecoverable by the next boot",
                extra={"pid": pid},
            )
            return
        self._records.save(
            ServerRecord(
                pid=pid, identity=identity, port=self._port, recorded_at=self._now_iso()
            )
        )

    def _forget_process(self) -> None:
        self._records.clear()

    def _reap_orphan(self) -> None:
        """If the previous daemon died without stopping its server, that exact
        process is still running and holding the port. When the recorded pid is alive
        **and** its start time and argv still match the record (a recycled pid never
        does), terminate it and its descendants and forget it. A stale record is just
        dropped. Anything else on the port is not ours: it is left alone and refused by
        `_require_free_port`.
        """
        record = self._records.load()
        if record is None:
            return
        if self._identity_of(record.pid) != record.identity:
            self._records.clear()
            return
        logger.warning(
            f"{_LOG_LABEL}: reaping the server a previous daemon left running",
            extra={"pid": record.pid, "port": record.port},
        )
        survivors = list(self._descendants(record.pid))
        with contextlib.suppress(ProcessLookupError, PermissionError):
            self._signal_process(record.pid, signal.SIGTERM)
        deadline = self._clock() + self._shutdown_timeout_seconds
        while (
            self._identity_of(record.pid) == record.identity
            and self._clock() < deadline
        ):
            self._blocking_sleep(_REAP_POLL_INTERVAL_SECONDS)
        self._reap_tree(record.pid, survivors)
        self._records.clear()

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

    def __call__(
        self,
        settings: Settings,
        /,
        *,
        db: Database,
        on_refused: Callable[[], None],
    ) -> OpencodeServer | None: ...


def build_opencode_server(
    settings: Settings,
    *,
    db: Database,
    on_refused: Callable[[], None],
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
    for name in unset_mcp_secret_names(settings):
        logger.warning(
            f"{_LOG_LABEL}: an MCP server's credential variable is not set",
            extra={"variable": name},
        )
    for name in unset_secret_env_names(settings):
        logger.warning(
            f"{_LOG_LABEL}: a [opencode] secret_env_names variable is not set",
            extra={"variable": name},
        )
    workspace: Path = opencode.workspace_dir
    password = password_factory()
    # The password goes in the child's environment only (never argv, never a
    # log line) and is deliberately *not* added by `build_opencode_env`.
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
        descendants=descendants_of,
    )
    return OpencodeServer(
        process=process,
        port=opencode.server_port,
        password=password,
        startup_timeout_seconds=opencode.server_startup_timeout_seconds,
        shutdown_timeout_seconds=opencode.shutdown_timeout_seconds,
        records=OpencodeServerRecordRepository(db),
        permission_problems=functools.partial(check_server_permissions, settings),
        on_refused=on_refused,
        prepare_workspace=functools.partial(provision_workspace, settings),
    )
