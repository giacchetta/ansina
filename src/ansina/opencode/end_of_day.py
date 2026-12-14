"""`DayCloser` — the end-of-day handoff and compaction. See issue #101 (M12, Daily
Autonomy Loop).

At `work_end` Ansina closes the working day by itself, on a clock, with no Heart
judgment in it: one run with the operator's `handoff_prompt` goes into the day's
session, then that session is compacted and marked `compacted` in `opencode_sessions`.
The next morning's kickoff forks the compacted session
(`OpencodeRunService.submit(..., use_daily_session=True)`), so yesterday's context
carries over natively and no summary text is ever copied.

**Every close is one `day_close` telemetry line** (`kind=opencode/`, written through
the run service so this module holds no writer): `compacted` or `closed`, the reason,
the handoff run's id and how long the compaction took. It is the only record of the
outcome in the corpus; the session row and the log line are the live ones.

**Failure still closes the day.** If the handoff run fails (refused, failed, timed
out, cancelled) or the compaction fails, the session is marked `closed` with the
reason in `close_detail`, the failure is logged, and the next kickoff starts a fresh
session with a note that no summary exists. Nothing is retried: a half-closed day must
never keep a session open into the next one.

Two things are deliberately *not* decided here:

- *Whether the Heart wants this.* It is a fixed time, not a tick decision, and it runs
  with the Heart disabled; only `[opencode.agenda] enabled` turns it on.
- *Which sessions are due.* `Agenda.day_has_ended` says a day is over once its
  `work_end` has passed (and forever after), so a daemon that was down at `work_end`
  closes the stale session when it comes back.

It never starts a handoff while any run is queued or running: a second prompt into a
session that is mid-turn would be indistinguishable from that turn's own end on the
event stream. The poll simply tries again, and after `work_end` the Heart can start
nothing new (the window is closed), so the wait is bounded by the runs already there.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import time
from typing import Protocol

import anyio.to_thread

from ansina.auth.clock import Clock, iso, utc_now
from ansina.config.settings import Settings
from ansina.errors import AnsinaError, OpencodeBusyError
from ansina.logging import get_logger
from ansina.opencode.agenda import Agenda
from ansina.opencode.daily_session import OpencodeSession, OpencodeSessionRepository
from ansina.opencode.events import CompactOutcome, RunRequest
from ansina.opencode.repository import OpencodeRun, OpencodeRunOrigin
from ansina.storage.database import Database

logger = get_logger(__name__)

# How often the closer looks for a day that has ended. A day closes within this long
# after `work_end`.
POLL_SECONDS = 30.0

# A failure message must never grow a row without limit.
_MAX_DETAIL_LENGTH = 500


class DayCloserTarget(Protocol):
    """What the closer needs from the executor — satisfied structurally by
    `ansina.opencode.service.OpencodeRunService`. No call carries free text other
    than the operator's own handoff prompt.
    """

    async def submit(
        self, request: RunRequest, *, origin: OpencodeRunOrigin
    ) -> OpencodeRun: ...

    async def wait_for(self, run_id: str) -> OpencodeRun | None: ...

    async def compact_session(self, session_id: str) -> CompactOutcome: ...

    def counts_by_status(self) -> dict[str, int]: ...

    def record_day_close(
        self,
        session_id: str,
        *,
        day: str,
        outcome: str,
        detail: str,
        handoff_run_id: str | None,
        compact_seconds: float | None,
    ) -> None: ...


class DayCloser:
    """Closes every ended day's session. `start()`/`stop()` own one background task;
    `close_due_days()` is the whole behaviour and is what tests drive directly.
    """

    def __init__(
        self,
        *,
        agenda: Agenda,
        sessions: OpencodeSessionRepository,
        target: DayCloserTarget,
        clock: Clock = utc_now,
        poll_seconds: float = POLL_SECONDS,
    ) -> None:
        self._agenda = agenda
        self._sessions = sessions
        self._target = target
        self._clock = clock
        self._poll_seconds = poll_seconds
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _loop(self) -> None:
        while True:
            try:
                await self.close_due_days()
            except Exception:
                # The loop must outlive any one bad pass (a database error, say).
                logger.exception("end of day: pass failed")
            await asyncio.sleep(self._poll_seconds)

    async def close_due_days(self) -> int:
        """Closes each active session whose day has ended, oldest first; returns how
        many were closed. Does nothing while the executor is busy.
        """
        closed = 0
        for session in await anyio.to_thread.run_sync(self._sessions.list_active):
            if not self._agenda.day_has_ended(session.day, self._clock()):
                continue
            if await self._executor_busy():
                return closed
            if await self._close(session):
                closed += 1
        return closed

    async def _executor_busy(self) -> bool:
        counts = await anyio.to_thread.run_sync(self._target.counts_by_status)
        return counts.get("queued", 0) + counts.get("running", 0) > 0

    async def _close(self, session: OpencodeSession) -> bool:
        """Handoff, then compact. `False` only when a run slot was not available (the
        queue filled between the idle check and the submit): the day stays open for
        the next pass. Every other failure closes the day.
        """
        try:
            run = await self._target.submit(
                RunRequest(
                    prompt=self._agenda.handoff(self._clock()),
                    session_id=session.id,
                ),
                origin=OpencodeRunOrigin.HANDOFF,
            )
        except OpencodeBusyError:
            return False
        except AnsinaError as exc:
            await self._fail(session, f"handoff run refused: {exc}")
            return True
        run_id = run.id

        finished = await self._target.wait_for(run_id)
        if finished is None or finished.status != "succeeded":
            ended = "is gone" if finished is None else f"ended {finished.status}"
            detail = finished.error_detail if finished is not None else ""
            reason = f": {detail}" if detail else ""
            await self._fail(
                session, f"handoff run {run_id} {ended}{reason}", handoff_run_id=run_id
            )
            return True

        compact_started = time.monotonic()
        compaction = await self._target.compact_session(session.id)
        compact_seconds = time.monotonic() - compact_started
        if not compaction.compacted:
            await self._fail(
                session,
                f"compaction failed: {compaction.error or 'unknown error'}",
                handoff_run_id=run_id,
                compact_seconds=compact_seconds,
            )
            return True

        await anyio.to_thread.run_sync(
            functools.partial(
                self._sessions.mark_compacted,
                session.id,
                compacted_at=iso(self._clock()),
            )
        )
        logger.info(
            "end of day: session compacted",
            extra={"day": session.day, "session_id": session.id},
        )
        self._target.record_day_close(
            session.id,
            day=session.day,
            outcome="compacted",
            detail="",
            handoff_run_id=run_id,
            compact_seconds=compact_seconds,
        )
        return True

    async def _fail(
        self,
        session: OpencodeSession,
        detail: str,
        *,
        handoff_run_id: str | None = None,
        compact_seconds: float | None = None,
    ) -> None:
        detail = detail[:_MAX_DETAIL_LENGTH]
        logger.warning(
            "end of day: the day closed without a summary",
            extra={"day": session.day, "session_id": session.id, "detail": detail},
        )
        await anyio.to_thread.run_sync(
            functools.partial(
                self._sessions.mark_closed,
                session.id,
                closed_at=iso(self._clock()),
                detail=detail,
            )
        )
        self._target.record_day_close(
            session.id,
            day=session.day,
            outcome="closed",
            detail=detail,
            handoff_run_id=handoff_run_id,
            compact_seconds=compact_seconds,
        )


class DayCloserFactory(Protocol):
    """The shape of `build_day_closer` (and any test double standing in for it) —
    `create_app`'s `day_closer_factory` parameter; `settings` is positional-only for
    the same reason as `OpencodeRunServiceFactory`'s.
    """

    def __call__(
        self, settings: Settings, /, *, db: Database, target: DayCloserTarget
    ) -> DayCloser | None: ...


def build_day_closer(
    settings: Settings, *, db: Database, target: DayCloserTarget
) -> DayCloser | None:
    """`None` unless `[opencode.agenda] enabled` (the same switch that gates the
    Heart's start); independent of `[heart]` and `[heart.tick] agenda_start`, since
    closing the day is Ansina's own step, not the Heart's.
    """
    if not settings.opencode.agenda.enabled:
        return None
    return DayCloser(
        agenda=Agenda.from_settings(settings.opencode),
        sessions=OpencodeSessionRepository(db),
        target=target,
    )
