"""Shared subprocess primitives for any Ansina subsystem that spawns and
supervises a child process — see `handles.py`'s own module docstring.
"""

from ansina.process.handles import (
    ProcessHandle,
    Sleeper,
    Spawner,
    spawn_subprocess,
)

__all__ = [
    "ProcessHandle",
    "Sleeper",
    "Spawner",
    "spawn_subprocess",
]
