from __future__ import annotations

import os
import subprocess
from types import SimpleNamespace

import pytest

from ansina.opencode.proctree import (
    ProcessIdentity,
    descendants_of,
    process_identity,
    process_table,
)


def _fake_ps(
    monkeypatch: pytest.MonkeyPatch, responses: list[object]
) -> list[list[str]]:
    """Each `subprocess.run` call pops one response: a `(returncode, stdout)` pair,
    or an exception instance to raise.
    """
    calls: list[list[str]] = []

    def run(argv: list[str], **_kwargs: object) -> object:
        calls.append(argv)
        response = responses.pop(0)
        if isinstance(response, Exception):
            raise response
        assert isinstance(response, tuple)
        return SimpleNamespace(returncode=response[0], stdout=response[1])

    monkeypatch.setattr(subprocess, "run", run)
    return calls


def test_process_table_parses_pid_ppid_pairs_and_skips_junk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_ps(monkeypatch, [(0, "  1     0\n 20  1\nnot a row\n 30 x\n 40 20 9\n")])

    assert process_table() == {1: 0, 20: 1}


@pytest.mark.parametrize(
    "response",
    [OSError("no ps"), subprocess.TimeoutExpired("ps", 5), (1, "boom")],
)
def test_process_table_is_empty_when_ps_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch, response: object
) -> None:
    _fake_ps(monkeypatch, [response])

    assert process_table() == {}


def test_descendants_walks_every_level_and_excludes_the_root() -> None:
    table = {10: 1, 11: 10, 12: 10, 13: 11, 99: 1, 14: 13}

    assert sorted(descendants_of(10, table=lambda: table)) == [11, 12, 13, 14]
    assert descendants_of(14, table=lambda: table) == []
    assert descendants_of(7, table=lambda: {}) == []


def test_process_identity_reads_start_time_and_full_args(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _fake_ps(
        monkeypatch,
        [(0, "Thu Dec  3 15:43:31 2026\n"), (0, "opencode serve --port 4096\n")],
    )

    assert process_identity(42) == ProcessIdentity(
        started="Thu Dec  3 15:43:31 2026", args="opencode serve --port 4096"
    )
    assert calls[0][-2:] == ["-p", "42"] and "-ww" in calls[1]


@pytest.mark.parametrize(
    "responses",
    [
        [(1, ""), (1, "")],
        [(0, "Thu Dec  3 15:43:31 2026\n"), (1, "")],
        [(0, "  \n"), (0, "opencode\n")],
        [(0, "Thu Dec  3 15:43:31 2026\n"), (0, "  \n")],
        [OSError("no ps"), OSError("no ps")],
    ],
)
def test_process_identity_is_none_when_not_running_or_unreadable(
    monkeypatch: pytest.MonkeyPatch, responses: list[object]
) -> None:
    _fake_ps(monkeypatch, responses)

    assert process_identity(42) is None


def test_real_ps_sees_this_process_and_its_child() -> None:
    child = subprocess.Popen(["sleep", "30"])
    try:
        table = process_table()
        assert table[os.getpid()] == os.getppid()
        assert child.pid in descendants_of(os.getpid())
        identity = process_identity(child.pid)
        assert identity is not None and identity.args.startswith("sleep 30")
    finally:
        child.kill()
        child.wait()
    assert process_identity(child.pid) is None
