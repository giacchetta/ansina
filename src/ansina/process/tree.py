"""Killing a supervised child's whole tree (issue #107).

The signalling half of what `ansina.opencode.proctree` looks up: a child started with
`start_new_session=True` leads its own process group, but its own tool processes can
sit in sessions of their own (measured on OpenCode v2.1.4), where a group signal never
reaches them. So callers snapshot the descendants *before* stopping the child and hand
them here afterwards.
"""

from __future__ import annotations

import contextlib
import os
import signal
from collections.abc import Sequence


def kill_tree(pid: int, descendants: Sequence[int]) -> int:
    """SIGKILL `pid`'s process group, then every pid in `descendants` that is still
    alive. Returns how many of `descendants` were actually killed. Never raises: a
    process that is already gone (or not ours to signal) is simply skipped.
    """
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, signal.SIGKILL)
    killed = 0
    for victim in descendants:
        try:
            os.kill(victim, signal.SIGKILL)
        except ProcessLookupError, PermissionError:
            continue
        killed += 1
    return killed
