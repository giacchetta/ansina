"""`DayCloser` (issue #101): the end-of-day handoff and compaction.

Two layers: a scripted `DayCloserTarget` pins each decision (when a day is due, what
counts as a failure, what is recorded), and one real `OpencodeRunService` over a
scripted runner proves the whole day end to end, including that the next morning's
kickoff forks what the closer compacted.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import UTC, datetime

import pytest

from ansina.config.settings import (
    AGENDA_NO_SUMMARY_NOTE,
    OpencodeAgendaSettings,
    OpencodeSettings,
    Settings,
    TelemetrySettings,
)
from ansina.errors import OpencodeBusyError, OpencodeIntakePausedError
from ansina.opencode.agenda import Agenda
from ansina.opencode.daily_session import (
    DailySessionService,
    OpencodeSession,
    OpencodeSessionRepository,
)
from ansina.opencode.end_of_day import DayCloser, build_day_closer
from ansina.opencode.events import (
    CompactOutcome,
    RunEvent,
    RunEventType,
    RunOutcome,
    RunRequest,
    RunStatus,
)
from ansina.opencode.repository import (
    OpencodeRun,
    OpencodeRunOrigin,
    OpencodeRunRepository,
)
from ansina.opencode.runner import OnEvent
from ansina.opencode.service import OpencodeRunService
from ansina.storage.database import Database

_DAY = "2026-05-04"  # a Monday
_AFTER_WORK_END = datetime(2026, 5, 4, 18, 0, 5, tzinfo=UTC)
_BEFORE_WORK_END = datetime(2026, 5, 4, 17, 59, tzinfo=UTC)


class _Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def _agenda() -> Agenda:
    return Agenda.from_settings(
        OpencodeSettings(
            timezone="UTC",
            agenda=OpencodeAgendaSettings.model_validate(
                {
                    "enabled": True,
                    "work_start": "09:00",
                    "work_end": "18:00",
                    "kickoff_prompt": "Kick off {date}.",
                    "continue_prompt": "Continue.",
                    "handoff_prompt": "Hand off {weekday} {date}.",
                }
            ),
        )
    )


def _run(
    run_id: str = "run_1", *, status: str = "succeeded", detail: str = ""
) -> OpencodeRun:
    return OpencodeRun(
        id=run_id,
        created_at="x",
        started_at=None,
        completed_at=None,
        status=status,
        session_id=None,
        prompt="p",
        model=None,
        agent=None,
        exit_code=None,
        error_detail=detail,
        event_count=0,
        tool_call_count=0,
        permission_denied_count=0,
        parse_error_count=0,
        prompt_tokens=None,
        completion_tokens=None,
        duration_seconds=None,
        retry_of=None,
        intervention_count=0,
    )


class _Target:
    """A scripted `DayCloserTarget`; `calls` records the order of what was asked."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.requests: list[RunRequest] = []
        self.origins: list[OpencodeRunOrigin] = []
        self.counts: dict[str, int] = {}
        self.submit_error: Exception | None = None
        self.finished: OpencodeRun | None = _run()
        self.compaction = CompactOutcome(True)
        self.day_closes: list[dict[str, object]] = []

    def record_day_close(self, session_id: str, **fields: object) -> None:
        self.day_closes.append({"session_id": session_id, **fields})

    async def submit(
        self, request: RunRequest, *, origin: OpencodeRunOrigin
    ) -> OpencodeRun:
        self.calls.append("submit")
        if self.submit_error is not None:
            raise self.submit_error
        self.requests.append(request)
        self.origins.append(origin)
        return _run()

    async def wait_for(self, run_id: str) -> OpencodeRun | None:
        self.calls.append("wait_for")
        return self.finished

    async def compact_session(self, session_id: str) -> CompactOutcome:
        self.calls.append(f"compact {session_id}")
        return self.compaction

    def counts_by_status(self) -> dict[str, int]:
        return self.counts


def _closer(
    db: Database, target: _Target, clock: _Clock | None = None
) -> tuple[DayCloser, OpencodeSessionRepository, _Clock]:
    clock = clock or _Clock(_AFTER_WORK_END)
    sessions = OpencodeSessionRepository(db)
    closer = DayCloser(
        agenda=_agenda(),
        sessions=sessions,
        target=target,
        clock=clock,
        poll_seconds=0.005,
    )
    return closer, sessions, clock


def _session(
    sessions: OpencodeSessionRepository, day: str = _DAY, sid: str = "ses_1"
) -> None:
    sessions.create(session_id=sid, day=day, created_at="2026-05-04T09:00:00Z")


def _stored(sessions: OpencodeSessionRepository, day: str = _DAY) -> OpencodeSession:
    stored = sessions.get_for_day(day)
    assert stored is not None
    return stored


# --- the happy path -----------------------------------------------------------------


async def test_a_day_that_has_ended_gets_a_handoff_then_a_compaction(
    db: Database,
) -> None:
    target = _Target()
    closer, sessions, _ = _closer(db, target)
    _session(sessions)

    assert await closer.close_due_days() == 1

    assert target.calls == ["submit", "wait_for", "compact ses_1"]
    (request,) = target.requests
    assert request.session_id == "ses_1"
    assert request.prompt == "Hand off Monday 2026-05-04."
    assert (request.fork, request.continue_last) == (False, False)
    assert target.origins == [OpencodeRunOrigin.HANDOFF]
    stored = _stored(sessions)
    assert stored.status == "compacted"
    assert stored.compacted_at == "2026-05-04T18:00:05.000Z"
    (close,) = target.day_closes
    compact_seconds = close.pop("compact_seconds")
    assert isinstance(compact_seconds, float) and compact_seconds >= 0
    assert close == {
        "session_id": "ses_1",
        "day": _DAY,
        "outcome": "compacted",
        "detail": "",
        "handoff_run_id": "run_1",
    }


async def test_a_day_still_in_progress_is_left_alone(db: Database) -> None:
    target = _Target()
    closer, sessions, _ = _closer(db, target, _Clock(_BEFORE_WORK_END))
    _session(sessions)

    assert await closer.close_due_days() == 0

    assert target.calls == []
    assert _stored(sessions).status == "active"


async def test_nothing_to_close_does_nothing(db: Database) -> None:
    target = _Target()
    closer, _, _ = _closer(db, target)

    assert await closer.close_due_days() == 0
    assert target.calls == []


async def test_an_already_ended_session_is_never_closed_twice(db: Database) -> None:
    target = _Target()
    closer, sessions, _ = _closer(db, target)
    _session(sessions)
    await closer.close_due_days()
    target.calls.clear()

    assert await closer.close_due_days() == 0
    assert target.calls == []


async def test_a_daemon_that_was_down_closes_every_stale_day_oldest_first(
    db: Database,
) -> None:
    target = _Target()
    closer, sessions, clock = _closer(db, target)
    _session(sessions, "2026-05-04", "ses_mon")
    _session(sessions, "2026-05-05", "ses_tue")
    clock.now = datetime(2026, 5, 7, 8, 0, tzinfo=UTC)  # Thursday morning

    assert await closer.close_due_days() == 2

    assert target.calls == [
        "submit",
        "wait_for",
        "compact ses_mon",
        "submit",
        "wait_for",
        "compact ses_tue",
    ]


# --- the executor must be idle ------------------------------------------------------


@pytest.mark.parametrize("busy", ["queued", "running"])
async def test_a_busy_executor_defers_the_handoff(db: Database, busy: str) -> None:
    target = _Target()
    target.counts = {busy: 1, "succeeded": 4}
    closer, sessions, _ = _closer(db, target)
    _session(sessions)

    assert await closer.close_due_days() == 0

    assert target.calls == []
    assert _stored(sessions).status == "active"
    target.counts = {"succeeded": 5}
    assert await closer.close_due_days() == 1


async def test_a_full_queue_at_submit_retries_on_the_next_pass(db: Database) -> None:
    target = _Target()
    target.submit_error = OpencodeBusyError("queue full")
    closer, sessions, _ = _closer(db, target)
    _session(sessions)

    assert await closer.close_due_days() == 0
    assert _stored(sessions).status == "active"

    target.submit_error = None
    assert await closer.close_due_days() == 1
    assert _stored(sessions).status == "compacted"


# --- a failure still closes the day -------------------------------------------------


async def test_a_refused_handoff_closes_the_day_without_compacting(
    db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    target = _Target()
    target.submit_error = OpencodeIntakePausedError("intake is paused")
    closer, sessions, _ = _closer(db, target)
    _session(sessions)

    with caplog.at_level(logging.WARNING):
        assert await closer.close_due_days() == 1

    stored = _stored(sessions)
    assert stored.status == "closed"
    assert stored.close_detail == "handoff run refused: intake is paused"
    assert stored.closed_at == "2026-05-04T18:00:05.000Z"
    assert stored.compacted_at is None
    assert target.calls == ["submit"]
    assert "the day closed without a summary" in caplog.text


@pytest.mark.parametrize("status", ["failed", "timeout", "cancelled"])
async def test_a_handoff_run_that_did_not_succeed_closes_the_day(
    db: Database, status: str
) -> None:
    target = _Target()
    target.finished = _run(status=status, detail="model said no")
    closer, sessions, _ = _closer(db, target)
    _session(sessions)

    assert await closer.close_due_days() == 1

    stored = _stored(sessions)
    assert stored.status == "closed"
    assert stored.close_detail == f"handoff run run_1 ended {status}: model said no"
    assert target.calls == ["submit", "wait_for"]


async def test_a_handoff_run_that_ended_without_a_reason_names_only_its_status(
    db: Database,
) -> None:
    target = _Target()
    target.finished = _run(status="cancelled")
    closer, sessions, _ = _closer(db, target)
    _session(sessions)

    await closer.close_due_days()

    assert _stored(sessions).close_detail == "handoff run run_1 ended cancelled"


async def test_a_handoff_run_that_vanished_closes_the_day(db: Database) -> None:
    target = _Target()
    target.finished = None
    closer, sessions, _ = _closer(db, target)
    _session(sessions)

    await closer.close_due_days()

    assert _stored(sessions).close_detail == "handoff run run_1 is gone"


async def test_a_failed_compaction_closes_the_day(db: Database) -> None:
    target = _Target()
    target.compaction = CompactOutcome(False, "opencode compaction failed: no model")
    closer, sessions, _ = _closer(db, target)
    _session(sessions)

    assert await closer.close_due_days() == 1

    stored = _stored(sessions)
    assert stored.status == "closed"
    assert stored.close_detail == (
        "compaction failed: opencode compaction failed: no model"
    )
    assert stored.compacted_at is None


async def test_a_failed_compaction_with_no_reason_is_still_explained(
    db: Database,
) -> None:
    target = _Target()
    target.compaction = CompactOutcome(False)
    closer, sessions, _ = _closer(db, target)
    _session(sessions)

    await closer.close_due_days()

    assert _stored(sessions).close_detail == "compaction failed: unknown error"


async def test_a_long_failure_reason_is_capped(db: Database) -> None:
    target = _Target()
    target.compaction = CompactOutcome(False, "x" * 5000)
    closer, sessions, _ = _closer(db, target)
    _session(sessions)

    await closer.close_due_days()

    assert len(_stored(sessions).close_detail) == 500


# --- the background loop ------------------------------------------------------------


async def _eventually(predicate: Callable[[], bool]) -> None:
    for _ in range(400):
        if predicate():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("condition never became true")


async def test_the_loop_closes_a_day_once_work_end_passes(db: Database) -> None:
    target = _Target()
    closer, sessions, clock = _closer(db, target, _Clock(_BEFORE_WORK_END))
    _session(sessions)

    await closer.start()
    await closer.start()  # idempotent: still one task
    await asyncio.sleep(0.02)
    assert _stored(sessions).status == "active"

    clock.now = _AFTER_WORK_END
    await _eventually(lambda: _stored(sessions).status == "compacted")
    await closer.stop()
    await closer.stop()  # idempotent


async def test_a_failing_pass_does_not_kill_the_loop(
    db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    target = _Target()
    closer, sessions, _ = _closer(db, target)
    _session(sessions)
    broken = {"left": 1}
    real = target.counts_by_status

    def flaky() -> dict[str, int]:
        if broken["left"]:
            broken["left"] -= 1
            raise RuntimeError("database is locked")
        return real()

    target.counts_by_status = flaky  # type: ignore[method-assign]

    with caplog.at_level(logging.ERROR):
        await closer.start()
        await _eventually(lambda: _stored(sessions).status == "compacted")
    await closer.stop()

    assert "end of day: pass failed" in caplog.text


async def test_stopping_mid_handoff_leaves_the_day_open_for_the_next_boot(
    db: Database,
) -> None:
    target = _Target()
    waiting = asyncio.Event()

    async def never_finishes(run_id: str) -> OpencodeRun | None:
        waiting.set()
        await asyncio.Event().wait()
        return None

    target.wait_for = never_finishes  # type: ignore[method-assign]
    closer, sessions, _ = _closer(db, target)
    _session(sessions)

    await closer.start()
    await waiting.wait()
    await closer.stop()

    assert _stored(sessions).status == "active"


# --- the factory --------------------------------------------------------------------


def _settings(*, enabled: bool) -> Settings:
    return Settings(
        telemetry=TelemetrySettings(enabled=True),
        opencode=OpencodeSettings(
            enabled=True,
            agenda=OpencodeAgendaSettings.model_validate(
                {
                    "enabled": enabled,
                    "kickoff_prompt": "k",
                    "continue_prompt": "c",
                    "handoff_prompt": "h",
                }
            ),
        ),
    )


def test_the_factory_builds_a_closer_only_for_an_enabled_agenda(db: Database) -> None:
    assert build_day_closer(_settings(enabled=False), db=db, target=_Target()) is None
    assert isinstance(
        build_day_closer(_settings(enabled=True), db=db, target=_Target()), DayCloser
    )


# --- a whole day, with the real run service -----------------------------------------


def _event(session_id: str) -> RunEvent:
    return RunEvent(
        type=RunEventType.OTHER,
        raw_type="session.text.ended",
        payload="{}",
        sequence=0,
        session_id=session_id,
    )


class _Runner:
    """Plays OpenCode: each fresh or forked session gets a new id, a run into an
    existing session reports that session, and `compact()` is scripted.
    """

    def __init__(self) -> None:
        self.requests: list[RunRequest] = []
        self.compacted: list[str] = []
        self.compact_outcome = CompactOutcome(True)
        self.run_status = RunStatus.COMPLETED
        self._next = 0

    async def run(self, request: RunRequest, on_event: OnEvent) -> RunOutcome:
        self.requests.append(request)
        if request.session_id is None or request.fork:
            self._next += 1
            session_id = f"ses_{self._next}"
        else:
            session_id = request.session_id
        on_event(_event(session_id))
        return RunOutcome(
            status=self.run_status,
            exit_code=0,
            events_emitted=1,
            events_skipped=0,
            duration_seconds=0.1,
            error=None if self.run_status is RunStatus.COMPLETED else "boom",
        )

    async def compact(self, session_id: str) -> CompactOutcome:
        self.compacted.append(session_id)
        return self.compact_outcome


def _wire(
    db: Database, clock: _Clock, runner: _Runner
) -> tuple[OpencodeRunService, DayCloser, OpencodeSessionRepository]:
    sessions = OpencodeSessionRepository(db)
    service = OpencodeRunService(
        runner=runner,
        repository=OpencodeRunRepository(db),
        telemetry=None,
        settings=OpencodeSettings(enabled=True),
        clock=clock,
        daily_sessions=DailySessionService(sessions, clock=clock),
    )
    closer = DayCloser(agenda=_agenda(), sessions=sessions, target=service, clock=clock)
    return service, closer, sessions


async def _kickoff(service: OpencodeRunService) -> OpencodeRun:
    run = await service.submit(
        RunRequest(prompt="Kick off."),
        use_daily_session=True,
        origin=OpencodeRunOrigin.AGENDA,
    )
    finished = await service.wait_for(run.id)
    assert finished is not None
    return finished


async def test_a_whole_day_compacts_and_the_next_morning_forks_it(
    db: Database,
) -> None:
    clock = _Clock(datetime(2026, 5, 4, 9, 0, tzinfo=UTC))
    runner = _Runner()
    service, closer, sessions = _wire(db, clock, runner)

    await _kickoff(service)  # Monday morning: creates ses_1
    clock.now = _AFTER_WORK_END
    assert await closer.close_due_days() == 1

    monday = _stored(sessions, "2026-05-04")
    assert (monday.id, monday.status) == ("ses_1", "compacted")
    handoff = runner.requests[-1]
    assert (handoff.session_id, handoff.prompt) == (
        "ses_1",
        "Hand off Monday 2026-05-04.",
    )
    assert runner.compacted == ["ses_1"]

    clock.now = datetime(2026, 5, 5, 9, 0, tzinfo=UTC)
    await _kickoff(service)  # Tuesday morning

    tuesday_request = runner.requests[-1]
    assert (tuesday_request.session_id, tuesday_request.fork) == ("ses_1", True)
    assert tuesday_request.prompt == "Kick off."
    tuesday = _stored(sessions, "2026-05-05")
    assert (tuesday.id, tuesday.seeded_from, tuesday.status) == (
        "ses_2",
        "ses_1",
        "active",
    )


async def test_a_failed_handoff_closes_the_day_and_the_next_one_starts_fresh(
    db: Database,
) -> None:
    clock = _Clock(datetime(2026, 5, 4, 9, 0, tzinfo=UTC))
    runner = _Runner()
    service, closer, sessions = _wire(db, clock, runner)
    await _kickoff(service)
    runner.run_status = RunStatus.FAILED
    clock.now = _AFTER_WORK_END

    assert await closer.close_due_days() == 1

    monday = _stored(sessions, "2026-05-04")
    assert monday.status == "closed"
    assert monday.close_detail.startswith("handoff run ")
    assert "ended failed: boom" in monday.close_detail
    assert runner.compacted == []

    runner.run_status = RunStatus.COMPLETED
    clock.now = datetime(2026, 5, 5, 9, 0, tzinfo=UTC)
    await _kickoff(service)

    tuesday_request = runner.requests[-1]
    assert (tuesday_request.session_id, tuesday_request.fork) == (None, False)
    assert tuesday_request.prompt == f"Kick off.\n\n{AGENDA_NO_SUMMARY_NOTE}"
    assert _stored(sessions, "2026-05-05").seeded_from is None


async def test_a_failed_compaction_closes_the_day_and_the_next_one_starts_fresh(
    db: Database,
) -> None:
    clock = _Clock(datetime(2026, 5, 4, 9, 0, tzinfo=UTC))
    runner = _Runner()
    runner.compact_outcome = CompactOutcome(False, "no model")
    service, closer, sessions = _wire(db, clock, runner)
    await _kickoff(service)
    clock.now = _AFTER_WORK_END

    await closer.close_due_days()

    assert _stored(sessions, "2026-05-04").close_detail == "compaction failed: no model"
    clock.now = datetime(2026, 5, 5, 9, 0, tzinfo=UTC)
    await _kickoff(service)
    assert AGENDA_NO_SUMMARY_NOTE in runner.requests[-1].prompt


# --- the day_close telemetry line -----------------------------------------------------


async def test_a_refused_handoff_reports_a_closed_day_with_no_run_and_no_compaction(
    db: Database,
) -> None:
    target = _Target()
    target.submit_error = OpencodeIntakePausedError("intake is paused")
    closer, sessions, _ = _closer(db, target)
    _session(sessions)

    await closer.close_due_days()

    assert target.day_closes == [
        {
            "session_id": "ses_1",
            "day": _DAY,
            "outcome": "closed",
            "detail": "handoff run refused: intake is paused",
            "handoff_run_id": None,
            "compact_seconds": None,
        }
    ]


async def test_a_failed_handoff_run_reports_its_id_but_no_compaction_time(
    db: Database,
) -> None:
    target = _Target()
    target.finished = _run(status="failed", detail="boom")
    closer, sessions, _ = _closer(db, target)
    _session(sessions)

    await closer.close_due_days()

    (close,) = target.day_closes
    assert (close["outcome"], close["handoff_run_id"], close["compact_seconds"]) == (
        "closed",
        "run_1",
        None,
    )


async def test_a_failed_compaction_reports_how_long_it_took(db: Database) -> None:
    target = _Target()
    target.compaction = CompactOutcome(False, "no model")
    closer, sessions, _ = _closer(db, target)
    _session(sessions)

    await closer.close_due_days()

    (close,) = target.day_closes
    assert close["outcome"] == "closed"
    assert close["handoff_run_id"] == "run_1"
    assert isinstance(close["compact_seconds"], float)


async def test_a_deferred_day_reports_nothing(db: Database) -> None:
    target = _Target()
    target.counts = {"running": 1}
    closer, sessions, _ = _closer(db, target)
    _session(sessions)

    await closer.close_due_days()

    assert target.day_closes == []
