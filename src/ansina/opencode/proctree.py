"""Process-table lookups for the supervised `opencode serve` (issue #107).

Two facts, both measured against a real OpenCode v2.1.4, make a plain
`terminate()`/`killpg()` of the server insufficient:

- the server's tool processes (the shell tool's `bash -c ...` and whatever it spawns)
  run in their **own session**, so signalling the server's process group never
  reaches them, and they keep running after the server is gone;
- a daemon that dies uncleanly (SIGKILL, power loss) leaves the server running, still
  holding its fixed port.

So the daemon needs two small questions answered from the process table: "which
processes descend from this pid" (taken *before* the server is stopped, while the
parent links still exist) and "is this pid still the very process we started" (its
start time and argv, so a recycled pid is never killed). Both go through `ps`, which
behaves the same on Linux and macOS for the fields used here (`pid`, `ppid`, `lstart`,
`args`; `sid` is deliberately avoided, macOS `ps` has no such column).

Pure lookups: nothing here signals a process, and every failure (`ps` missing, a
timeout, unparseable output) degrades to "nothing found" rather than raising, since
the callers are shutdown/boot paths that must never take the daemon down.
"""

from __future__ import annotations

import subprocess
from collections import defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass

_PS_TIMEOUT_SECONDS = 5.0

ProcessTable = Callable[[], Mapping[int, int]]
IdentityLookup = Callable[[int], "ProcessIdentity | None"]


@dataclass(frozen=True, slots=True)
class ProcessIdentity:
    """What distinguishes one process from a later one that reuses its pid."""

    started: str
    args: str


def _ps(*args: str) -> str | None:
    try:
        completed = subprocess.run(
            ["ps", *args],
            capture_output=True,
            text=True,
            check=False,
            timeout=_PS_TIMEOUT_SECONDS,
        )
    except OSError, subprocess.TimeoutExpired:
        return None
    return completed.stdout if completed.returncode == 0 else None


def process_table() -> dict[int, int]:
    """`pid -> ppid` for every process, `{}` if `ps` could not be read."""
    output = _ps("-eo", "pid=,ppid=")
    table: dict[int, int] = {}
    for line in (output or "").splitlines():
        fields = line.split()
        if len(fields) == 2 and all(field.isdigit() for field in fields):
            table[int(fields[0])] = int(fields[1])
    return table


def descendants_of(pid: int, *, table: ProcessTable = process_table) -> list[int]:
    """Every transitive child of `pid` (not `pid` itself), found by walking
    parent links, so it must be called while the links still exist (before `pid`
    exits: an orphan is re-parented to init and can no longer be traced to it).
    """
    children: defaultdict[int, list[int]] = defaultdict(list)
    for child, parent in table().items():
        children[parent].append(child)
    found: list[int] = []
    pending = [pid]
    while pending:
        for child in children.get(pending.pop(), ()):
            found.append(child)
            pending.append(child)
    return found


def process_identity(pid: int) -> ProcessIdentity | None:
    """`pid`'s start time and full command line, or `None` if it is not running
    (or `ps` could not be read).
    """
    started = _ps("-o", "lstart=", "-p", str(pid))
    args = _ps("-ww", "-o", "args=", "-p", str(pid))
    if not started or not args or not started.strip() or not args.strip():
        return None
    return ProcessIdentity(started=started.strip(), args=args.strip())
