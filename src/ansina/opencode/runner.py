"""`AgentRunner` — the port every "Hands" executor adapter implements. See issue
#75. `OpencodeHttpRunner` (`ansina.opencode.http_runner`, issue #89) is the one
adapter: it drives the `opencode serve` Ansina supervises over HTTP. (The one-shot
`opencode run` CLI adapter that used to live here is gone, issue #107: every
non-`serve` `opencode` command is routed through OpenCode's own auto-started
background service, a process Ansina neither owns nor can stop.)

The load-bearing invariant, borrowed from `BrainProvider.stream()`
(`ansina.brain.provider`, itself borrowed from OpenClaw's `ApiProvider` —
`docs/architecture/blueprint.md` §1): once a run is genuinely under way, `run()`
never raises — `asyncio.CancelledError` is the one exception let through untouched,
the same `BaseBrainProvider._run` discipline. Every other failure (a refused
connection, a non-2xx answer, a timeout, an output-size cap) resolves into a
terminal `RunOutcome` instead.

Two narrow exceptions to the never-raises rule happen at the very top of `run()`,
before anything is sent — an *admission-control* phase, not a run outcome:
`OpencodeRunFailedError` (the request itself is rejected, e.g. an oversized
prompt) and `OpencodeBusyError` (`[opencode]
queue_max_depth` would be exceeded) — the one case issue #75's own acceptance
criteria describe as refused "at the port."
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol, runtime_checkable

from ansina.opencode.events import CompactOutcome, RunEvent, RunOutcome, RunRequest

OnEvent = Callable[[RunEvent], None]


@runtime_checkable
class AgentRunner(Protocol):
    """The port. Structural, like `HeartRuntime`/`BrainProvider` — speaks only
    in `RunRequest`/`RunEvent`/`RunOutcome`, never argv/pids/stdout, so a new
    adapter is a pure append with no change to a caller of this Protocol.
    """

    async def run(self, request: RunRequest, on_event: OnEvent) -> RunOutcome:
        """Never raises once a run is under way — see module docstring for the
        narrow admission-control exceptions that may raise before that point, and
        for the one exception (`asyncio.CancelledError`) let through at any point.

        `on_event` is called synchronously, from this coroutine, once per
        classified line, as each line arrives — never batched until exit,
        and never called from any thread other than the one `run()` itself
        is running on.
        """
        ...

    async def compact(self, session_id: str) -> CompactOutcome:
        """Compacts `session_id`'s history and waits for the result (issue #101).
        Resolves to a `CompactOutcome` for every failure (a refused connection, a
        non-2xx answer, a failed or timed-out compaction); only
        `asyncio.CancelledError` escapes. Takes no admission slot: it is one
        bounded model call, not a run.
        """
        ...
