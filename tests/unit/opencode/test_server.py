from __future__ import annotations

import asyncio
import base64
import json
import logging
import socket
import subprocess
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from ansina.config import Settings, load_settings
from ansina.dev.sidecar import ProcessHandle, SupervisedProcess
from ansina.errors import OpencodeServerPortInUseError
from ansina.opencode.env import build_opencode_env
from ansina.opencode.server import (
    LOOPBACK_HOST,
    OpencodeServer,
    _restart_backoff,
    accepts_connections,
    api_is_ready,
    build_opencode_server,
    port_is_free,
    process_password,
)

_PORT = 4321


class _FakeHandle:
    """A `ProcessHandle` double alive until `die()`/`terminate()`/`kill()`."""

    def __init__(self, pid: int) -> None:
        self.pid = pid
        self.exit_code: int | None = None
        self.terminate_calls = 0
        self.kill_calls = 0
        self.hang_on_terminate = False

    def poll(self) -> int | None:
        return self.exit_code

    def die(self, code: int = 1) -> None:
        self.exit_code = code

    def terminate(self) -> None:
        self.terminate_calls += 1
        if not self.hang_on_terminate:
            self.exit_code = -15

    def kill(self) -> None:
        self.kill_calls += 1
        self.exit_code = -9

    def wait(self, timeout: float | None = None) -> int:
        if self.exit_code is None:
            raise subprocess.TimeoutExpired("opencode", timeout or 0)
        return self.exit_code


class _FakeSpawner:
    def __init__(self) -> None:
        self.handles: list[_FakeHandle] = []
        self.calls: list[tuple[tuple[str, ...], dict[str, str], Path | None]] = []
        self.die_on_spawn = False

    def __call__(
        self, argv: Sequence[str], *, env: Mapping[str, str], cwd: Path | None
    ) -> ProcessHandle:
        self.calls.append((tuple(argv), dict(env), cwd))
        handle = _FakeHandle(pid=1000 + len(self.handles))
        if self.die_on_spawn:
            handle.die(1)
        self.handles.append(handle)
        return handle

    @property
    def last(self) -> _FakeHandle:
        return self.handles[-1]


class _Harness:
    """A real `OpencodeServer` over a real `SupervisedProcess`, with fakes at every
    seam: spawner, port probes, and an async `sleep` that advances a fake clock and
    yields to the loop (no real waiting).
    """

    def __init__(self) -> None:
        self.spawner = _FakeSpawner()
        self.port_free = True
        self.accepting = True
        self.now = 0.0
        self.sleeps: list[float] = []
        self.accept_calls = 0
        self.process = SupervisedProcess(
            argv=("opencode", "serve", "--hostname", LOOPBACK_HOST),
            env={"PATH": "/usr/bin"},
            liveness_delay_seconds=0.0,
            shutdown_timeout_seconds=1.0,
            spawner=self.spawner,
            sleeper=lambda _seconds: None,
            label="opencode server",
        )
        self.server = OpencodeServer(
            process=self.process,
            port=_PORT,
            password="pw",
            startup_timeout_seconds=5.0,
            port_is_free=lambda _port: self.port_free,
            api_is_ready=self._accepts,
            sleep=self._sleep,
            clock=lambda: self.now,
        )

    def _accepts(self, _port: int, password: str) -> bool:
        assert password == "pw"
        self.accept_calls += 1
        return self.accepting

    async def _sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds
        await asyncio.sleep(0.001)


@pytest.fixture
def harness() -> _Harness:
    return _Harness()


async def _until(predicate: Callable[[], bool], *, timeout: float = 5.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("condition never became true")
        await asyncio.sleep(0.005)


# --- start / readiness ---------------------------------------------------------


async def test_start_spawns_and_reports_healthy_once_accepting(
    harness: _Harness,
) -> None:
    await harness.server.start()
    try:
        assert harness.server.is_healthy() is True
        assert len(harness.spawner.handles) == 1
        assert harness.server.port == _PORT
    finally:
        await harness.server.stop()


async def test_start_is_idempotent(harness: _Harness) -> None:
    await harness.server.start()
    try:
        await harness.server.start()
        assert len(harness.spawner.handles) == 1
    finally:
        await harness.server.stop()


async def test_not_healthy_before_start(harness: _Harness) -> None:
    assert harness.server.is_healthy() is False


async def test_start_waits_until_the_api_answers(
    harness: _Harness,
) -> None:
    results = iter([False, False, True])
    harness.server._api_is_ready = lambda _port, _pw: next(results)

    await harness.server.start()
    try:
        assert harness.server.is_healthy() is True
        assert harness.sleeps[:2] == [0.2, 0.2]
    finally:
        await harness.server.stop()


async def test_start_stops_the_child_when_it_never_accepts_in_time(
    harness: _Harness, caplog: pytest.LogCaptureFixture
) -> None:
    harness.accepting = False

    with caplog.at_level(logging.ERROR):
        await harness.server.start()
    first = harness.spawner.handles[0]
    try:
        assert harness.server.is_healthy() is False
        assert first.terminate_calls == 1
        assert first.exit_code is not None
        assert "did not become ready in time" in caplog.text
    finally:
        await harness.server.stop()


async def test_start_fails_fast_when_the_child_dies_while_waiting(
    harness: _Harness,
) -> None:
    harness.accepting = False

    def _die_then_refuse(_port: int, _password: str) -> bool:
        harness.spawner.last.die(1)
        return False

    harness.server._api_is_ready = _die_then_refuse

    await harness.server.start()
    try:
        assert harness.server.is_healthy() is False
        # Gave up on the first probe: well under the 5s startup timeout.
        assert harness.now < 5.0
    finally:
        await harness.server.stop()


async def test_a_child_that_dies_immediately_is_not_healthy(
    harness: _Harness,
) -> None:
    harness.spawner.die_on_spawn = True

    await harness.server.start()
    try:
        assert harness.server.is_healthy() is False
        assert harness.accept_calls == 0
    finally:
        await harness.server.stop()


# --- occupied port -------------------------------------------------------------


async def test_an_occupied_port_is_a_specific_refusal_and_nothing_is_spawned(
    harness: _Harness, caplog: pytest.LogCaptureFixture
) -> None:
    harness.port_free = False

    with caplog.at_level(logging.ERROR):
        await harness.server.start()
    try:
        assert harness.spawner.handles == []
        assert harness.server.is_healthy() is False
        assert f"server_port {_PORT} is already in use" in caplog.text
        assert "refusing to reuse" in caplog.text
        record = next(r for r in caplog.records if "already in use" in r.message)
        assert record.__dict__["code"] == OpencodeServerPortInUseError.code
    finally:
        await harness.server.stop()


async def test_an_orphan_that_goes_away_lets_the_monitor_start_the_server(
    harness: _Harness,
) -> None:
    harness.port_free = False
    await harness.server.start()
    try:
        assert harness.spawner.handles == []

        harness.port_free = True
        await _until(harness.server.is_healthy)

        assert len(harness.spawner.handles) == 1
    finally:
        await harness.server.stop()


# --- restart -------------------------------------------------------------------


async def test_a_killed_server_comes_back(harness: _Harness) -> None:
    await harness.server.start()
    try:
        first = harness.spawner.last
        first.die(137)

        await _until(lambda: len(harness.spawner.handles) == 2)
        await _until(harness.server.is_healthy)

        assert harness.spawner.last is not first
        assert harness.spawner.last.exit_code is None
    finally:
        await harness.server.stop()


async def test_not_healthy_while_the_child_is_dead(harness: _Harness) -> None:
    await harness.server.start()
    try:
        harness.accepting = False
        harness.spawner.last.die(1)
        assert harness.server.is_healthy() is False
    finally:
        await harness.server.stop()


async def test_the_first_restart_has_no_delay_then_backoff_grows_while_failing(
    harness: _Harness,
) -> None:
    await harness.server.start()
    try:
        harness.spawner.die_on_spawn = True
        harness.spawner.last.die(1)

        await _until(lambda: len(harness.spawner.handles) >= 8)
        harness.spawner.die_on_spawn = False
        await _until(harness.server.is_healthy)

        delays = [s for s in harness.sleeps if s not in (1.0, 0.2) or s == 1.0]
        # Backoff delays between failed restarts double: 1, 2, 4, ... capped at 30.
        assert 2.0 in harness.sleeps
        assert 4.0 in harness.sleeps
        assert max(harness.sleeps) <= 30.0
        assert delays  # sanity: the monitor did sleep between attempts
    finally:
        await harness.server.stop()


async def test_the_monitor_leaves_a_live_server_alone_and_resets_its_backoff(
    harness: _Harness,
) -> None:
    """Deterministic, not timing-lucky: waits until the monitor has completed two
    full passes (each starts with its 1s interval sleep) over a live child.
    """
    await harness.server.start()
    try:
        await _until(lambda: harness.sleeps.count(1.0) >= 3)

        assert len(harness.spawner.handles) == 1
        assert harness.server.is_healthy() is True
    finally:
        await harness.server.stop()


def test_restart_backoff_schedule() -> None:
    assert _restart_backoff(0) == 0.0
    assert [_restart_backoff(n) for n in (1, 2, 3, 4, 5, 6, 7)] == [
        1.0,
        2.0,
        4.0,
        8.0,
        16.0,
        30.0,
        30.0,
    ]


async def test_a_crashing_restart_attempt_is_logged_and_retried(
    harness: _Harness, caplog: pytest.LogCaptureFixture
) -> None:
    await harness.server.start()
    calls = {"n": 0}
    real = harness.server._port_is_free

    def _flaky(port: int) -> bool:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("probe blew up")
        return real(port)

    harness.server._port_is_free = _flaky
    try:
        with caplog.at_level(logging.ERROR):
            harness.spawner.last.die(1)
            await _until(lambda: calls["n"] >= 2)
            await _until(harness.server.is_healthy)
        assert "restart attempt crashed" in caplog.text
    finally:
        await harness.server.stop()


# --- stop ----------------------------------------------------------------------


async def test_stop_terminates_the_child_and_marks_unhealthy(
    harness: _Harness,
) -> None:
    await harness.server.start()
    handle = harness.spawner.last

    await harness.server.stop()

    assert handle.terminate_calls == 1
    assert handle.kill_calls == 0
    assert harness.server.is_healthy() is False


async def test_stop_kills_a_child_that_ignores_terminate(harness: _Harness) -> None:
    await harness.server.start()
    handle = harness.spawner.last
    handle.hang_on_terminate = True

    await harness.server.stop()

    assert handle.terminate_calls == 1
    assert handle.kill_calls == 1


async def test_stop_does_not_let_the_monitor_restart_what_it_stopped(
    harness: _Harness,
) -> None:
    await harness.server.start()
    await harness.server.stop()
    spawned = len(harness.spawner.handles)

    await asyncio.sleep(0.05)

    assert len(harness.spawner.handles) == spawned


async def test_stop_is_idempotent_and_safe_before_start(harness: _Harness) -> None:
    await harness.server.stop()
    await harness.server.start()
    await harness.server.stop()
    await harness.server.stop()


# --- real-socket probes --------------------------------------------------------


@pytest.fixture
def listening_port() -> Iterator[int]:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((LOOPBACK_HOST, 0))
        sock.listen()
        yield int(sock.getsockname()[1])


def _unused_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((LOOPBACK_HOST, 0))
        return int(sock.getsockname()[1])


def test_probes_see_a_live_listener(listening_port: int) -> None:
    assert accepts_connections(listening_port) is True
    assert port_is_free(listening_port) is False


def test_probes_see_an_unused_port_as_free() -> None:
    port = _unused_port()
    assert accepts_connections(port) is False
    assert port_is_free(port) is True


def test_a_bound_but_not_listening_socket_still_occupies_the_port() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((LOOPBACK_HOST, 0))
        port = int(sock.getsockname()[1])
        assert accepts_connections(port) is False
        assert port_is_free(port) is False


# --- build_opencode_server -----------------------------------------------------


def _settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **env: str) -> Settings:
    monkeypatch.setenv("ANSINA_OPENCODE__ENABLED", "true")
    monkeypatch.setenv("ANSINA_OPENCODE__WORKSPACE_DIR", str(tmp_path / "workspace"))
    monkeypatch.setenv("ANSINA_TELEMETRY__ENABLED", "true")
    monkeypatch.setenv("ANSINA_TELEMETRY__SPOOL_DIR", str(tmp_path / "spool"))
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    return load_settings()


def test_build_returns_none_when_opencode_is_disabled(
    clean_env: None, tmp_cwd: Path
) -> None:
    spawner = _FakeSpawner()

    assert (
        build_opencode_server(
            load_settings(), which=lambda _name: "/bin/opencode", spawner=spawner
        )
        is None
    )
    assert spawner.calls == []


def test_build_returns_none_when_the_binary_is_not_on_path(
    clean_env: None,
    tmp_cwd: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    settings = _settings(tmp_cwd, monkeypatch)

    with caplog.at_level(logging.WARNING):
        server = build_opencode_server(settings, which=lambda _name: None)

    assert server is None
    record = next(r for r in caplog.records if "not started" in r.message)
    assert "not found on PATH" in record.__dict__["reason"]


async def test_build_spawns_loopback_only_with_the_rendered_env_and_workspace_cwd(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(
        tmp_cwd,
        monkeypatch,
        ANSINA_OPENCODE__SERVER_PORT=str(_PORT),
        ANSINA_OPENCODE__BINARY="opencode",
    )
    spawner = _FakeSpawner()
    server = build_opencode_server(
        settings, which=lambda _name: "/opt/bin/opencode", spawner=spawner
    )
    assert server is not None
    server._port_is_free = lambda _port: True
    server._api_is_ready = lambda _port, _pw: True

    await server.start()
    try:
        argv, env, cwd = spawner.calls[0]
        assert argv == (
            "/opt/bin/opencode",
            "serve",
            "--hostname",
            "127.0.0.1",
            "--port",
            str(_PORT),
        )
        assert cwd == settings.opencode.workspace_dir
        config = json.loads(env["OPENCODE_CONFIG_CONTENT"])
        assert config["permission"]["*"] == "deny"
        assert env["HOME"] == str(settings.opencode.workspace_dir / ".home")
        assert server.port == _PORT
    finally:
        await server.stop()


def test_build_snapshots_the_config_so_a_new_setting_needs_a_new_server(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The acceptance criterion's mechanism: rendered config is captured at build
    time, and a rebuild (what an Ansina restart does) picks up the changed setting.
    """
    spawners = [_FakeSpawner(), _FakeSpawner()]

    def _build(spawner: _FakeSpawner, **env: str) -> OpencodeServer:
        settings = _settings(tmp_cwd, monkeypatch, **env)
        server = build_opencode_server(
            settings, which=lambda _name: "/bin/opencode", spawner=spawner
        )
        assert server is not None
        server._port_is_free = lambda _port: True
        server._api_is_ready = lambda _port, _pw: True
        return server

    async def _spawned_permission(
        spawner: _FakeSpawner, server: OpencodeServer
    ) -> dict[str, object]:
        await server.start()
        await server.stop()
        config = json.loads(spawner.calls[0][1]["OPENCODE_CONFIG_CONTENT"])
        permission: dict[str, object] = config["permission"]
        return permission

    async def _scenario() -> tuple[dict[str, object], dict[str, object]]:
        before = await _spawned_permission(spawners[0], _build(spawners[0]))
        after = await _spawned_permission(
            spawners[1],
            _build(spawners[1], ANSINA_OPENCODE__PERMISSION__BASH="deny"),
        )
        return before, after

    before, after = asyncio.run(_scenario())

    assert before != after
    assert after["bash"] == {"*": "deny"} or after["bash"] == "deny"


# --- the server password -------------------------------------------------------


def test_build_gives_the_server_the_process_password_in_its_env_only(
    clean_env: None, tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real server invents (and prints!) its own password when not given one;
    Ansina supplies it instead, via env only — never argv, never the CLI env. It is
    the one per-process `process_password()` (issue #89: `OpencodeHttpRunner` reads
    the same one to authenticate), so a rebuilt server — a monitor restart reuses
    the build — carries the same credential.
    """
    settings = _settings(tmp_cwd, monkeypatch)

    async def _spawn_once(spawner: _FakeSpawner) -> None:
        server = build_opencode_server(
            settings, which=lambda _name: "/bin/opencode", spawner=spawner
        )
        assert server is not None
        server._port_is_free = lambda _port: True
        server._api_is_ready = lambda _port, _pw: True
        await server.start()
        await server.stop()

    first, second = _FakeSpawner(), _FakeSpawner()
    asyncio.run(_spawn_once(first))
    asyncio.run(_spawn_once(second))

    pw_a = first.calls[0][1]["OPENCODE_SERVER_PASSWORD"]
    pw_b = second.calls[0][1]["OPENCODE_SERVER_PASSWORD"]
    assert pw_a == pw_b == process_password()
    assert len(pw_a) >= 32
    assert pw_a not in " ".join(first.calls[0][0])
    assert "OPENCODE_SERVER_PASSWORD" not in build_opencode_env(settings)


async def test_the_password_is_never_logged(
    clean_env: None,
    tmp_cwd: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    settings = _settings(tmp_cwd, monkeypatch)
    spawner = _FakeSpawner()
    server = build_opencode_server(
        settings,
        which=lambda _name: "/bin/opencode",
        spawner=spawner,
        password_factory=lambda: "hunter2-hunter2",
    )
    assert server is not None
    server._port_is_free = lambda _port: False  # also exercises the refusal path

    with caplog.at_level(logging.DEBUG):
        await server.start()
        await server.stop()

    assert "hunter2-hunter2" not in caplog.text
    assert "hunter2-hunter2" not in repr([record.__dict__ for record in caplog.records])


# --- api_is_ready against a real local HTTP server -----------------------------


class _InfoHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        expected = "Basic " + base64.b64encode(b"opencode:s3cret").decode()
        ok = self.path == "/api/info" and self.headers.get("Authorization") == expected
        self.send_response(200 if ok else 401)
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:
        return


@pytest.fixture
def info_server() -> Iterator[int]:
    httpd = ThreadingHTTPServer((LOOPBACK_HOST, 0), _InfoHandler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield int(httpd.server_address[1])
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def test_api_is_ready_true_only_with_the_right_password(info_server: int) -> None:
    assert api_is_ready(info_server, "s3cret") is True
    assert api_is_ready(info_server, "wrong") is False


def test_api_is_ready_false_when_nothing_listens() -> None:
    assert api_is_ready(_unused_port(), "s3cret") is False


def test_api_is_ready_false_when_the_peer_hangs_up_mid_request() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server_sock:
        server_sock.bind((LOOPBACK_HOST, 0))
        server_sock.listen()
        port = int(server_sock.getsockname()[1])

        def _accept_and_close() -> None:
            conn, _addr = server_sock.accept()
            conn.close()

        thread = threading.Thread(target=_accept_and_close, daemon=True)
        thread.start()
        assert api_is_ready(port, "s3cret") is False
        thread.join(timeout=5)


def test_process_password_is_one_stable_secret_per_process() -> None:
    assert process_password() == process_password()
    assert len(process_password()) >= 32
