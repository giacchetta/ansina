from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import sqlite3
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

import pytest

from ansina.config.settings import (
    AGENDA_NO_SUMMARY_NOTE,
    OpencodeSettings,
    Settings,
    TelemetrySettings,
)
from ansina.errors import (
    OpencodeBusyError,
    OpencodeIntakePausedError,
    OpencodeRunFailedError,
)
from ansina.opencode.daily_session import (
    DailySessionService,
    OpencodeSessionRepository,
)
from ansina.opencode.events import (
    CompactOutcome,
    RunEvent,
    RunEventType,
    RunOutcome,
    RunRequest,
    RunStatus,
    parse_run_event,
)
from ansina.opencode.interventions import OpencodeAction
from ansina.opencode.repository import OpencodeRunOrigin, OpencodeRunRepository
from ansina.opencode.service import OpencodeRunService, build_opencode_run_service
from ansina.opencode.telemetry import OpencodeTelemetryWriter
from ansina.storage.database import Database
from ansina.storage.migrator import run_migrations
from ansina.telemetry.rotation import SpooledRotatingWriter

if TYPE_CHECKING:
    from ansina.opencode.runner import OnEvent


def _opencode_settings(**kwargs: object) -> OpencodeSettings:
    kwargs.setdefault("enabled", True)
    return OpencodeSettings(**kwargs)  # type: ignore[arg-type]


def _telemetry_writer(tmp_path: Path) -> OpencodeTelemetryWriter:
    writer = SpooledRotatingWriter(
        spool_dir=tmp_path,
        file_prefix="opencode",
        max_file_bytes=10_000_000,
        max_spool_bytes=10_000_000,
        retention_hours=24.0,
    )
    return OpencodeTelemetryWriter(writer=writer, max_line_bytes=65_536)


def _read_lines(tmp_path: Path) -> list[dict[str, object]]:
    active = tmp_path / "opencode.jsonl"
    if not active.exists():
        return []
    return [json.loads(line) for line in active.read_text().splitlines()]


async def _wait_until(predicate: Callable[[], bool], *, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"condition never became true within {timeout}s")


class _FakeAgentRunner:
    """A scripted `AgentRunner` — emits a fixed event sequence, then returns a
    fixed `RunOutcome`, or hangs/ignores cancellation, depending on construction.
    """

    def __init__(
        self,
        *,
        events: list[RunEvent] | None = None,
        outcome: RunOutcome | None = None,
    ) -> None:
        self.events = events or []
        self.outcome = outcome or RunOutcome(
            status=RunStatus.COMPLETED,
            exit_code=0,
            events_emitted=len(self.events),
            events_skipped=0,
            duration_seconds=0.1,
        )
        self.calls: list[RunRequest] = []
        self.compact_outcome = CompactOutcome(True)
        self.compact_calls: list[str] = []

    async def run(self, request: RunRequest, on_event: OnEvent) -> RunOutcome:
        self.calls.append(request)
        for event in self.events:
            on_event(event)
        return self.outcome

    async def compact(self, session_id: str) -> CompactOutcome:
        self.compact_calls.append(session_id)
        return self.compact_outcome


class _HangingAgentRunner:
    """Never returns on its own — `run()` blocks on an `asyncio.Event` that only
    a real cancellation (letting `CancelledError` propagate through `await`)
    interrupts. Used to exercise `OpencodeRunService.cancel()`/`stop()` against a
    genuinely in-flight run.
    """

    def __init__(self) -> None:
        self.started = asyncio.Event()

    async def run(self, request: RunRequest, on_event: OnEvent) -> RunOutcome:
        self.started.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable — only ever cancelled, never finishes")


class _RunnerThatEmitsThenHangs:
    """Emits one event (so `on_event` fires at least once), then hangs the same
    way `_HangingAgentRunner` does — lets a test observe `last_event_at` while the
    run is still genuinely `running`, before it's ever cancelled/completed.
    """

    def __init__(self) -> None:
        self.started = asyncio.Event()

    async def run(self, request: RunRequest, on_event: OnEvent) -> RunOutcome:
        on_event(
            RunEvent(type=RunEventType.OTHER, raw_type="x", payload="{}", sequence=0)
        )
        self.started.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable — only ever cancelled, never finishes")


class _RunnerThatEmitsEventsThenHangs:
    """Emits the given events, then hangs — lets a test read the run's live progress
    while it is still genuinely `running`."""

    def __init__(self, events: list[RunEvent]) -> None:
        self.events = events
        self.started = asyncio.Event()

    async def run(self, request: RunRequest, on_event: OnEvent) -> RunOutcome:
        for event in self.events:
            on_event(event)
        self.started.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable — only ever cancelled, never finishes")


def _tool_event(raw_type: str, sequence: int, **data: object) -> RunEvent:
    """A real `RunEvent`, parsed the way the runner parses one."""
    event = parse_run_event(
        json.dumps({"type": raw_type, "data": data}),
        max_event_bytes=65_536,
        sequence=sequence,
    )
    assert event is not None
    return event


def _server_call_events(
    call_id: str, name: str, arguments: dict[str, object], first_sequence: int
) -> list[RunEvent]:
    return [
        _tool_event(
            "session.tool.input.started", first_sequence, id=call_id, name=name
        ),
        _tool_event(
            "session.tool.called", first_sequence + 1, id=call_id, input=arguments
        ),
    ]


class _UncancellableAgentRunner:
    """Ignores exactly one cancellation — enough to still be pending when
    `stop()`'s own bounded `asyncio.wait(..., timeout=...)` gives up (exercising
    its "still pending after shutdown_timeout_seconds" warning branch, the one
    path a well-behaved runner never takes), but finishes shortly afterward on
    its own rather than running forever — an immortal task would otherwise hang
    pytest-asyncio's own per-test event-loop teardown, which cancels and awaits
    every still-pending task before closing the loop.
    """

    def __init__(self) -> None:
        self.started = asyncio.Event()

    async def run(self, request: RunRequest, on_event: OnEvent) -> RunOutcome:
        self.started.set()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.sleep(1000)
        # Deliberately slower than `test_stop_warns_...`'s own tiny
        # `shutdown_timeout_seconds` — `stop()` cancels exactly once, so this
        # uninterrupted delay is what keeps the task genuinely *pending* at the
        # moment `asyncio.wait(..., timeout=...)` gives up, rather than racing to
        # finish before it.
        await asyncio.sleep(0.2)
        return RunOutcome(
            status=RunStatus.COMPLETED,
            exit_code=0,
            events_emitted=0,
            events_skipped=0,
            duration_seconds=0.01,
        )


@pytest.fixture
def db(tmp_path: Path) -> Database:
    database = Database(tmp_path / "ansina.db")
    database.connect()
    run_migrations(database)
    return database


def _service(
    db: Database,
    tmp_path: Path,
    *,
    runner: object,
    settings: OpencodeSettings | None = None,
) -> tuple[OpencodeRunService, OpencodeRunRepository]:
    repository = OpencodeRunRepository(db)
    telemetry = _telemetry_writer(tmp_path)
    service = OpencodeRunService(
        runner=runner,  # type: ignore[arg-type]
        repository=repository,
        telemetry=telemetry,
        settings=settings or _opencode_settings(),
    )
    return service, repository


# --- submit(): admission control, before any row is ever created -------------------


async def test_submit_creates_a_queued_row_and_writes_submitted_telemetry(
    db: Database, tmp_path: Path
) -> None:
    runner = _HangingAgentRunner()
    service, repository = _service(db, tmp_path, runner=runner)

    run = await service.submit(RunRequest(prompt="say hello"))

    assert run.status == "queued"
    assert run.prompt == "say hello"
    assert repository.get(run.id) == run
    lines = _read_lines(tmp_path)
    assert lines[0]["event"] == "submitted"
    assert lines[0]["run_id"] == run.id
    await service.stop()


async def test_submit_records_the_run_origin(db: Database, tmp_path: Path) -> None:
    service, repository = _service(db, tmp_path, runner=_HangingAgentRunner())

    manual = await service.submit(RunRequest(prompt="by the api"))
    agenda = await service.submit(
        RunRequest(prompt="by the heart"), origin=OpencodeRunOrigin.AGENDA
    )

    assert manual.origin is OpencodeRunOrigin.MANUAL
    assert agenda.origin is OpencodeRunOrigin.AGENDA
    stored = repository.get(agenda.id)
    assert stored is not None
    assert stored.origin is OpencodeRunOrigin.AGENDA
    await service.stop()


async def test_submit_refuses_when_intake_is_paused(
    db: Database, tmp_path: Path
) -> None:
    service, repository = _service(db, tmp_path, runner=_FakeAgentRunner())
    service.pause_intake()

    with pytest.raises(OpencodeIntakePausedError):
        await service.submit(RunRequest(prompt="say hello"))

    assert repository.list_recent(limit=10) == []
    assert _read_lines(tmp_path) == []


async def test_submit_refuses_an_oversized_prompt(db: Database, tmp_path: Path) -> None:
    settings = _opencode_settings(max_prompt_chars=5)
    service, repository = _service(
        db, tmp_path, runner=_FakeAgentRunner(), settings=settings
    )

    with pytest.raises(OpencodeRunFailedError):
        await service.submit(RunRequest(prompt="way too long"))

    assert repository.list_recent(limit=10) == []
    assert _read_lines(tmp_path) == []


async def test_submit_refuses_when_backlog_is_full(
    db: Database, tmp_path: Path
) -> None:
    settings = _opencode_settings(queue_max_depth=1, max_concurrent_runs=1)
    runner = _HangingAgentRunner()
    service, repository = _service(db, tmp_path, runner=runner, settings=settings)

    first = await service.submit(RunRequest(prompt="first"))
    with pytest.raises(OpencodeBusyError):
        await service.submit(RunRequest(prompt="second"))

    assert [r.id for r in repository.list_recent(limit=10)] == [first.id]
    await service.stop()


async def test_submit_does_not_persist_a_row_for_a_refused_combination(
    db: Database, tmp_path: Path
) -> None:
    """`RunRequest.__post_init__`'s own `ValueError` (session_id + continue_last)
    is the route layer's job to catch (`api/routes/opencode_runs.py`) — this test
    only pins that the error itself still surfaces from the dataclass, not that
    `submit()` catches it (it doesn't; the route does).
    """
    with pytest.raises(ValueError, match="mutually exclusive"):
        RunRequest(prompt="x", session_id="s", continue_last=True)


# --- the full run lifecycle ----------------------------------------------------------


async def test_a_completed_run_transitions_through_running_to_succeeded(
    db: Database, tmp_path: Path
) -> None:
    event = RunEvent(
        type=RunEventType.OTHER, raw_type="tool_call", payload="{}", sequence=0
    )
    outcome = RunOutcome(
        status=RunStatus.COMPLETED,
        exit_code=0,
        events_emitted=1,
        events_skipped=2,
        duration_seconds=1.5,
    )
    runner = _FakeAgentRunner(events=[event], outcome=outcome)
    service, repository = _service(db, tmp_path, runner=runner)

    run = await service.submit(RunRequest(prompt="say hello"))
    await _wait_until(lambda: repository.get(run.id).status == "succeeded")  # type: ignore[union-attr]

    final = repository.get(run.id)
    assert final is not None
    assert final.status == "succeeded"
    assert final.exit_code == 0
    assert final.error_detail == ""
    assert final.event_count == 1
    assert final.parse_error_count == 2
    assert final.duration_seconds == 1.5
    assert final.started_at is not None
    assert final.completed_at is not None

    events = [line["event"] for line in _read_lines(tmp_path)]
    assert events == ["submitted", "started", "run_event", "completed"]


async def test_tool_calls_and_denials_are_counted_into_the_run_row(
    db: Database, tmp_path: Path
) -> None:
    def ev(kind: RunEventType, raw: str, seq: int) -> RunEvent:
        return RunEvent(type=kind, raw_type=raw, payload="{}", sequence=seq)

    events = [
        ev(RunEventType.TOOL_CALL, "tool_use", 0),
        ev(RunEventType.TOOL_CALL, "session.tool.called", 1),
        ev(RunEventType.PERMISSION_DENIED, "session.tool.failed", 2),
        ev(RunEventType.PERMISSION_DENIED, "tool_use", 3),
        ev(RunEventType.TEXT, "text", 4),
    ]
    outcome = RunOutcome(
        status=RunStatus.COMPLETED,
        exit_code=0,
        events_emitted=5,
        events_skipped=0,
        duration_seconds=1.0,
    )
    service, repository = _service(
        db, tmp_path, runner=_FakeAgentRunner(events=events, outcome=outcome)
    )

    run = await service.submit(RunRequest(prompt="go"))
    await _wait_until(lambda: repository.get(run.id).status == "succeeded")  # type: ignore[union-attr]

    final = repository.get(run.id)
    assert final is not None
    assert (final.tool_call_count, final.permission_denied_count) == (3, 2)
    assert final.event_count == 5


async def test_a_failed_run_persists_the_error_detail(
    db: Database, tmp_path: Path
) -> None:
    outcome = RunOutcome(
        status=RunStatus.FAILED,
        exit_code=1,
        events_emitted=0,
        events_skipped=0,
        duration_seconds=0.2,
        error="opencode exited with code 1",
    )
    service, repository = _service(
        db, tmp_path, runner=_FakeAgentRunner(outcome=outcome)
    )

    run = await service.submit(RunRequest(prompt="say hello"))
    await _wait_until(lambda: repository.get(run.id).status == "failed")  # type: ignore[union-attr]

    final = repository.get(run.id)
    assert final is not None
    assert final.exit_code == 1
    assert final.error_detail == "opencode exited with code 1"
    assert _read_lines(tmp_path)[-1]["event"] == "failed"


async def test_a_timed_out_run_persists_timeout_status(
    db: Database, tmp_path: Path
) -> None:
    outcome = RunOutcome(
        status=RunStatus.TIMEOUT,
        exit_code=None,
        events_emitted=0,
        events_skipped=0,
        duration_seconds=900.0,
        error="run exceeded opencode.run_timeout_seconds=900.0",
    )
    service, repository = _service(
        db, tmp_path, runner=_FakeAgentRunner(outcome=outcome)
    )

    run = await service.submit(RunRequest(prompt="say hello"))
    await _wait_until(lambda: repository.get(run.id).status == "timeout")  # type: ignore[union-attr]

    assert _read_lines(tmp_path)[-1]["event"] == "timeout"


# --- cancellation ---------------------------------------------------------------------


async def test_cancel_an_inflight_run_marks_it_cancelled(
    db: Database, tmp_path: Path
) -> None:
    runner = _HangingAgentRunner()
    service, repository = _service(db, tmp_path, runner=runner)

    run = await service.submit(RunRequest(prompt="say hello"))
    await asyncio.wait_for(runner.started.wait(), timeout=2.0)

    cancelled = await service.cancel(run.id)

    assert cancelled is True
    final = repository.get(run.id)
    assert final is not None
    assert final.status == "cancelled"
    assert _read_lines(tmp_path)[-1]["event"] == "cancelled"


async def test_cancel_returns_false_for_an_unknown_run_id(
    db: Database, tmp_path: Path
) -> None:
    service, _repository = _service(db, tmp_path, runner=_FakeAgentRunner())

    assert await service.cancel("does-not-exist") is False


async def test_cancel_returns_false_for_an_already_terminal_run(
    db: Database, tmp_path: Path
) -> None:
    service, repository = _service(db, tmp_path, runner=_FakeAgentRunner())

    run = await service.submit(RunRequest(prompt="say hello"))
    await _wait_until(lambda: repository.get(run.id).status == "succeeded")  # type: ignore[union-attr]
    # Let the done-callback actually pop the task from the service's own tracking
    # dict — it runs on the next loop iteration after the task finishes, not
    # synchronously at that moment.
    await asyncio.sleep(0)

    assert await service.cancel(run.id) is False


# --- the intake kill switch -----------------------------------------------------------


def test_intake_starts_unpaused_by_default(db: Database, tmp_path: Path) -> None:
    service, _repository = _service(db, tmp_path, runner=_FakeAgentRunner())

    assert service.intake_paused is False


def test_pause_intake_sets_the_flag(db: Database, tmp_path: Path) -> None:
    service, _repository = _service(db, tmp_path, runner=_FakeAgentRunner())

    service.pause_intake()

    assert service.intake_paused is True


def test_resume_intake_clears_the_flag(db: Database, tmp_path: Path) -> None:
    service, _repository = _service(db, tmp_path, runner=_FakeAgentRunner())
    service.pause_intake()

    service.resume_intake()

    assert service.intake_paused is False


def test_intake_paused_on_boot_seeds_the_initial_state(
    db: Database, tmp_path: Path
) -> None:
    settings = _opencode_settings(intake_paused_on_boot=True)
    service, _repository = _service(
        db, tmp_path, runner=_FakeAgentRunner(), settings=settings
    )

    assert service.intake_paused is True


def test_is_healthy_is_always_true(db: Database, tmp_path: Path) -> None:
    service, _repository = _service(db, tmp_path, runner=_FakeAgentRunner())

    assert service.is_healthy() is True


def test_repository_property_exposes_the_same_repository(
    db: Database, tmp_path: Path
) -> None:
    service, repository = _service(db, tmp_path, runner=_FakeAgentRunner())

    assert service.repository is repository


# --- stop(): lifespan shutdown --------------------------------------------------------


async def test_stop_cancels_every_inflight_run(db: Database, tmp_path: Path) -> None:
    runner = _HangingAgentRunner()
    service, repository = _service(db, tmp_path, runner=runner)

    run = await service.submit(RunRequest(prompt="say hello"))
    await asyncio.wait_for(runner.started.wait(), timeout=2.0)

    await service.stop()

    final = repository.get(run.id)
    assert final is not None
    assert final.status == "cancelled"


async def test_stop_warns_and_returns_when_a_task_outlives_the_timeout(
    db: Database, tmp_path: Path
) -> None:
    settings = _opencode_settings(shutdown_timeout_seconds=0.05)
    runner = _UncancellableAgentRunner()
    service, _repository = _service(db, tmp_path, runner=runner, settings=settings)

    await service.submit(RunRequest(prompt="say hello"))
    await asyncio.wait_for(runner.started.wait(), timeout=2.0)

    await service.stop()  # must return within shutdown_timeout_seconds, not hang

    # Let the runner's own un-cancellable tail delay actually finish before this
    # test ends, so nothing is still pending when pytest-asyncio tears down this
    # test's event loop.
    await asyncio.sleep(0.3)


async def test_stop_with_no_inflight_runs_is_a_no_op(
    db: Database, tmp_path: Path
) -> None:
    service, _repository = _service(db, tmp_path, runner=_FakeAgentRunner())

    await service.stop()  # nothing tracked — must not raise


# --- build_opencode_run_service(): the None-when-off factory --------------------------


def test_build_opencode_run_service_returns_none_when_runner_factory_returns_none(
    tmp_path: Path, db: Database
) -> None:
    settings = Settings(
        telemetry=TelemetrySettings(enabled=True),
        opencode=_opencode_settings(workspace_dir=tmp_path / "workspace"),
    )

    service = build_opencode_run_service(
        settings,
        db=db,
        runner_factory=lambda _settings: None,
    )

    assert service is None


def test_build_opencode_run_service_returns_none_when_telemetry_factory_returns_none(
    tmp_path: Path, db: Database
) -> None:
    settings = Settings(
        telemetry=TelemetrySettings(enabled=True),
        opencode=_opencode_settings(workspace_dir=tmp_path / "workspace"),
    )

    service = build_opencode_run_service(
        settings,
        db=db,
        runner_factory=lambda _settings: _FakeAgentRunner(),
        telemetry_factory=lambda _settings: None,
    )

    assert service is None


def test_build_opencode_run_service_returns_a_real_service_on_a_clean_pass(
    tmp_path: Path, db: Database
) -> None:
    settings = Settings(
        telemetry=TelemetrySettings(enabled=True),
        opencode=_opencode_settings(workspace_dir=tmp_path / "workspace"),
    )
    fake_runner = _FakeAgentRunner()
    fake_writer = _telemetry_writer(tmp_path)

    service = build_opencode_run_service(
        settings,
        db=db,
        runner_factory=lambda _settings: fake_runner,
        telemetry_factory=lambda _settings: fake_writer,
    )

    assert isinstance(service, OpencodeRunService)
    assert service.is_healthy() is True


# --- issue #78: the `OpencodeStateProbe` surface ------------------------------------


def test_counts_by_status_delegates_to_the_repository(
    db: Database, tmp_path: Path
) -> None:
    service, repository = _service(db, tmp_path, runner=_FakeAgentRunner())

    assert service.counts_by_status() == repository.counts_by_status()


async def test_running_runs_reports_started_at_with_no_last_event_at_before_any_event(
    db: Database, tmp_path: Path
) -> None:
    runner = _HangingAgentRunner()
    service, _repository = _service(db, tmp_path, runner=runner)

    run = await service.submit(RunRequest(prompt="say hello"))
    await asyncio.wait_for(runner.started.wait(), timeout=2.0)

    snapshots = service.running_runs()

    assert len(snapshots) == 1
    assert snapshots[0].id == run.id
    assert snapshots[0].started_at is not None
    assert snapshots[0].last_event_at is None
    await service.stop()


async def test_running_runs_reports_last_event_at_once_an_event_has_arrived(
    db: Database, tmp_path: Path
) -> None:
    runner = _RunnerThatEmitsThenHangs()
    service, _repository = _service(db, tmp_path, runner=runner)

    run = await service.submit(RunRequest(prompt="say hello"))
    await asyncio.wait_for(runner.started.wait(), timeout=2.0)

    snapshots = service.running_runs()

    assert snapshots[0].id == run.id
    assert snapshots[0].last_event_at is not None
    await service.stop()


async def test_last_event_at_is_forgotten_once_a_run_reaches_a_terminal_status(
    db: Database, tmp_path: Path
) -> None:
    """`_forget_task`'s done-callback pops `_last_event_at` the same way it already
    pops `_tasks` — this run's own in-memory tracking must not grow unbounded.
    """
    event = RunEvent(
        type=RunEventType.OTHER, raw_type="tool_call", payload="{}", sequence=0
    )
    runner = _FakeAgentRunner(events=[event])
    service, repository = _service(db, tmp_path, runner=runner)

    run = await service.submit(RunRequest(prompt="say hello"))
    await _wait_until(lambda: repository.get(run.id).status == "succeeded")  # type: ignore[union-attr]
    # Let the done-callback actually run — it fires on the next loop iteration
    # after the task finishes, not synchronously at that moment (the same
    # reasoning `test_cancel_returns_false_for_an_already_terminal_run` documents).
    await asyncio.sleep(0)

    assert run.id not in service._last_event_at
    assert service.running_runs() == []


# --- issue #103: per-run progress -----------------------------------------------------


async def test_running_runs_reports_a_live_stuck_loop_and_tool_failures(
    db: Database, tmp_path: Path
) -> None:
    events: list[RunEvent] = []
    for i in range(4):
        events += _server_call_events(f"c{i}", "read", {"path": "a.txt"}, 2 * i)
    events.append(
        _tool_event(
            "session.tool.failed", 8, id="c3", error={"type": "boom", "message": "x"}
        )
    )
    runner = _RunnerThatEmitsEventsThenHangs(events)
    service, _repository = _service(db, tmp_path, runner=runner)

    run = await service.submit(RunRequest(prompt="go"))
    await asyncio.wait_for(runner.started.wait(), timeout=2.0)

    (snapshot,) = service.running_runs()

    assert snapshot.id == run.id
    assert snapshot.identical_call_streak == 4
    assert snapshot.tool_call_count == 4
    assert snapshot.identical_call_tool == "read"
    assert list(snapshot.tool_failure_times) == ["read"]
    assert len(snapshot.tool_failure_times["read"]) == 1
    await service.stop()


async def test_a_healthy_run_reports_no_streak_beyond_one(
    db: Database, tmp_path: Path
) -> None:
    events = [
        event
        for i, path in enumerate(["a", "b", "c"])
        for event in _server_call_events(f"c{i}", "read", {"path": path}, 2 * i)
    ]
    runner = _RunnerThatEmitsEventsThenHangs(events)
    service, _repository = _service(db, tmp_path, runner=runner)

    await service.submit(RunRequest(prompt="go"))
    await asyncio.wait_for(runner.started.wait(), timeout=2.0)

    (snapshot,) = service.running_runs()

    assert snapshot.identical_call_streak == 1
    assert snapshot.tool_failure_times == {}
    await service.stop()


async def test_a_running_row_with_no_in_memory_progress_reports_defaults(
    db: Database, tmp_path: Path
) -> None:
    """A row can read `running` with no progress object (the window between the
    status write and the task's first line, or a row this process did not start)."""
    service, repository = _service(db, tmp_path, runner=_FakeAgentRunner())
    row = repository.create(created_at="2026-10-28T12:00:00.000Z", prompt="p")
    repository.update_status(row.id, "running", started_at="2026-10-28T12:00:00.000Z")

    (snapshot,) = service.running_runs()

    assert snapshot.identical_call_streak == 0
    assert snapshot.tool_call_count == 0
    assert snapshot.identical_call_tool is None
    assert snapshot.tool_failure_times == {}


async def test_edit_and_write_calls_are_persisted_on_the_run_row(
    db: Database, tmp_path: Path
) -> None:
    events = [
        *_server_call_events("a", "edit", {"path": "f", "n": 1}, 0),
        *_server_call_events("b", "write", {"path": "g"}, 2),
        *_server_call_events("c", "read", {"path": "f"}, 4),
    ]
    service, repository = _service(db, tmp_path, runner=_FakeAgentRunner(events=events))

    run = await service.submit(RunRequest(prompt="go"), origin=OpencodeRunOrigin.AGENDA)
    await _wait_until(lambda: repository.get(run.id).status == "succeeded")  # type: ignore[union-attr]

    final = repository.get(run.id)
    assert final is not None
    assert (final.tool_call_count, final.edit_call_count) == (3, 2)


async def test_a_cancelled_run_keeps_its_edit_call_count(
    db: Database, tmp_path: Path
) -> None:
    runner = _RunnerThatEmitsEventsThenHangs(
        _server_call_events("a", "edit", {"path": "f"}, 0)
    )
    service, repository = _service(db, tmp_path, runner=runner)

    run = await service.submit(RunRequest(prompt="go"))
    await asyncio.wait_for(runner.started.wait(), timeout=2.0)
    await service.cancel(run.id)

    final = repository.get(run.id)
    assert final is not None
    assert (final.status, final.edit_call_count) == ("cancelled", 1)


async def test_a_run_without_edits_is_counted_as_no_diff_only_for_agenda_runs(
    db: Database, tmp_path: Path
) -> None:
    service, repository = _service(
        db,
        tmp_path,
        runner=_FakeAgentRunner(events=_server_call_events("a", "read", {"p": 1}, 0)),
    )

    agenda = await service.submit(
        RunRequest(prompt="go"), origin=OpencodeRunOrigin.AGENDA
    )
    await _wait_until(lambda: repository.get(agenda.id).status == "succeeded")  # type: ignore[union-attr]
    handoff = await service.submit(
        RunRequest(prompt="go"), origin=OpencodeRunOrigin.HANDOFF
    )
    await _wait_until(lambda: repository.get(handoff.id).status == "succeeded")  # type: ignore[union-attr]

    counts = service.recent_outcome_counts(since="2020-01-01T00:00:00.000Z")
    assert counts.no_diff == 1


async def test_progress_is_forgotten_once_a_run_reaches_a_terminal_status(
    db: Database, tmp_path: Path
) -> None:
    service, repository = _service(
        db,
        tmp_path,
        runner=_FakeAgentRunner(events=_server_call_events("a", "read", {"p": 1}, 0)),
    )

    run = await service.submit(RunRequest(prompt="go"))
    await _wait_until(lambda: repository.get(run.id).status == "succeeded")  # type: ignore[union-attr]
    await asyncio.sleep(0)

    assert run.id not in service._progress


async def test_a_handoff_run_is_reported_to_telemetry_as_agenda(
    db: Database, tmp_path: Path
) -> None:
    """`submitted.origin` is a documented corpus-contract enum; the handoff is
    counted as `agenda` there while the table records `handoff`."""
    service, repository = _service(db, tmp_path, runner=_HangingAgentRunner())

    run = await service.submit(
        RunRequest(prompt="hand off"), origin=OpencodeRunOrigin.HANDOFF
    )

    stored = repository.get(run.id)
    assert stored is not None and stored.origin is OpencodeRunOrigin.HANDOFF
    (line,) = [ln for ln in _read_lines(tmp_path) if ln["event"] == "submitted"]
    assert line["origin"] == "agenda"
    await service.stop()


async def test_recent_outcome_counts_delegates_to_the_repository(
    db: Database, tmp_path: Path
) -> None:
    service, repository = _service(db, tmp_path, runner=_FakeAgentRunner())
    since = "2020-01-01T00:00:00.000Z"

    counts = service.recent_outcome_counts(since=since)
    failed, timeout, permission_denied, no_diff = repository.recent_outcome_counts(
        since
    )

    assert (
        counts.failed,
        counts.timeout,
        counts.permission_denied,
        counts.no_diff,
    ) == (failed, timeout, permission_denied, no_diff)


def test_recent_retryable_runs_delegates_to_the_repository(
    db: Database, tmp_path: Path
) -> None:
    service, repository = _service(db, tmp_path, runner=_FakeAgentRunner())
    since = "2020-01-01T00:00:00.000Z"

    assert service.recent_retryable_runs(since=since) == (
        repository.recent_retryable_runs(since)
    )


# --- issue #79: `submit(retry_of=...)` ------------------------------------------------


async def test_submit_persists_retry_of(db: Database, tmp_path: Path) -> None:
    service, repository = _service(db, tmp_path, runner=_FakeAgentRunner())

    run = await service.submit(RunRequest(prompt="retry me"), retry_of="prior-id")

    assert run.retry_of == "prior-id"
    assert repository.get(run.id).retry_of == "prior-id"  # type: ignore[union-attr]


# --- issue #79: `apply_intervention` --------------------------------------------------


async def test_apply_intervention_on_an_unknown_run_returns_error(
    db: Database, tmp_path: Path
) -> None:
    service, _repository = _service(db, tmp_path, runner=_FakeAgentRunner())

    status, detail = await service.apply_intervention(
        "does-not-exist", OpencodeAction.RETRY
    )

    assert status == "error"
    assert "not found" in detail


async def test_apply_intervention_retry_on_a_non_retryable_run_declines(
    db: Database, tmp_path: Path
) -> None:
    service, repository = _service(db, tmp_path, runner=_FakeAgentRunner())
    run = await service.submit(RunRequest(prompt="say hello"))
    await _wait_until(lambda: repository.get(run.id).status == "succeeded")  # type: ignore[union-attr]

    status, detail = await service.apply_intervention(run.id, OpencodeAction.RETRY)

    assert status == "declined"
    assert "not retryable" in detail


async def test_apply_intervention_retry_resubmits_with_retry_of_and_bumps_count(
    db: Database, tmp_path: Path
) -> None:
    runner = _FakeAgentRunner(
        outcome=RunOutcome(
            status=RunStatus.FAILED,
            exit_code=1,
            events_emitted=0,
            events_skipped=0,
            duration_seconds=0.1,
            error="boom",
        )
    )
    service, repository = _service(db, tmp_path, runner=runner)
    run = await service.submit(RunRequest(prompt="say hello"))
    await _wait_until(lambda: repository.get(run.id).status == "failed")  # type: ignore[union-attr]

    status, detail = await service.apply_intervention(run.id, OpencodeAction.RETRY)

    assert status == "applied"
    assert "resubmitted" in detail
    reloaded = repository.get(run.id)
    assert reloaded is not None
    assert reloaded.intervention_count == 1
    retries = [r for r in repository.list_recent(limit=10) if r.retry_of == run.id]
    assert len(retries) == 1
    assert retries[0].prompt == "say hello"
    assert retries[0].origin is OpencodeRunOrigin.INTERVENTION
    assert run.origin is OpencodeRunOrigin.MANUAL
    lines = [
        line for line in _read_lines(tmp_path) if line.get("event") == "intervention"
    ]
    assert lines[-1]["action"] == "retry"
    assert lines[-1]["outcome"] == "applied"


async def test_apply_intervention_nudge_resubmits_with_the_fixed_continuation(
    db: Database, tmp_path: Path
) -> None:
    runner = _HangingAgentRunner()
    service, repository = _service(db, tmp_path, runner=runner)
    run = await service.submit(RunRequest(prompt="original", session_id="session-1"))
    await asyncio.wait_for(runner.started.wait(), timeout=2.0)

    status, detail = await service.apply_intervention(run.id, OpencodeAction.NUDGE)

    assert status == "applied"
    assert "nudged" in detail
    reloaded = repository.get(run.id)
    assert reloaded is not None
    assert reloaded.intervention_count == 1
    nudges = [r for r in repository.list_recent(limit=10) if r.retry_of == run.id]
    assert [r.origin for r in nudges] == [OpencodeRunOrigin.INTERVENTION]
    await service.stop()


async def _finished_run_in_session(
    service: OpencodeRunService, repository: OpencodeRunRepository
) -> str:
    run = await service.submit(RunRequest(prompt="say hello", session_id="ses_1"))
    await _wait_until(lambda: repository.get(run.id).status == "succeeded")  # type: ignore[union-attr]
    return run.id


async def test_apply_intervention_compact_compacts_the_runs_session(
    db: Database, tmp_path: Path
) -> None:
    runner = _FakeAgentRunner()
    service, repository = _service(db, tmp_path, runner=runner)
    run_id = await _finished_run_in_session(service, repository)

    status, detail = await service.apply_intervention(run_id, OpencodeAction.COMPACT)

    assert (status, detail) == ("applied", "compacted session ses_1")
    assert runner.compact_calls == ["ses_1"]
    reloaded = repository.get(run_id)
    assert reloaded is not None
    assert reloaded.intervention_count == 1
    interventions = [
        line for line in _read_lines(tmp_path) if line["event"] == "intervention"
    ]
    assert [line["outcome"] for line in interventions] == ["applied"]


async def test_apply_intervention_compact_reports_a_failed_compaction(
    db: Database, tmp_path: Path
) -> None:
    runner = _FakeAgentRunner()
    runner.compact_outcome = CompactOutcome(False, "compaction exploded")
    service, repository = _service(db, tmp_path, runner=runner)
    run_id = await _finished_run_in_session(service, repository)

    outcome = await service.apply_intervention(run_id, OpencodeAction.COMPACT)

    assert outcome == ("error", "compaction exploded")
    reloaded = repository.get(run_id)
    assert reloaded is not None
    assert reloaded.intervention_count == 1


async def test_apply_intervention_compact_names_an_unexplained_failure(
    db: Database, tmp_path: Path
) -> None:
    runner = _FakeAgentRunner()
    runner.compact_outcome = CompactOutcome(False)
    service, repository = _service(db, tmp_path, runner=runner)
    run_id = await _finished_run_in_session(service, repository)

    outcome = await service.apply_intervention(run_id, OpencodeAction.COMPACT)

    assert outcome == ("error", "compaction failed")


async def test_apply_intervention_compact_declines_a_run_with_no_session(
    db: Database, tmp_path: Path
) -> None:
    runner = _FakeAgentRunner()
    service, repository = _service(db, tmp_path, runner=runner)
    run = await service.submit(RunRequest(prompt="say hello"))
    await _wait_until(lambda: repository.get(run.id).status == "succeeded")  # type: ignore[union-attr]

    outcome = await service.apply_intervention(run.id, OpencodeAction.COMPACT)

    assert outcome == ("declined", "run has no session to compact")
    assert runner.compact_calls == []
    reloaded = repository.get(run.id)
    assert reloaded is not None
    assert reloaded.intervention_count == 0


async def test_compact_session_goes_straight_to_the_runner(
    db: Database, tmp_path: Path
) -> None:
    runner = _FakeAgentRunner()
    runner.compact_outcome = CompactOutcome(False, "nope")
    service, _ = _service(db, tmp_path, runner=runner)

    assert await service.compact_session("ses_9") == CompactOutcome(False, "nope")
    assert runner.compact_calls == ["ses_9"]


async def test_wait_for_returns_the_terminal_row(db: Database, tmp_path: Path) -> None:
    service, _ = _service(db, tmp_path, runner=_FakeAgentRunner())
    run = await service.submit(RunRequest(prompt="say hello"))

    finished = await service.wait_for(run.id)

    assert finished is not None and finished.status == "succeeded"
    # No task left (already finished) and an unknown id both resolve at once.
    again = await service.wait_for(run.id)
    assert again is not None and again.status == "succeeded"
    assert await service.wait_for("no-such-run") is None


async def test_wait_for_does_not_cancel_the_run_when_the_waiter_is_cancelled(
    db: Database, tmp_path: Path
) -> None:
    runner = _HangingAgentRunner()
    service, repository = _service(db, tmp_path, runner=runner)
    run = await service.submit(RunRequest(prompt="say hello"))
    await runner.started.wait()

    waiter = asyncio.create_task(service.wait_for(run.id))
    await asyncio.sleep(0)
    waiter.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await waiter

    current = repository.get(run.id)
    assert current is not None and current.status == "running"
    await service.stop()


async def test_apply_intervention_pause_intake_pauses_and_bumps_count(
    db: Database, tmp_path: Path
) -> None:
    service, repository = _service(db, tmp_path, runner=_FakeAgentRunner())
    run = await service.submit(RunRequest(prompt="say hello"))
    await _wait_until(lambda: repository.get(run.id).status == "succeeded")  # type: ignore[union-attr]

    status, _detail = await service.apply_intervention(
        run.id, OpencodeAction.PAUSE_INTAKE
    )

    assert status == "applied"
    assert service.intake_paused is True
    reloaded = repository.get(run.id)
    assert reloaded is not None
    assert reloaded.intervention_count == 1


async def test_apply_intervention_pause_intake_with_no_run_id(
    db: Database, tmp_path: Path
) -> None:
    """`PAUSE_INTAKE` is the one action that may legitimately carry no run id at
    all (the policy found no single representative run) — no lookup, no count
    bump, just the global pause.
    """
    service, _repository = _service(db, tmp_path, runner=_FakeAgentRunner())

    status, detail = await service.apply_intervention(None, OpencodeAction.PAUSE_INTAKE)

    assert status == "applied"
    assert detail == "intake paused"
    assert service.intake_paused is True
    lines = [
        line for line in _read_lines(tmp_path) if line.get("event") == "intervention"
    ]
    assert lines[-1]["run_id"] is None


async def test_apply_intervention_never_dispatches_escalate_to_brain(
    db: Database, tmp_path: Path
) -> None:
    service, repository = _service(db, tmp_path, runner=_FakeAgentRunner())
    run = await service.submit(RunRequest(prompt="say hello"))
    await _wait_until(lambda: repository.get(run.id).status == "succeeded")  # type: ignore[union-attr]

    with pytest.raises(AssertionError):
        await service.apply_intervention(run.id, OpencodeAction.ESCALATE_TO_BRAIN)


def test_record_intervention_telemetry_writes_a_line(
    db: Database, tmp_path: Path
) -> None:
    service, _repository = _service(db, tmp_path, runner=_FakeAgentRunner())

    service.record_intervention_telemetry(
        None, OpencodeAction.PAUSE_INTAKE, "applied", detail="paused"
    )

    lines = _read_lines(tmp_path)
    assert lines[-1]["event"] == "intervention"
    assert lines[-1]["run_id"] is None
    assert lines[-1]["action"] == "pause_intake"
    assert lines[-1]["outcome"] == "applied"
    assert lines[-1]["detail"] == "paused"


# --- issue #96: the daily session path ----------------------------------------------


def _session_event(session_id: str | None) -> RunEvent:
    return RunEvent(
        type=RunEventType.OTHER,
        raw_type="session.text.ended",
        payload="{}",
        sequence=0,
        session_id=session_id,
    )


class _Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def _daily_service(
    db: Database,
    tmp_path: Path,
    *,
    runner: object,
    clock: _Clock,
    timezone: ZoneInfo | None = None,
) -> tuple[OpencodeRunService, OpencodeSessionRepository]:
    sessions = OpencodeSessionRepository(db)
    service = OpencodeRunService(
        runner=runner,  # type: ignore[arg-type]
        repository=OpencodeRunRepository(db),
        telemetry=_telemetry_writer(tmp_path),
        settings=_opencode_settings(),
        clock=clock,
        daily_sessions=DailySessionService(sessions, timezone=timezone, clock=clock),
    )
    return service, sessions


async def _submit_and_finish(service: OpencodeRunService, prompt: str) -> str:
    run = await service.submit(RunRequest(prompt=prompt), use_daily_session=True)
    await _wait_until(
        lambda: service.repository.get(run.id).status == "succeeded"  # type: ignore[union-attr]
    )
    return run.id


async def test_two_daily_runs_on_one_day_share_a_session_id(
    db: Database, tmp_path: Path
) -> None:
    runner = _FakeAgentRunner(events=[_session_event("ses_1")])
    clock = _Clock(datetime(2026, 5, 1, 9, 0, tzinfo=UTC))
    service, sessions = _daily_service(db, tmp_path, runner=runner, clock=clock)

    await _submit_and_finish(service, "first")
    clock.now = datetime(2026, 5, 1, 15, 0, tzinfo=UTC)
    second_id = await _submit_and_finish(service, "second")

    assert runner.calls[0].session_id is None
    assert runner.calls[1].session_id == "ses_1"
    assert service.repository.get(second_id).session_id == "ses_1"  # type: ignore[union-attr]
    stored = sessions.get_for_day("2026-05-01")
    assert stored is not None and stored.id == "ses_1"


async def test_a_daily_run_after_local_midnight_gets_a_new_session(
    db: Database, tmp_path: Path
) -> None:
    runner = _FakeAgentRunner(events=[_session_event("ses_1")])
    clock = _Clock(datetime(2026, 5, 2, 3, 59, tzinfo=UTC))  # 23:59 in New York
    zone = ZoneInfo("America/New_York")
    service, sessions = _daily_service(
        db, tmp_path, runner=runner, clock=clock, timezone=zone
    )
    await _submit_and_finish(service, "evening")

    clock.now = datetime(2026, 5, 2, 4, 1, tzinfo=UTC)  # 00:01 next local day
    runner.events = [_session_event("ses_2")]
    await _submit_and_finish(service, "after midnight")

    assert runner.calls[1].session_id is None
    first, second = (
        sessions.get_for_day("2026-05-01"),
        sessions.get_for_day("2026-05-02"),
    )
    assert first is not None and first.id == "ses_1"
    assert second is not None and second.id == "ses_2"


async def test_a_session_is_recorded_only_from_the_first_event_carrying_an_id(
    db: Database, tmp_path: Path
) -> None:
    runner = _FakeAgentRunner(
        events=[_session_event(None), _session_event("ses_1"), _session_event("ses_x")]
    )
    clock = _Clock(datetime(2026, 5, 1, 9, 0, tzinfo=UTC))
    service, sessions = _daily_service(db, tmp_path, runner=runner, clock=clock)

    await _submit_and_finish(service, "go")

    stored = sessions.get_for_day("2026-05-01")
    assert stored is not None and stored.id == "ses_1"


async def test_a_daily_run_whose_events_never_carry_an_id_records_nothing(
    db: Database, tmp_path: Path
) -> None:
    runner = _FakeAgentRunner(events=[_session_event(None)])
    clock = _Clock(datetime(2026, 5, 1, 9, 0, tzinfo=UTC))
    service, sessions = _daily_service(db, tmp_path, runner=runner, clock=clock)

    await _submit_and_finish(service, "go")

    assert sessions.get_for_day("2026-05-01") is None


async def test_a_run_without_use_daily_session_never_touches_the_table(
    db: Database, tmp_path: Path
) -> None:
    runner = _FakeAgentRunner(events=[_session_event("ses_1")])
    clock = _Clock(datetime(2026, 5, 1, 9, 0, tzinfo=UTC))
    service, sessions = _daily_service(db, tmp_path, runner=runner, clock=clock)

    run = await service.submit(RunRequest(prompt="plain"))
    await _wait_until(
        lambda: service.repository.get(run.id).status == "succeeded"  # type: ignore[union-attr]
    )

    assert sessions.get_for_day("2026-05-01") is None


async def test_use_daily_session_requires_a_daily_session_service(
    db: Database, tmp_path: Path
) -> None:
    service, _ = _service(db, tmp_path, runner=_FakeAgentRunner())

    with pytest.raises(ValueError, match="DailySessionService"):
        await service.submit(RunRequest(prompt="x"), use_daily_session=True)


@pytest.mark.parametrize(
    "request_",
    [
        RunRequest(prompt="x", session_id="ses_9"),
        RunRequest(prompt="x", continue_last=True),
    ],
)
async def test_use_daily_session_refuses_a_request_that_names_a_session(
    db: Database, tmp_path: Path, request_: RunRequest
) -> None:
    clock = _Clock(datetime(2026, 5, 1, 9, 0, tzinfo=UTC))
    service, _ = _daily_service(db, tmp_path, runner=_FakeAgentRunner(), clock=clock)

    with pytest.raises(ValueError, match="mutually exclusive"):
        await service.submit(request_, use_daily_session=True)


async def test_a_failed_session_write_is_logged_and_the_run_still_completes(
    db: Database, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    runner = _FakeAgentRunner(events=[_session_event("ses_1")])
    clock = _Clock(datetime(2026, 5, 1, 9, 0, tzinfo=UTC))
    service, _ = _daily_service(db, tmp_path, runner=runner, clock=clock)

    def boom(*_args: object, **_kwargs: object) -> bool:
        raise sqlite3.OperationalError("database is locked")

    service._daily_sessions.record_created = boom  # type: ignore[union-attr,method-assign]
    with caplog.at_level(logging.ERROR):
        run_id = await _submit_and_finish(service, "go")

    assert service.repository.get(run_id).status == "succeeded"  # type: ignore[union-attr]
    assert any("could not record the session" in r.getMessage() for r in caplog.records)


def test_build_opencode_run_service_wires_the_daily_session_service(
    tmp_path: Path, db: Database
) -> None:
    settings = Settings(
        telemetry=TelemetrySettings(enabled=True),
        opencode=_opencode_settings(
            workspace_dir=tmp_path / "workspace", timezone="Europe/Madrid"
        ),
    )

    service = build_opencode_run_service(
        settings,
        db=db,
        runner_factory=lambda _settings: _FakeAgentRunner(),
        telemetry_factory=lambda _settings: _telemetry_writer(tmp_path),
    )

    assert service is not None
    assert service._daily_sessions is not None


# --- issue #101: a new day forks the compacted session, or starts fresh -------------


def _previous_day_session(
    sessions: OpencodeSessionRepository, *, status: str, session_id: str = "ses_old"
) -> None:
    sessions.create(
        session_id=session_id, day="2026-05-01", created_at="2026-05-01T09:00:00Z"
    )
    if status == "compacted":
        sessions.mark_compacted(session_id, compacted_at="2026-05-01T17:00:00Z")
    elif status == "closed":
        sessions.mark_closed(
            session_id, closed_at="2026-05-01T17:00:00Z", detail="handoff failed"
        )


async def test_a_new_day_forks_the_previous_days_compacted_session(
    db: Database, tmp_path: Path
) -> None:
    runner = _FakeAgentRunner(events=[_session_event("ses_new")])
    clock = _Clock(datetime(2026, 5, 2, 9, 0, tzinfo=UTC))
    service, sessions = _daily_service(db, tmp_path, runner=runner, clock=clock)
    _previous_day_session(sessions, status="compacted")

    run_id = await _submit_and_finish(service, "good morning")

    assert runner.calls[0].session_id == "ses_old"
    assert runner.calls[0].fork is True
    assert runner.calls[0].prompt == "good morning"
    today = sessions.get_for_day("2026-05-02")
    assert today is not None
    assert (today.id, today.seeded_from, today.status) == (
        "ses_new",
        "ses_old",
        "active",
    )
    # The fork's own id is unknown at submit time; recording the parent would make
    # a nudge of this run continue the compacted parent.
    assert service.repository.get(run_id).session_id is None  # type: ignore[union-attr]
    # The parent stays compacted: a restart before the first event must still find it.
    parent = sessions.get_for_day("2026-05-01")
    assert parent is not None and parent.status == "compacted"


async def test_the_next_run_of_a_forked_day_continues_the_fork(
    db: Database, tmp_path: Path
) -> None:
    runner = _FakeAgentRunner(events=[_session_event("ses_new")])
    clock = _Clock(datetime(2026, 5, 2, 9, 0, tzinfo=UTC))
    service, sessions = _daily_service(db, tmp_path, runner=runner, clock=clock)
    _previous_day_session(sessions, status="compacted")
    await _submit_and_finish(service, "good morning")

    await _submit_and_finish(service, "later")

    assert (runner.calls[1].session_id, runner.calls[1].fork) == ("ses_new", False)


@pytest.mark.parametrize("status", ["closed", "active"])
async def test_a_new_day_after_an_uncompacted_day_starts_fresh_with_a_note(
    db: Database, tmp_path: Path, status: str
) -> None:
    runner = _FakeAgentRunner(events=[_session_event("ses_new")])
    clock = _Clock(datetime(2026, 5, 2, 9, 0, tzinfo=UTC))
    service, sessions = _daily_service(db, tmp_path, runner=runner, clock=clock)
    _previous_day_session(sessions, status=status)

    await _submit_and_finish(service, "good morning")

    request = runner.calls[0]
    assert (request.session_id, request.fork) == (None, False)
    assert request.prompt == f"good morning\n\n{AGENDA_NO_SUMMARY_NOTE}"
    today = sessions.get_for_day("2026-05-02")
    assert today is not None and today.seeded_from is None


async def test_the_very_first_day_has_no_previous_session_and_no_note(
    db: Database, tmp_path: Path
) -> None:
    runner = _FakeAgentRunner(events=[_session_event("ses_1")])
    clock = _Clock(datetime(2026, 5, 1, 9, 0, tzinfo=UTC))
    service, _ = _daily_service(db, tmp_path, runner=runner, clock=clock)

    await _submit_and_finish(service, "good morning")

    assert runner.calls[0].prompt == "good morning"


# --- issue #101: what a run's telemetry lines say ---------------------------------


def _lines_for(tmp_path: Path, run_id: str) -> list[dict[str, object]]:
    return [line for line in _read_lines(tmp_path) if line["run_id"] == run_id]


async def test_the_submitted_line_says_who_started_the_run(
    db: Database, tmp_path: Path
) -> None:
    service, _ = _service(db, tmp_path, runner=_FakeAgentRunner())

    manual = await service.submit(RunRequest(prompt="a"))
    agenda = await service.submit(
        RunRequest(prompt="b"), origin=OpencodeRunOrigin.AGENDA
    )
    await service.wait_for(manual.id)
    await service.wait_for(agenda.id)

    origins = {
        line["run_id"]: line["origin"]
        for line in _read_lines(tmp_path)
        if line["event"] == "submitted"
    }
    assert origins == {manual.id: "manual", agenda.id: "agenda"}


async def test_a_run_that_creates_its_session_names_it_from_the_first_event_on(
    db: Database, tmp_path: Path
) -> None:
    runner = _FakeAgentRunner(events=[_session_event("ses_1")])
    clock = _Clock(datetime(2026, 5, 1, 9, 0, tzinfo=UTC))
    service, _ = _daily_service(db, tmp_path, runner=runner, clock=clock)

    run_id = await _submit_and_finish(service, "good morning")

    sessions = [
        (line["event"], line["session_id"]) for line in _lines_for(tmp_path, run_id)
    ]
    assert sessions == [
        ("submitted", None),  # the session does not exist yet
        ("started", None),
        ("run_event", "ses_1"),
        ("completed", "ses_1"),
    ]


async def test_a_forked_run_links_the_parent_and_the_child_in_its_lines(
    db: Database, tmp_path: Path
) -> None:
    runner = _FakeAgentRunner(events=[_session_event("ses_new")])
    clock = _Clock(datetime(2026, 5, 2, 9, 0, tzinfo=UTC))
    service, sessions = _daily_service(db, tmp_path, runner=runner, clock=clock)
    _previous_day_session(sessions, status="compacted")

    run_id = await _submit_and_finish(service, "good morning")

    lines = _lines_for(tmp_path, run_id)
    assert [(line["event"], line["session_id"]) for line in lines] == [
        ("submitted", "ses_old"),
        ("started", "ses_old"),
        ("run_event", "ses_new"),
        ("completed", "ses_new"),
    ]
    assert lines[0]["fork"] is True and lines[0]["origin"] == "manual"


async def test_a_cancelled_run_reports_the_session_it_had_reached(
    db: Database, tmp_path: Path
) -> None:
    service, _ = _service(db, tmp_path, runner=_RunnerThatEmitsThenHangs())
    run = await service.submit(RunRequest(prompt="x", session_id="ses_1"))
    await _wait_until(lambda: service.running_runs() != [])
    await service.cancel(run.id)

    [cancelled] = [
        line for line in _lines_for(tmp_path, run.id) if line["event"] == "cancelled"
    ]
    assert cancelled["session_id"] == "ses_1"


def test_record_day_close_passes_through_to_the_writer(
    db: Database, tmp_path: Path
) -> None:
    service, _ = _service(db, tmp_path, runner=_FakeAgentRunner())

    service.record_day_close(
        "ses_1",
        day="2026-05-04",
        outcome="compacted",
        detail="",
        handoff_run_id="run-1",
        compact_seconds=1.5,
    )

    [line] = _read_lines(tmp_path)
    assert (line["event"], line["session_id"], line["outcome"]) == (
        "day_close",
        "ses_1",
        "compacted",
    )


def test_record_day_close_is_a_no_op_without_telemetry(db: Database) -> None:
    service = OpencodeRunService(
        runner=_FakeAgentRunner(),
        repository=OpencodeRunRepository(db),
        telemetry=None,
        settings=_opencode_settings(),
    )

    service.record_day_close(
        "ses_1",
        day="2026-05-04",
        outcome="closed",
        detail="x",
        handoff_run_id=None,
        compact_seconds=None,
    )
