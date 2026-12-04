from __future__ import annotations

import subprocess
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from ansina.dev.sidecar import ProcessHandle, SupervisedProcess, _spawn_subprocess


class FakeHandle:
    """A `ProcessHandle` double — `exit_code=None` means "never exits on its own";
    `terminate()`/`kill()` flip it to `terminated_exit_code` so `poll()`/`wait()`
    reflect a real process's behavior after a signal, without a real child.
    """

    def __init__(self, *, pid: int = 4242, exit_code: int | None = None) -> None:
        self.pid = pid
        self._exit_code = exit_code
        self.terminate_calls = 0
        self.kill_calls = 0
        self.wait_calls: list[float | None] = []
        self.raise_on_terminate: Exception | None = None
        self.raise_on_wait: Exception | None = None
        self.raise_on_kill: Exception | None = None
        self.terminated_exit_code: int = -15

    def poll(self) -> int | None:
        return self._exit_code

    def terminate(self) -> None:
        self.terminate_calls += 1
        if self.raise_on_terminate is not None:
            raise self.raise_on_terminate

    def kill(self) -> None:
        self.kill_calls += 1
        if self.raise_on_kill is not None:
            raise self.raise_on_kill
        self._exit_code = self.terminated_exit_code

    def wait(self, timeout: float | None = None) -> int:
        self.wait_calls.append(timeout)
        if self.raise_on_wait is not None:
            raise self.raise_on_wait
        if self._exit_code is None:
            self._exit_code = self.terminated_exit_code
        assert self._exit_code is not None
        return self._exit_code


def _make_process(
    *,
    spawner: Callable[..., ProcessHandle],
    sleeper: Callable[[float], None] | None = None,
) -> SupervisedProcess:
    return SupervisedProcess(
        argv=("vector", "--config", "deploy/vector.toml"),
        env={"PATH": "/usr/bin"},
        liveness_delay_seconds=0.0,
        shutdown_timeout_seconds=1.0,
        spawner=spawner,
        sleeper=sleeper if sleeper is not None else (lambda _seconds: None),
    )


def test_start_succeeds_when_the_child_is_still_alive_after_the_liveness_delay() -> (
    None
):
    handle = FakeHandle(exit_code=None)
    sleeps: list[float] = []

    def _spawn(
        argv: Sequence[str], *, env: Mapping[str, str], cwd: Path | None
    ) -> ProcessHandle:
        return handle

    process = _make_process(spawner=_spawn, sleeper=sleeps.append)

    assert process.start() is True
    assert process.is_alive() is True
    assert process.pid == handle.pid
    assert sleeps == [0.0]


def test_start_retries_once_then_gives_up_when_the_child_dies_immediately_twice() -> (
    None
):
    handles = [FakeHandle(pid=1, exit_code=1), FakeHandle(pid=2, exit_code=1)]
    spawned: list[ProcessHandle] = []

    def _spawn(
        argv: Sequence[str], *, env: Mapping[str, str], cwd: Path | None
    ) -> ProcessHandle:
        handle = handles[len(spawned)]
        spawned.append(handle)
        return handle

    process = _make_process(spawner=_spawn)

    assert process.start() is False
    assert process.is_alive() is False
    assert process.pid is None
    assert len(spawned) == 2


def test_start_succeeds_on_the_retry_after_the_first_spawn_dies_immediately() -> None:
    dead = FakeHandle(pid=1, exit_code=1)
    alive = FakeHandle(pid=2, exit_code=None)
    handles = [dead, alive]
    spawned: list[ProcessHandle] = []

    def _spawn(
        argv: Sequence[str], *, env: Mapping[str, str], cwd: Path | None
    ) -> ProcessHandle:
        handle = handles[len(spawned)]
        spawned.append(handle)
        return handle

    process = _make_process(spawner=_spawn)

    assert process.start() is True
    assert process.pid == alive.pid
    assert len(spawned) == 2


def test_start_retries_once_then_gives_up_on_a_repeated_oserror() -> None:
    attempts: list[int] = []

    def _spawn(
        argv: Sequence[str], *, env: Mapping[str, str], cwd: Path | None
    ) -> ProcessHandle:
        attempts.append(1)
        raise OSError("no such file or directory: vector")

    process = _make_process(spawner=_spawn)

    assert process.start() is False
    assert process.is_alive() is False
    assert len(attempts) == 2


def test_start_succeeds_on_the_retry_after_the_first_spawn_raises_oserror() -> None:
    alive = FakeHandle(pid=7, exit_code=None)
    attempts: list[int] = []

    def _spawn(
        argv: Sequence[str], *, env: Mapping[str, str], cwd: Path | None
    ) -> ProcessHandle:
        attempts.append(1)
        if len(attempts) == 1:
            raise OSError("transient")
        return alive

    process = _make_process(spawner=_spawn)

    assert process.start() is True
    assert process.pid == alive.pid


def test_argv_and_env_are_passed_through_to_the_spawner() -> None:
    captured: dict[str, Any] = {}

    def _spawn(
        argv: Sequence[str], *, env: Mapping[str, str], cwd: Path | None
    ) -> ProcessHandle:
        captured["argv"] = tuple(argv)
        captured["env"] = dict(env)
        captured["cwd"] = cwd
        return FakeHandle()

    process = SupervisedProcess(
        argv=("vector", "--config", "deploy/vector.toml"),
        env={"PATH": "/usr/bin", "FOO": "bar"},
        cwd=Path("/some/dir"),
        liveness_delay_seconds=0.0,
        shutdown_timeout_seconds=1.0,
        spawner=_spawn,
        sleeper=lambda _seconds: None,
    )
    assert process.argv == ("vector", "--config", "deploy/vector.toml")
    process.start()

    assert captured["argv"] == ("vector", "--config", "deploy/vector.toml")
    assert captured["env"] == {"PATH": "/usr/bin", "FOO": "bar"}
    assert captured["cwd"] == Path("/some/dir")


def test_stop_with_no_child_ever_started_is_a_no_op() -> None:
    process = _make_process(spawner=lambda *a, **k: FakeHandle())
    process.stop()  # never started
    process.stop()  # idempotent


def test_stop_terminates_cleanly_when_the_child_exits_in_time() -> None:
    handle = FakeHandle(exit_code=None)
    process = _make_process(spawner=lambda *a, **k: handle)
    process.start()

    process.stop()

    assert handle.terminate_calls == 1
    assert handle.kill_calls == 0
    assert process.is_alive() is False


def test_stop_twice_in_a_row_is_idempotent() -> None:
    handle = FakeHandle(exit_code=None)
    process = _make_process(spawner=lambda *a, **k: handle)
    process.start()

    process.stop()
    process.stop()  # second call: no handle left, must not re-terminate

    assert handle.terminate_calls == 1


def test_stop_kills_after_a_timeout_waiting_for_terminate() -> None:
    handle = FakeHandle(exit_code=None)
    process = _make_process(spawner=lambda *a, **k: handle)
    process.start()

    first_wait = subprocess.TimeoutExpired(cmd="vector", timeout=1.0)

    def _wait(timeout: float | None = None) -> int:
        handle.wait_calls.append(timeout)
        if len(handle.wait_calls) == 1:
            raise first_wait
        handle._exit_code = handle.terminated_exit_code
        return handle.terminated_exit_code

    handle.wait = _wait  # type: ignore[method-assign]

    process.stop()

    assert handle.terminate_calls == 1
    assert handle.kill_calls == 1


def test_stop_swallows_a_process_lookup_error_from_an_already_dead_child() -> None:
    handle = FakeHandle(exit_code=None)
    process = _make_process(spawner=lambda *a, **k: handle)
    process.start()
    handle.raise_on_terminate = ProcessLookupError("already reaped")

    process.stop()  # must not raise


def test_stop_force_kill_swallows_a_process_lookup_error_too() -> None:
    handle = FakeHandle(exit_code=None)
    process = _make_process(spawner=lambda *a, **k: handle)
    process.start()
    handle.raise_on_wait = subprocess.TimeoutExpired(cmd="vector", timeout=1.0)
    handle.raise_on_kill = ProcessLookupError("already reaped by the time we got here")

    process.stop()  # must not raise


def test_is_alive_is_false_before_start_and_after_the_child_exits() -> None:
    handle = FakeHandle(exit_code=None)
    process = _make_process(spawner=lambda *a, **k: handle)
    assert process.is_alive() is False

    process.start()
    assert process.is_alive() is True

    handle._exit_code = 0
    assert process.is_alive() is False


def test_spawn_subprocess_sets_start_new_session_and_inherits_stdio(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`stdout`/`stderr` are deliberately left unset (`None`, inherited) — see
    `_spawn_subprocess`'s own docstring: Vector's own diagnostics must land
    wherever the daemon's own stdout/stderr already goes, not a silent
    `DEVNULL`.
    """
    captured: dict[str, Any] = {}

    class _FakePopen:
        def __init__(self, argv: Sequence[str], **kwargs: Any) -> None:
            captured["argv"] = list(argv)
            captured.update(kwargs)
            self.pid = 999

    monkeypatch.setattr(subprocess, "Popen", _FakePopen)

    handle = _spawn_subprocess(
        ["vector", "--config", "x.toml"], env={"PATH": "/usr/bin"}, cwd=None
    )

    assert isinstance(handle, _FakePopen)
    assert captured["argv"] == ["vector", "--config", "x.toml"]
    assert captured["env"] == {"PATH": "/usr/bin"}
    assert captured["start_new_session"] is True
    assert "stdout" not in captured
    assert "stderr" not in captured


def test_log_messages_use_the_vector_label_by_default_and_a_custom_one_on_request(
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    def _spawn(
        argv: Sequence[str], *, env: Mapping[str, str], cwd: Path | None
    ) -> ProcessHandle:
        return FakeHandle()

    default = _make_process(spawner=_spawn)
    custom = SupervisedProcess(
        argv=("opencode", "serve"),
        env={},
        liveness_delay_seconds=0.0,
        shutdown_timeout_seconds=1.0,
        spawner=_spawn,
        sleeper=lambda _seconds: None,
        label="opencode server",
    )

    with caplog.at_level(logging.INFO):
        default.start()
        custom.start()

    assert "dev mode: vector sidecar started" in caplog.text
    assert "opencode server started" in caplog.text


# --- descendant reaping (issue #107) ----------------------------------------------


def _make_reaping_process(
    handle: FakeHandle, descendants: Callable[[int], Sequence[int]]
) -> SupervisedProcess:
    return SupervisedProcess(
        argv=("opencode", "serve"),
        env={},
        liveness_delay_seconds=0.0,
        shutdown_timeout_seconds=1.0,
        spawner=lambda *a, **k: handle,
        sleeper=lambda _seconds: None,
        descendants=descendants,
    )


@pytest.fixture
def signals(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, int]]:
    """Records (instead of sending) every kill/killpg the sidecar issues."""
    sent: list[tuple[str, int]] = []
    monkeypatch.setattr(
        "ansina.process.tree.os.kill", lambda pid, _sig: sent.append(("kill", pid))
    )
    monkeypatch.setattr(
        "ansina.process.tree.os.killpg",
        lambda pgid, _sig: sent.append(("killpg", pgid)),
    )
    return sent


def test_stop_snapshots_descendants_before_terminating_then_kills_them(
    signals: list[tuple[str, int]],
) -> None:
    handle = FakeHandle(pid=100)
    order: list[str] = []
    original_terminate = handle.terminate

    def _terminate() -> None:
        order.append("terminate")
        original_terminate()

    handle.terminate = _terminate  # type: ignore[method-assign]

    def lookup(pid: int) -> list[int]:
        order.append(f"snapshot:{pid}")
        return [101, 102]

    process = _make_reaping_process(handle, lookup)
    process.start()

    process.stop()

    assert order == ["snapshot:100", "terminate"]
    assert signals == [("killpg", 100), ("kill", 101), ("kill", 102)]


def test_stop_ignores_descendants_that_are_already_gone(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def gone(_pid: int, _sig: int) -> None:
        raise ProcessLookupError

    monkeypatch.setattr("ansina.process.tree.os.kill", gone)
    monkeypatch.setattr("ansina.process.tree.os.killpg", gone)
    handle = FakeHandle(pid=100)
    process = _make_reaping_process(handle, lambda _pid: [101])
    process.start()

    process.stop()  # must not raise

    assert "killed leftover descendant" not in caplog.text


def test_stop_survives_a_failing_descendant_lookup(
    signals: list[tuple[str, int]],
) -> None:
    def boom(_pid: int) -> list[int]:
        raise RuntimeError("ps exploded")

    handle = FakeHandle(pid=100)
    process = _make_reaping_process(handle, boom)
    process.start()

    process.stop()

    assert handle.terminate_calls == 1
    assert signals == [("killpg", 100)]


def test_stop_without_a_descendant_lookup_never_signals_anything_else(
    signals: list[tuple[str, int]],
) -> None:
    handle = FakeHandle(pid=100)
    process = _make_process(spawner=lambda *a, **k: handle)
    process.start()

    process.stop()

    assert signals == []


def _is_running(pid: int) -> bool:
    out = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)],
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()
    return bool(out) and not out.startswith("Z")


def test_stop_kills_a_descendant_that_lives_in_its_own_session(tmp_path: Path) -> None:
    """The real shape measured on OpenCode v2.1.4: a child that `setsid`s away from the
    server's process group survives a plain terminate, but not a snapshot-then-kill.
    """
    import sys
    import time

    from ansina.opencode.proctree import descendants_of

    pid_file = tmp_path / "grandchild.pid"
    code = (
        "import subprocess, sys, time\n"
        "g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(300)'],"
        " start_new_session=True)\n"
        f"open({str(pid_file)!r}, 'w').write(str(g.pid))\n"
        "time.sleep(300)\n"
    )
    process = SupervisedProcess(
        argv=(sys.executable, "-c", code),
        env={},
        liveness_delay_seconds=0.0,
        shutdown_timeout_seconds=5.0,
        descendants=descendants_of,
    )
    assert process.start()
    deadline = time.monotonic() + 10
    while not pid_file.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    grandchild = int(pid_file.read_text())
    assert _is_running(grandchild)

    process.stop()

    deadline = time.monotonic() + 5
    while _is_running(grandchild) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not _is_running(grandchild)
