"""`AdmissionGate` — the admission control every `AgentRunner` adapter shares.

Extracted from the original CLI runner (issue #75, since removed by #107) when
`OpencodeHttpRunner` (issue #89) arrived, so "how many runs may be in flight, and
how many may wait" is one implementation rather than two that could drift apart.

`max_concurrent_runs` bounds how many runs may actually be executing at once (an
`asyncio.Semaphore`); `queue_max_depth` bounds the total number admitted at all —
waiting on that semaphore or already running. The depth check happens *before* the
semaphore is acquired, so a caller that would push the backlog past the configured
depth is refused immediately (`OpencodeBusyError`) rather than queued unboundedly.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from ansina.config.settings import OpencodeSettings
from ansina.errors import OpencodeBusyError, OpencodeRunFailedError


def check_prompt_size(prompt: str, settings: OpencodeSettings) -> None:
    """Rejects an oversized prompt synchronously, before any run state exists."""
    if len(prompt) > settings.max_prompt_chars:
        raise OpencodeRunFailedError(
            f"request.prompt is {len(prompt)} chars, exceeding "
            f"opencode.max_prompt_chars={settings.max_prompt_chars}"
        )


class AdmissionGate:
    def __init__(self, settings: OpencodeSettings) -> None:
        self._queue_max_depth = settings.queue_max_depth
        self._semaphore = asyncio.Semaphore(settings.max_concurrent_runs)
        self._lock = asyncio.Lock()
        self._admitted = 0

    @asynccontextmanager
    async def slot(self) -> AsyncIterator[None]:
        """Raises `OpencodeBusyError` when the backlog is full; otherwise holds one
        admission, and one concurrency permit once it is free, for the block.
        """
        async with self._lock:
            if self._admitted >= self._queue_max_depth:
                raise OpencodeBusyError(
                    f"opencode.queue_max_depth={self._queue_max_depth} "
                    "would be exceeded by admitting this run"
                )
            self._admitted += 1
        try:
            async with self._semaphore:
                yield
        finally:
            async with self._lock:
                self._admitted -= 1
