"""`OpencodeRunService` — owns the queue/semaphore/background tasks that turn a
submitted `RunRequest` into a real `AgentRunner.run()` call, persisting every state
transition to `opencode_runs` and emitting every lifecycle event as telemetry. See
issue #77.

This is a new *kind* of object for this codebase: not a request-scoped repository
call, but a long-lived, stateful owner of concurrent background work — shaped like
`ansina.heart.tick.loop.TickLoop`'s `start()`/`stop()`/`is_healthy()` lifecycle, but
managing N concurrently in-flight per-run `asyncio.Task`s rather than one looped task.

**Telemetry before the route returns, enforced, not assumed**: `submit()` calls
`OpencodeTelemetryWriter.record_submitted()` synchronously, before it returns the
created `OpencodeRun` — never scheduled onto the background task — which is what
makes "every run produces a `submitted` telemetry line before the route returns" a
property this module's own code guarantees rather than an ordering convention the
caller has to get right.

`tool_call_count`/`permission_denied_count` on `opencode_runs` are counted for real
(issue #90) from each event's `ansina.opencode.events.tally`, written with the terminal
status. `event_count` (every classified line) and `parse_error_count`
(`RunOutcome.events_skipped` — lines that failed to parse, already tracked by the
runner itself) are populated the same way.
`intervention_count` is likewise reserved — populated only once a later Heart
intervention issue actually calls `pause_intake()`/a retry/nudge action against a
specific run.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import TYPE_CHECKING, Protocol

import anyio.to_thread

from ansina.auth.clock import iso, utc_now
from ansina.config.settings import AGENDA_NO_SUMMARY_NOTE, OpencodeSettings, Settings
from ansina.errors import (
    OpencodeBusyError,
    OpencodeIntakePausedError,
    OpencodeRunFailedError,
)
from ansina.logging import get_logger
from ansina.opencode.daily_session import (
    DailySessionService,
    OpencodeSessionRepository,
)
from ansina.opencode.events import CompactOutcome, RunRequest, RunStatus, tally
from ansina.opencode.interventions import (
    OpencodeAction,
    build_nudge_request,
    build_retry_request,
)
from ansina.opencode.preflight import build_opencode_service
from ansina.opencode.progress import RunProgress
from ansina.opencode.repository import (
    OpencodeRun,
    OpencodeRunOrigin,
    OpencodeRunRepository,
)
from ansina.opencode.telemetry import (
    OpencodeTelemetryWriter,
    build_opencode_telemetry_writer,
)

if TYPE_CHECKING:
    from ansina.opencode.events import RunEvent
    from ansina.opencode.runner import AgentRunner, OnEvent
    from ansina.storage.database import Database

# issue #79: runs eligible for `OpencodeAction.RETRY` — a run that never actually
# completed cleanly. `cancelled` is deliberately excluded: a cancellation is an
# operator/shutdown decision, not a failure the Heart should second-guess by
# resubmitting it.
_RETRYABLE_STATUSES = frozenset({"failed", "timeout"})

logger = get_logger(__name__)

Clock = Callable[[], datetime]

# `RunStatus` (the `AgentRunner` port's own terminal shape) -> `opencode_runs.status`
# (this table's own, slightly wider shape — it additionally has `queued`/`running`/
# `cancelled`, none of which `RunStatus` needs to represent since those three are
# never something `AgentRunner.run()` itself returns).
_TERMINAL_STATUS_BY_RUN_STATUS: dict[RunStatus, str] = {
    RunStatus.COMPLETED: "succeeded",
    RunStatus.FAILED: "failed",
    RunStatus.TIMEOUT: "timeout",
}


@dataclass(frozen=True, slots=True)
class RunningRunSnapshot:
    """One `running` run's own activity, for issue #78's `OpencodeStateSource`
    stalled-run detection — `started_at` (persisted, from `opencode_runs`) plus
    `last_event_at` (in-memory only, see `OpencodeRunService._last_event_at`'s own
    docstring; `None` when no event has arrived for this run yet, in which case the
    source falls back to `started_at`). Satisfies
    `heart.tick.sources.opencode_state.RunningRunState` structurally — this module
    never imports that one, the same "duck typing across the heart/opencode
    boundary" shape `TickStats`/`TickLoop` already establish.
    """

    id: str
    started_at: str | None
    last_event_at: str | None
    # Issue #103: the run's own progress (`ansina.opencode.progress.RunProgress`), read
    # live like `last_event_at`: the current identical-call streak and its tool, and
    # each tool's recent failure timestamps.
    identical_call_streak: int = 0
    identical_call_tool: str | None = None
    tool_failure_times: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    # Issue #104: tool calls made so far, the run's live size.
    tool_call_count: int = 0


@dataclass(frozen=True, slots=True)
class RecentOutcomeCounts:
    """`failed`/`timeout`/`permission_denied` counts over some recent window, plus
    `no_diff` (issue #103: Heart-started runs that succeeded having made no `edit`/
    `write` call) — satisfies `heart.tick.sources.opencode_state.OutcomeCounts`
    structurally, the same reasoning as `RunningRunSnapshot` above.
    """

    failed: int
    timeout: int
    permission_denied: int
    no_diff: int = 0


@dataclass(frozen=True, slots=True)
class _DailyStart:
    """How a daily run resolved its session (`_resolve_daily_session`).

    `request` is what to run. `record_day` is set when this run must create the day's
    session (its first event's session id is recorded against that day);
    `seeded_from` is the compacted session `request` forks, if any.
    """

    request: RunRequest
    record_day: str | None = None
    seeded_from: str | None = None


class OpencodeRunServiceFactory(Protocol):
    """The shape of `build_opencode_run_service` (and any test double standing in
    for it) — `create_app`'s `opencode_factory` parameter. A plain `Callable[...]`
    type alias can't express `db` as keyword-only under `mypy --strict`, the same
    `TickLoopFactory` (`ansina.heart.tick.loop`) reasoning — `settings` is marked
    positional-only (`/`) so an implementation's own parameter name for it needn't
    match this Protocol's.
    """

    def __call__(
        self, settings: Settings, /, *, db: Database
    ) -> OpencodeRunService | None: ...


class OpencodeRunService:
    """Submission, execution, cancellation, and the intake kill switch — the one
    object `app.state.opencode` holds.
    """

    def __init__(
        self,
        *,
        runner: AgentRunner,
        repository: OpencodeRunRepository,
        telemetry: OpencodeTelemetryWriter | None,
        settings: OpencodeSettings,
        clock: Clock = utc_now,
        daily_sessions: DailySessionService | None = None,
    ) -> None:
        self._runner = runner
        self._daily_sessions = daily_sessions
        self._repository = repository
        self._telemetry = telemetry
        self._settings = settings
        self._clock = clock
        self._intake_paused = settings.intake_paused_on_boot
        self._tasks: dict[str, asyncio.Task[None]] = {}
        # Issue #78: each currently-running run's own last-event timestamp, kept
        # *only* in memory — `opencode_runs` has no `last_event_at` column (that
        # issue's own AC explicitly ships no migration), and persisting a value
        # that's rewritten on every single `RunEvent` would be the wrong trade
        # anyway. Populated by `_execute`'s `on_event` closure, popped on that run's
        # own terminal transition (`_forget_last_event`) so this never grows
        # unbounded — the same per-run cleanup shape `_forget_task` already uses.
        self._last_event_at: dict[str, str] = {}
        # Issue #103: each running run's progress state, in memory only and dropped
        # with `_last_event_at` (`_forget_task`), for the same reason.
        self._progress: dict[str, RunProgress] = {}

    @property
    def repository(self) -> OpencodeRunRepository:
        """Read-only — lets a route (`GET /opencode/runs`, `GET /opencode/status`)
        query run state directly without this service growing a pass-through method
        for every repository read.
        """
        return self._repository

    # --- issue #78: the `OpencodeStateProbe` surface ---------------------------
    #
    # All three methods below are deliberately *synchronous*, unlike the rest of
    # this class: `heart.tick.snapshot.StateSnapshotSource.collect()` is a sync
    # Protocol, and `TickLoop.tick_once()` already offloads the *whole* snapshot
    # collection via `anyio.to_thread.run_sync` — so a probe method awaiting here
    # would be awaiting from inside a worker thread with no running event loop.
    # The same reasoning `DaemonStateSource`'s `HealthProbe`/`ReadinessProbe` calls
    # already rely on (`Database.is_healthy`/`Readiness.snapshot` are sync despite
    # living in an async app).

    def counts_by_status(self) -> dict[str, int]:
        return self._repository.counts_by_status()

    def running_runs(self) -> list[RunningRunSnapshot]:
        """Every currently-`running` row, each paired with this service's own
        in-memory `last_event_at` for that run id (`None` if no event has arrived
        yet — `OpencodeStateSource` falls back to `started_at` in that case).
        """
        snapshots: list[RunningRunSnapshot] = []
        for run in self._repository.list_running():
            progress = self._progress.get(run.id)
            snapshots.append(
                RunningRunSnapshot(
                    id=run.id,
                    started_at=run.started_at,
                    last_event_at=self._last_event_at.get(run.id),
                    identical_call_streak=(
                        progress.identical_call_streak if progress else 0
                    ),
                    identical_call_tool=(
                        progress.identical_call_tool if progress else None
                    ),
                    tool_failure_times=(
                        progress.tool_failure_times if progress else {}
                    ),
                    tool_call_count=progress.tool_calls if progress else 0,
                )
            )
        return snapshots

    def recent_retryable_runs(self, *, since: str) -> list[OpencodeRun]:
        """Issue #79: the read `DeterministicInterventionPolicy` scans for an
        `OpencodeAction.RETRY` candidate — synchronous, same reasoning as the
        three `OpencodeStateProbe` methods above (called from inside a worker
        thread the caller itself offloaded to, never from the event loop
        directly)."""
        return self._repository.recent_retryable_runs(since)

    def recent_outcome_counts(self, *, since: str) -> RecentOutcomeCounts:
        failed, timeout, permission_denied, no_diff = (
            self._repository.recent_outcome_counts(since)
        )
        return RecentOutcomeCounts(
            failed=failed,
            timeout=timeout,
            permission_denied=permission_denied,
            no_diff=no_diff,
        )

    @property
    def intake_paused(self) -> bool:
        return self._intake_paused

    def pause_intake(self) -> None:
        """The kill switch: `POST /opencode/intake/pause` today, a later issue's
        bounded Heart `pause_intake` intervention tomorrow — both call this exact
        method, per the issue's own "the kill switch ... calls through the same
        service method an operator calls" line. In-flight runs are unaffected; only
        `submit()` (new work) is refused while this is set.
        """
        self._intake_paused = True

    def resume_intake(self) -> None:
        self._intake_paused = False

    def is_healthy(self) -> bool:
        """Always `True` once constructed — unlike `HeartRuntime.is_healthy`/
        `Database.is_healthy`, there is no external dependency left to probe here:
        `build_opencode_service`'s own preflight already proved the binary/workspace/
        config/permission chain before this service was ever handed a runner. Feeds
        `Readiness` (`api/readiness.py`) the same `register("opencode", ...)` shape
        `heart`/`heart_tick` already use.
        """
        return True

    async def submit(
        self,
        request: RunRequest,
        *,
        retry_of: str | None = None,
        use_daily_session: bool = False,
        origin: OpencodeRunOrigin = OpencodeRunOrigin.MANUAL,
    ) -> OpencodeRun:
        """Validate, persist a `queued` row, emit the `submitted` telemetry line,
        then launch (and track) a background task that actually drives the run.
        Raises `OpencodeIntakePausedError` (409)/`OpencodeRunFailedError` (400, via
        the shared `ansina.request.invalid` code at the route layer)/
        `OpencodeBusyError` (429) — all three *before* any `opencode_runs` row is
        created, so a refusal never leaves a `queued` row sitting there.

        `retry_of` (issue #79) is `None` for every pre-#79 call site (the route) —
        `apply_intervention()`'s own `RETRY`/`NUDGE` branches below are the only
        callers that pass a value, recording which earlier run this one
        resubmits/continues via the already-reserved `opencode_runs.retry_of`
        column (see `0012_opencode_runs.sql`'s own "a later retry action's
        self-reference" comment).

        `use_daily_session` (issue #96) puts the run into today's persisted OpenCode
        session: `request.session_id` is filled from `DailySessionService` when one
        exists. When none does, the run creates it and `_execute` records its id from
        the first event that carries one. The day is fixed here, at submit time, so a
        run that straddles midnight is still recorded against the day it was
        submitted for. When today has no session, the run forks the previous day's if
        that one ended `compacted` (issue #101; the context carries natively and
        `opencode_sessions.seeded_from` records the parent), else it starts fresh
        and its prompt gains `AGENDA_NO_SUMMARY_NOTE` (when an earlier day exists).
        Passing it without a configured `DailySessionService`, or with
        a request that already names a session, is a programming error
        (`ValueError`), not a client one.

        `origin` (issue #99) records who started the run in `opencode_runs.origin`:
        `MANUAL` for the API (the default), `INTERVENTION` for the Heart's retry/
        nudge below, `AGENDA` for the Heart's gated start.
        """
        daily = (
            await self._resolve_daily_session(request)
            if use_daily_session
            else _DailyStart(request)
        )
        request = daily.request
        if self._intake_paused:
            raise OpencodeIntakePausedError(
                "opencode intake is paused — POST /opencode/intake/resume to "
                "accept new runs again"
            )
        if len(request.prompt) > self._settings.max_prompt_chars:
            raise OpencodeRunFailedError(
                f"request.prompt is {len(request.prompt)} chars, exceeding "
                f"opencode.max_prompt_chars={self._settings.max_prompt_chars}"
            )

        active = await anyio.to_thread.run_sync(self._repository.count_active)
        if active >= self._settings.queue_max_depth:
            raise OpencodeBusyError(
                f"opencode.queue_max_depth={self._settings.queue_max_depth} "
                "would be exceeded by admitting this run"
            )

        run = await anyio.to_thread.run_sync(
            functools.partial(
                self._repository.create,
                created_at=iso(self._clock()),
                prompt=request.prompt,
                # A fork's id only exists once the server has created it, so the row
                # records none: recording the parent would make a later nudge of
                # this run continue the compacted parent instead of the fork.
                session_id=None if daily.seeded_from else request.session_id,
                model=request.model,
                agent=request.agent,
                retry_of=retry_of,
                origin=origin,
            )
        )
        if self._telemetry is not None:
            self._telemetry.record_submitted(
                run.id, request.session_id, request, origin=origin.telemetry_value
            )

        task = asyncio.create_task(
            self._execute(
                run.id,
                request,
                record_session_day=daily.record_day,
                seeded_from=daily.seeded_from,
            )
        )
        self._tasks[run.id] = task
        task.add_done_callback(functools.partial(self._forget_task, run_id=run.id))
        return run

    async def _resolve_daily_session(self, request: RunRequest) -> _DailyStart:
        """Today's active session when there is one. Otherwise this run creates the
        day's session: as a fork of the previous day's if that is `compacted`, else
        fresh (with the no-summary note when an earlier day existed at all).
        """
        daily = self._daily_sessions
        if daily is None:
            raise ValueError("use_daily_session requires a DailySessionService")
        if request.session_id is not None or request.continue_last:
            raise ValueError(
                "use_daily_session is mutually exclusive with session_id/continue_last"
            )
        day = daily.today()
        session_id = await anyio.to_thread.run_sync(daily.session_for, day)
        if session_id is not None:
            return _DailyStart(replace(request, session_id=session_id))
        previous = await anyio.to_thread.run_sync(daily.previous_session, day)
        if previous is None:
            return _DailyStart(request, record_day=day)
        if previous.status == "compacted":
            return _DailyStart(
                replace(request, session_id=previous.id, fork=True),
                record_day=day,
                seeded_from=previous.id,
            )
        return _DailyStart(
            replace(request, prompt=f"{request.prompt}\n\n{AGENDA_NO_SUMMARY_NOTE}"),
            record_day=day,
        )

    def _record_daily_session(
        self, session_id: str, day: str, seeded_from: str | None
    ) -> None:
        """Called from the run's `on_event` callback, which must never throw into
        the runner: a failed write is logged and the run carries on (the next daily
        run simply finds no session and creates another). One small insert, once per
        day, so it runs inline rather than through a thread.
        """
        assert self._daily_sessions is not None
        try:
            self._daily_sessions.record_created(
                session_id, day=day, seeded_from=seeded_from
            )
        except sqlite3.Error:
            logger.exception(
                "daily session: could not record the session",
                extra={"day": day},
            )

    def _forget_task(self, _task: asyncio.Task[None], *, run_id: str) -> None:
        self._tasks.pop(run_id, None)
        # Issue #78: cleaned up here, not only on `_execute`'s own two "normal"
        # terminal paths — a done-callback fires on *every* way a task ends
        # (`CancelledError`, a clean return, or an exception `_execute` itself
        # doesn't catch), so this is the one place that's guaranteed to run
        # regardless, the same reasoning `self._tasks.pop` above already relies on.
        self._last_event_at.pop(run_id, None)
        self._progress.pop(run_id, None)

    async def _update_status(
        self,
        run_id: str,
        status: str,
        *,
        started_at: str | None = None,
        completed_at: str | None = None,
        exit_code: int | None = None,
        error_detail: str | None = None,
        event_count: int | None = None,
        parse_error_count: int | None = None,
        tool_call_count: int | None = None,
        permission_denied_count: int | None = None,
        edit_call_count: int | None = None,
        duration_seconds: float | None = None,
    ) -> OpencodeRun:
        """Offloads `OpencodeRunRepository.update_status()` — explicit, typed
        keyword params (rather than `**fields: Any`, which `mypy --strict`'s
        `disallow_any_explicit` refuses) matching the subset of that method's own
        signature `_execute` below ever actually passes.
        """
        return await anyio.to_thread.run_sync(
            functools.partial(
                self._repository.update_status,
                run_id,
                status,
                started_at=started_at,
                completed_at=completed_at,
                exit_code=exit_code,
                error_detail=error_detail,
                event_count=event_count,
                parse_error_count=parse_error_count,
                tool_call_count=tool_call_count,
                permission_denied_count=permission_denied_count,
                edit_call_count=edit_call_count,
                duration_seconds=duration_seconds,
            )
        )

    async def _execute(
        self,
        run_id: str,
        request: RunRequest,
        *,
        record_session_day: str | None = None,
        seeded_from: str | None = None,
    ) -> None:
        """Drives one run end to end: `running` -> `AgentRunner.run()` -> a terminal
        status. `asyncio.CancelledError` is caught *around the whole body*, not just
        the `run()` call — a cancellation delivered before the `running` transition
        even completes must still record `cancelled`, never leave a row stuck
        `queued` forever.

        `record_session_day` (issue #96) is set only for a daily run that must create
        its day's session: the first event carrying a session id is recorded, once,
        with `seeded_from` (the compacted session it forked, if any).
        """
        pending_day = record_session_day
        # The session this run's telemetry lines name: the requested one (`None` when
        # the run creates its session, the parent for a fork) until the first event
        # reveals the real one, then that — so a run's lines say where it ran.
        session_id = request.session_id
        start = self._clock()
        counters = {
            "event_count": 0,
            "tool_call_count": 0,
            "permission_denied_count": 0,
        }
        progress = self._progress.setdefault(run_id, RunProgress())
        try:
            await self._update_status(run_id, "running", started_at=iso(start))
            if self._telemetry is not None:
                self._telemetry.record_started(run_id, session_id)

            def on_event(event: RunEvent) -> None:
                nonlocal pending_day, session_id
                if event.session_id is not None:
                    session_id = event.session_id
                if pending_day is not None and event.session_id is not None:
                    day, pending_day = pending_day, None
                    self._record_daily_session(event.session_id, day, seeded_from)
                counters["event_count"] += 1
                tool_calls, denials = tally(event)
                counters["tool_call_count"] += tool_calls
                counters["permission_denied_count"] += denials
                # Issue #78: every event, classified or not, counts as activity —
                # `OpencodeStateSource`'s stalled-run detection cares whether the
                # child is still producing *anything*, not whether this codebase has
                # learned to classify it (`ansina.opencode.events`' lookup table
                # only knows what real captures justified).
                seen_at = iso(self._clock())
                self._last_event_at[run_id] = seen_at
                progress.observe(event, at=seen_at)
                if self._telemetry is not None:
                    self._telemetry.record_event(run_id, session_id, event)

            on_event_cb: OnEvent = on_event
            outcome = await self._runner.run(request, on_event_cb)
        except asyncio.CancelledError:
            duration = (self._clock() - start).total_seconds()
            if self._telemetry is not None:
                self._telemetry.record_cancelled(
                    run_id, session_id, duration_seconds=duration
                )
            await self._update_status(
                run_id,
                "cancelled",
                completed_at=iso(self._clock()),
                duration_seconds=duration,
                event_count=counters["event_count"],
                tool_call_count=counters["tool_call_count"],
                permission_denied_count=counters["permission_denied_count"],
                edit_call_count=progress.edit_calls,
            )
            raise

        if self._telemetry is not None:
            self._telemetry.record_outcome(run_id, session_id, outcome)
        await self._update_status(
            run_id,
            _TERMINAL_STATUS_BY_RUN_STATUS[outcome.status],
            completed_at=iso(self._clock()),
            exit_code=outcome.exit_code,
            error_detail=outcome.error or "",
            event_count=counters["event_count"],
            tool_call_count=counters["tool_call_count"],
            permission_denied_count=counters["permission_denied_count"],
            edit_call_count=progress.edit_calls,
            parse_error_count=outcome.events_skipped,
            duration_seconds=outcome.duration_seconds,
        )

    async def cancel(self, run_id: str) -> bool:
        """Cancels the in-flight task for `run_id`, if one exists, and waits for
        `_execute`'s own cancellation handling (above) to finish recording the
        `cancelled` outcome before returning. `False` if no task is currently
        tracked for this id — already terminal, or never existed; the route layer
        distinguishes those two by checking the repository directly.
        """
        task = self._tasks.get(run_id)
        if task is None:
            return False
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        return True

    async def wait_for(self, run_id: str) -> OpencodeRun | None:
        """The run's row once it has reached a terminal status: waits for its tracked
        task (without cancelling it should the *caller* be cancelled: `asyncio.wait`,
        not `await task`), then re-reads the row. `None` if the run does not exist.
        Returns at once for a run that is already terminal or never had a task here.
        """
        task = self._tasks.get(run_id)
        if task is not None:
            await asyncio.wait([task])
        return await anyio.to_thread.run_sync(self._repository.get, run_id)

    async def compact_session(self, session_id: str) -> CompactOutcome:
        """Compacts an OpenCode session through the runner; never raises (see
        `AgentRunner.compact`). The one call both `OpencodeAction.COMPACT` and the
        end-of-day step (`ansina.opencode.end_of_day`) make.
        """
        return await self._runner.compact(session_id)

    async def stop(self) -> None:
        """Lifespan shutdown: cancels every tracked task and waits for them, bounded
        by `[opencode] shutdown_timeout_seconds` — the issue's own AC ("no orphan
        opencode process survives a clean daemon exit"). Each task's own
        `OpencodeHttpRunner.run()` is what actually terminates->kills its child on
        cancellation (see that module's own `_finish`); this method's job is only to
        make sure every task is actually asked to do that, and given time to finish.
        """
        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            _done, pending = await asyncio.wait(
                tasks, timeout=self._settings.shutdown_timeout_seconds
            )
            if pending:
                logger.warning(
                    "opencode run service: tasks still pending after "
                    "shutdown_timeout_seconds, abandoning them",
                    extra={"pending_count": len(pending)},
                )

    async def apply_intervention(
        self, run_id: str | None, action: OpencodeAction
    ) -> tuple[str, str]:
        """The one seam `heart.tick.opencode_intervention_handler
        .OpencodeInterventionHandler` calls for every `OpencodeAction` except
        `ESCALATE_TO_BRAIN` (which the handler itself dispatches directly against
        a `BrainProvider` — this service has no such dependency and none is
        added for this issue). Signature is deliberately `(run_id: str | None,
        action: OpencodeAction)` and nothing else — issue #79's own structural
        safety test asserts no caller ever passes free-text/model-authored
        content through this method. `run_id` is `None` only for
        `OpencodeAction.PAUSE_INTAKE` when the policy found no single
        representative run — every other action always names a real run.

        Returns `(status, detail)` where `status` is one of `"applied"`/
        `"declined"`/`"unsupported"`/`"error"` — the exact string values of
        `ansina.heart.journal.OpencodeInterventionStatus`, returned as plain
        strings rather than that enum so this module (`ansina.opencode`) never
        imports `ansina.heart` (the same acyclic, heart-imports-down-into-
        opencode direction every other cross-package dependency in this codebase
        already takes — `heart.tick.brain_escalation_handler` -> `ansina.brain`,
        never the reverse). The caller converts via
        `OpencodeInterventionStatus(status)` before journaling.
        """
        if action is OpencodeAction.PAUSE_INTAKE:
            # The one action with no required run lookup — it's a global kill
            # switch, not a per-run mutation. `run_id`, when the policy supplied
            # one (a representative recently-failing run), still gets its own
            # `intervention_count` bumped for bookkeeping; `None` is legitimate
            # and simply skips that bump.
            self.pause_intake()
            session_id: str | None = None
            if run_id is not None:
                await anyio.to_thread.run_sync(
                    self._repository.increment_intervention_count, run_id
                )
                run = await anyio.to_thread.run_sync(self._repository.get, run_id)
                session_id = run.session_id if run is not None else None
            outcome = ("applied", "intake paused")
            if self._telemetry is not None:
                self._telemetry.record_intervention(
                    run_id, session_id, action, outcome[0], detail=outcome[1]
                )
            return outcome

        # Every other action always names a real, already-persisted run.
        assert run_id is not None
        run = await anyio.to_thread.run_sync(self._repository.get, run_id)
        if run is None:
            return ("error", f"run {run_id!r} not found")

        if action is OpencodeAction.RETRY:
            if run.status not in _RETRYABLE_STATUSES:
                return ("declined", f"run is {run.status!r}, not retryable")
            new_run = await self.submit(
                build_retry_request(run),
                retry_of=run.id,
                origin=OpencodeRunOrigin.INTERVENTION,
            )
            await anyio.to_thread.run_sync(
                self._repository.increment_intervention_count, run_id
            )
            detail = f"resubmitted as {new_run.id}"
            outcome = ("applied", detail)
        elif action is OpencodeAction.NUDGE:
            new_run = await self.submit(
                build_nudge_request(run),
                retry_of=run.id,
                origin=OpencodeRunOrigin.INTERVENTION,
            )
            await anyio.to_thread.run_sync(
                self._repository.increment_intervention_count, run_id
            )
            detail = f"nudged via new run {new_run.id}"
            outcome = ("applied", detail)
        elif action is OpencodeAction.COMPACT:
            if run.session_id is None:
                return ("declined", "run has no session to compact")
            compaction = await self.compact_session(run.session_id)
            await anyio.to_thread.run_sync(
                self._repository.increment_intervention_count, run_id
            )
            outcome = (
                ("applied", f"compacted session {run.session_id}")
                if compaction.compacted
                else ("error", compaction.error or "compaction failed")
            )
        else:  # pragma: no cover - ESCALATE_TO_BRAIN never reaches this method
            raise AssertionError(
                f"apply_intervention() does not handle {action!r} — "
                "ESCALATE_TO_BRAIN is dispatched by the handler directly"
            )

        if self._telemetry is not None:
            status, detail = outcome
            self._telemetry.record_intervention(
                run_id, run.session_id, action, status, detail=detail
            )
        return outcome

    def record_day_close(
        self,
        session_id: str,
        *,
        day: str,
        outcome: str,
        detail: str,
        handoff_run_id: str | None,
        compact_seconds: float | None,
    ) -> None:
        """A thin passthrough to `OpencodeTelemetryWriter.record_day_close` for
        `ansina.opencode.end_of_day.DayCloser`, which holds no writer of its own;
        a no-op when telemetry is disabled.
        """
        if self._telemetry is not None:
            self._telemetry.record_day_close(
                session_id,
                day=day,
                outcome=outcome,
                detail=detail,
                handoff_run_id=handoff_run_id,
                compact_seconds=compact_seconds,
            )

    def record_intervention_telemetry(
        self,
        run_id: str | None,
        action: OpencodeAction,
        outcome: str,
        *,
        detail: str,
        session_id: str | None = None,
    ) -> None:
        """A thin passthrough to `OpencodeTelemetryWriter.record_intervention` —
        the one seam `OpencodeAction.ESCALATE_TO_BRAIN` uses, since that action is
        dispatched by `heart.tick.opencode_intervention_handler
        .OpencodeInterventionHandler` directly against a `BrainProvider` (this
        service has no such dependency), never through `apply_intervention()`
        above. Keeps "every intervention emits the `intervention` telemetry
        line" true for *every* `OpencodeAction`, including the one this service
        never executes itself. A no-op when telemetry is disabled, the same
        `self._telemetry is not None` guard every other telemetry call site here
        already uses.
        """
        if self._telemetry is not None:
            self._telemetry.record_intervention(
                run_id, session_id, action, outcome, detail=detail
            )


def build_opencode_run_service(
    settings: Settings,
    *,
    db: Database,
    runner_factory: Callable[[Settings], AgentRunner | None] = build_opencode_service,
    telemetry_factory: Callable[
        [Settings], OpencodeTelemetryWriter | None
    ] = build_opencode_telemetry_writer,
) -> OpencodeRunService | None:
    """`None`-when-off, the same shape every other `Opencode*`/`Heart*`/`Brain*`
    factory in this codebase uses — `None` whenever either upstream factory returns
    `None` (in practice, whenever `[opencode] enabled` is `false`, or a failed
    preflight; `Settings._refuse_unobserved_executor` already guarantees
    `[opencode] enabled = true` implies `[telemetry] enabled = true`, so the
    telemetry factory returning `None` while the runner factory doesn't is
    unreachable through a real `Settings` tree — kept as defense in depth rather than
    assumed, the same posture `ansina.opencode.preflight.preflight`'s own redundant
    `telemetry.enabled` check already documents).
    """
    runner = runner_factory(settings)
    if runner is None:
        return None
    telemetry = telemetry_factory(settings)
    if telemetry is None:
        return None
    return OpencodeRunService(
        runner=runner,
        repository=OpencodeRunRepository(db),
        telemetry=telemetry,
        settings=settings.opencode,
        daily_sessions=DailySessionService(
            OpencodeSessionRepository(db), timezone=settings.opencode.zone
        ),
    )
