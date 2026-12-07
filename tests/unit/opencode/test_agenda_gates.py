from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from ansina.auth.clock import iso
from ansina.config.settings import OpencodeAgendaSettings, OpencodeSettings
from ansina.opencode.agenda_gates import AgendaFacts, AgendaGates, StartGate
from ansina.opencode.budget import BudgetGate
from ansina.opencode.daily_session import OpencodeSessionRepository
from ansina.opencode.repository import OpencodeRunRepository
from ansina.storage.database import Database

# A Monday, noon UTC: inside the 09:00-18:00 window below.
_NOW = datetime(2026, 5, 4, 12, 0, 0, tzinfo=UTC)


def _gates(
    db: Database,
    *,
    enabled: bool = True,
    now: datetime = _NOW,
    intake_paused: bool = False,
) -> AgendaGates:
    settings = OpencodeSettings(
        timezone="UTC",
        agenda=OpencodeAgendaSettings.model_validate(
            {
                "enabled": enabled,
                "work_days": ("mon", "tue", "wed", "thu", "fri"),
                "work_start": "09:00",
                "work_end": "18:00",
                "kickoff_prompt": "Kick off {date}.",
                "continue_prompt": "Continue {date}.",
                "handoff_prompt": "Hand off {date}.",
                "max_runs_per_day": 3,
                "max_run_minutes_per_day": 60,
                "min_gap_minutes": 15,
            }
        ),
    )
    return AgendaGates.from_settings(
        settings, db, intake_paused=lambda: intake_paused, clock=lambda: now
    )


def _finished_run(
    db: Database,
    *,
    ended_minutes_ago: float,
    minutes: float = 1,
    status: str = "succeeded",
) -> str:
    completed = _NOW - timedelta(minutes=ended_minutes_ago)
    started = completed - timedelta(minutes=minutes)
    repository = OpencodeRunRepository(db)
    run_id = repository.create(created_at=iso(started), prompt="work").id
    repository.update_status(
        run_id,
        status,
        started_at=iso(started),
        completed_at=iso(completed),
        duration_seconds=minutes * 60,
    )
    return run_id


def test_every_gate_open_allows_a_start_and_reports_idle_facts(db: Database) -> None:
    facts = _gates(db).facts()

    assert facts == AgendaFacts(
        window_open=True,
        has_session_today=False,
        active_runs=0,
        intake_paused=False,
        minutes_since_last_run=None,
        last_run_outcome=None,
        runs_today=0,
        max_runs_per_day=3,
        gate=None,
    )
    assert facts.executor_idle is True
    assert facts.start_allowed is True


def test_the_disabled_agenda_is_the_first_gate(db: Database) -> None:
    facts = _gates(db, enabled=False).facts()

    assert facts.gate is StartGate.DISABLED
    assert facts.start_allowed is False


def test_a_weekend_is_outside_the_window(db: Database) -> None:
    saturday = datetime(2026, 5, 9, 12, 0, tzinfo=UTC)

    facts = _gates(db, now=saturday).facts()

    assert facts.window_open is False
    assert facts.gate is StartGate.OUTSIDE_WINDOW


def test_the_evening_is_outside_the_window(db: Database) -> None:
    facts = _gates(db, now=_NOW.replace(hour=18)).facts()

    assert facts.gate is StartGate.OUTSIDE_WINDOW


def test_paused_intake_is_a_gate(db: Database) -> None:
    facts = _gates(db, intake_paused=True).facts()

    assert facts.intake_paused is True
    assert facts.gate is StartGate.INTAKE_PAUSED


def test_a_queued_run_is_an_active_run(db: Database) -> None:
    OpencodeRunRepository(db).create(created_at=iso(_NOW), prompt="queued")

    facts = _gates(db).facts()

    assert facts.active_runs == 1
    assert facts.executor_idle is False
    assert facts.gate is StartGate.RUN_ACTIVE


def test_a_running_run_is_an_active_run(db: Database) -> None:
    repository = OpencodeRunRepository(db)
    run_id = repository.create(created_at=iso(_NOW), prompt="running").id
    repository.update_status(run_id, "running", started_at=iso(_NOW))

    facts = _gates(db).facts()

    assert facts.active_runs == 1
    assert facts.gate is StartGate.RUN_ACTIVE


def test_a_run_that_just_ended_trips_the_cooldown(db: Database) -> None:
    _finished_run(db, ended_minutes_ago=5, status="failed")

    facts = _gates(db).facts()

    assert facts.gate is StartGate.COOLDOWN
    assert facts.minutes_since_last_run == pytest.approx(5.0)
    assert facts.last_run_outcome == "failed"
    assert facts.runs_today == 1


def test_the_cooldown_clears_once_the_gap_has_elapsed(db: Database) -> None:
    _finished_run(db, ended_minutes_ago=16)

    facts = _gates(db).facts()

    assert facts.gate is None
    assert facts.minutes_since_last_run == pytest.approx(16.0)
    assert facts.last_run_outcome == "succeeded"


def test_the_daily_run_cap_is_a_gate(db: Database) -> None:
    for minutes_ago in (300, 200, 100):
        _finished_run(db, ended_minutes_ago=minutes_ago)

    facts = _gates(db).facts()

    assert facts.runs_today == 3
    assert facts.gate is StartGate.DAILY_RUN_CAP


def test_the_daily_minutes_cap_is_a_gate(db: Database) -> None:
    _finished_run(db, ended_minutes_ago=100, minutes=60)

    facts = _gates(db).facts()

    assert facts.gate is StartGate.DAILY_MINUTES_CAP


def test_start_gate_values_cover_every_budget_gate() -> None:
    assert {gate.value for gate in BudgetGate} <= {gate.value for gate in StartGate}


def test_a_session_for_today_is_reported(db: Database) -> None:
    OpencodeSessionRepository(db).create(
        session_id="ses_today", day="2026-05-04", created_at=iso(_NOW)
    )

    assert _gates(db).facts().has_session_today is True


def test_yesterdays_session_does_not_count(db: Database) -> None:
    OpencodeSessionRepository(db).create(
        session_id="ses_yesterday", day="2026-05-03", created_at=iso(_NOW)
    )

    assert _gates(db).facts().has_session_today is False


def test_minutes_since_the_last_run_never_goes_negative(db: Database) -> None:
    _finished_run(db, ended_minutes_ago=-2)

    assert _gates(db).facts().minutes_since_last_run == 0.0


def test_disabled_outranks_every_other_closed_gate(db: Database) -> None:
    saturday = datetime(2026, 5, 9, 12, 0, tzinfo=UTC)

    facts = _gates(db, enabled=False, now=saturday, intake_paused=True).facts()

    assert facts.gate is StartGate.DISABLED


def test_paused_intake_outranks_an_active_run(db: Database) -> None:
    OpencodeRunRepository(db).create(created_at=iso(_NOW), prompt="queued")

    assert _gates(db, intake_paused=True).facts().gate is StartGate.INTAKE_PAUSED


def test_an_active_run_outranks_the_budget(db: Database) -> None:
    for minutes_ago in (300, 200, 100):
        _finished_run(db, ended_minutes_ago=minutes_ago)
    OpencodeRunRepository(db).create(created_at=iso(_NOW), prompt="queued")

    assert _gates(db).facts().gate is StartGate.RUN_ACTIVE


def test_the_window_outranks_paused_intake(db: Database) -> None:
    saturday = datetime(2026, 5, 9, 12, 0, tzinfo=UTC)

    facts = _gates(db, now=saturday, intake_paused=True).facts()

    assert facts.gate is StartGate.OUTSIDE_WINDOW
