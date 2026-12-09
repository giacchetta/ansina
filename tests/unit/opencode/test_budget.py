from __future__ import annotations

import time as time_module
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta, tzinfo
from zoneinfo import ZoneInfo

import pytest

from ansina.auth.clock import iso
from ansina.config.settings import OpencodeAgendaSettings, OpencodeSettings
from ansina.opencode.budget import (
    AgendaBudget,
    BudgetGate,
    BudgetUsage,
    BudgetVerdict,
)
from ansina.opencode.repository import OpencodeRunRepository
from ansina.storage.database import Database

# A Monday, noon UTC.
_NOW = datetime(2026, 5, 4, 12, 0, 0, tzinfo=UTC)
_TOKYO = ZoneInfo("Asia/Tokyo")
_NEW_YORK = ZoneInfo("America/New_York")


def _ago(minutes: float, *, now: datetime = _NOW) -> datetime:
    return now - timedelta(minutes=minutes)


def _budget(
    db: Database,
    *,
    max_runs: int = 3,
    max_minutes: int = 60,
    min_gap: int = 0,
    timezone: tzinfo | None = UTC,
    now: datetime = _NOW,
) -> AgendaBudget:
    return AgendaBudget(
        OpencodeRunRepository(db),
        max_runs_per_day=max_runs,
        max_run_minutes_per_day=max_minutes,
        min_gap_minutes=min_gap,
        timezone=timezone,
        clock=lambda: now,
    )


def _queued(db: Database, created: datetime, *, retry_of: str | None = None) -> str:
    return (
        OpencodeRunRepository(db)
        .create(created_at=iso(created), prompt="work", retry_of=retry_of)
        .id
    )


def _running(db: Database, created: datetime, started: datetime) -> str:
    run_id = _queued(db, created)
    OpencodeRunRepository(db).update_status(run_id, "running", started_at=iso(started))
    return run_id


def _finished(
    db: Database,
    created: datetime,
    *,
    started: datetime | None,
    completed: datetime | None,
    duration: float | None,
    status: str = "succeeded",
) -> str:
    run_id = _queued(db, created)
    OpencodeRunRepository(db).update_status(
        run_id,
        status,
        started_at=None if started is None else iso(started),
        completed_at=None if completed is None else iso(completed),
        duration_seconds=duration,
    )
    return run_id


def _short_run(
    db: Database,
    ended_minutes_ago: float,
    *,
    minutes: float = 1,
    now: datetime = _NOW,
) -> str:
    """A run that lasted `minutes` and ended `ended_minutes_ago` before `now`."""
    completed = _ago(ended_minutes_ago, now=now)
    started = completed - timedelta(minutes=minutes)
    return _finished(
        db,
        started,
        started=started,
        completed=completed,
        duration=minutes * 60,
    )


# --- run cap ------------------------------------------------------------------------


def test_an_idle_day_is_allowed_and_uses_nothing(db: Database) -> None:
    verdict = _budget(db).check()

    assert verdict.allowed is True
    assert verdict.gate is None
    assert verdict.usage == BudgetUsage(
        runs_today=0,
        minutes_today=0.0,
        max_runs=3,
        max_minutes=60,
        last_run_ended_at=None,
    )


def test_the_nth_run_starts_and_the_next_is_refused(db: Database) -> None:
    budget = _budget(db, max_runs=3)
    _short_run(db, 300)
    _short_run(db, 200)

    # Two used of three: the third (Nth) Heart-started run may start.
    assert budget.check().allowed is True

    _short_run(db, 100)

    # Three used: the fourth (N+1th) is refused, and the gate is named.
    verdict = budget.check()
    assert verdict.allowed is False
    assert verdict.gate is BudgetGate.DAILY_RUN_CAP
    assert verdict.gate.value == "daily_run_cap"


def test_a_new_day_resets_the_count(db: Database) -> None:
    for minutes_ago in (300, 200, 100):
        _short_run(db, minutes_ago)
    assert _budget(db).check().gate is BudgetGate.DAILY_RUN_CAP

    tomorrow = _budget(db, now=_NOW + timedelta(days=1))

    assert tomorrow.check().allowed is True
    assert tomorrow.usage().runs_today == 0


def test_yesterdays_runs_do_not_count_today(db: Database) -> None:
    yesterday = datetime(2026, 5, 3, 23, 59, 59, tzinfo=UTC)
    _finished(db, yesterday, started=None, completed=None, duration=None)
    _finished(db, yesterday, started=None, completed=None, duration=None)

    assert _budget(db).usage().runs_today == 0


def test_a_run_at_exactly_midnight_belongs_to_the_new_day(db: Database) -> None:
    midnight = datetime(2026, 5, 4, 0, 0, 0, tzinfo=UTC)
    _queued(db, midnight)
    _queued(db, midnight - timedelta(milliseconds=1))

    assert _budget(db).usage().runs_today == 1


def test_a_queued_run_counts_as_a_run(db: Database) -> None:
    _queued(db, _ago(1))

    usage = _budget(db).usage()

    assert usage.runs_today == 1
    assert usage.minutes_today == 0.0


def test_counts_are_correct_after_a_restart(db: Database) -> None:
    for minutes_ago in (300, 200):
        _short_run(db, minutes_ago, minutes=10)
    before = _budget(db).check()

    # A new instance holds no state of its own: everything comes from the table.
    after = _budget(db).check()

    assert after == before
    assert after.usage.runs_today == 2
    assert after.usage.minutes_today == pytest.approx(20)


def test_runs_of_every_origin_are_counted(db: Database) -> None:
    repository = OpencodeRunRepository(db)
    first = _short_run(db, 400)
    # An API-submitted run with a session, a retry, and a nudge-style one-shot.
    repository.create(
        created_at=iso(_ago(300)), prompt="manual", session_id="ses_manual"
    )
    _queued(db, _ago(200), retry_of=first)

    assert _budget(db, max_runs=3).check().gate is BudgetGate.DAILY_RUN_CAP
    assert _budget(db, max_runs=3).usage().runs_today == 3


# --- minutes cap --------------------------------------------------------------------


def test_minutes_cap_trips_at_the_ceiling(db: Database) -> None:
    _short_run(db, 300, minutes=30)
    _short_run(db, 200, minutes=29)
    assert _budget(db, max_minutes=60).check().allowed is True

    _short_run(db, 100, minutes=1)

    verdict = _budget(db, max_minutes=60, max_runs=10).check()
    assert verdict.gate is BudgetGate.DAILY_MINUTES_CAP
    assert verdict.gate.value == "daily_minutes_cap"
    assert verdict.usage.minutes_today == pytest.approx(60)


def test_a_running_run_counts_its_elapsed_time(db: Database) -> None:
    _running(db, _ago(50), started=_ago(45))

    usage = _budget(db).usage()

    assert usage.runs_today == 1
    assert usage.minutes_today == pytest.approx(45)


def test_a_running_run_over_the_cap_is_reported_not_cancelled(db: Database) -> None:
    run_id = _running(db, _ago(100), started=_ago(90))

    verdict = _budget(db, max_minutes=60).check()

    # The caller sees a refused *next* start; nothing here touches the live run.
    assert verdict.gate is BudgetGate.DAILY_MINUTES_CAP
    run = OpencodeRunRepository(db).get(run_id)
    assert run is not None
    assert run.status == "running"


def test_a_run_with_a_future_start_counts_zero(db: Database) -> None:
    _running(db, _ago(1), started=_NOW + timedelta(minutes=5))

    assert _budget(db).usage().minutes_today == 0.0


def test_a_finished_run_without_duration_falls_back_to_its_timestamps(
    db: Database,
) -> None:
    started = _ago(100)
    _finished(
        db,
        started,
        started=started,
        completed=started + timedelta(minutes=7),
        duration=None,
        status="failed",
    )

    assert _budget(db).usage().minutes_today == pytest.approx(7)


def test_a_finished_run_never_counts_negative_time(db: Database) -> None:
    started = _ago(100)
    _finished(
        db,
        started,
        started=started,
        completed=started - timedelta(minutes=3),
        duration=None,
        status="failed",
    )

    assert _budget(db).usage().minutes_today == 0.0


@pytest.mark.parametrize("status", ["succeeded", "failed", "timeout", "cancelled"])
def test_a_run_that_never_started_counts_zero_minutes(
    db: Database, status: str
) -> None:
    _finished(
        db,
        _ago(100),
        started=None,
        completed=_ago(99),
        duration=None,
        status=status,
    )

    usage = _budget(db).usage()

    assert usage.runs_today == 1
    assert usage.minutes_today == 0.0


def test_a_started_run_with_no_end_and_no_duration_counts_zero(db: Database) -> None:
    started = _ago(100)
    _finished(db, started, started=started, completed=None, duration=None)

    assert _budget(db).usage().minutes_today == 0.0


# --- cooldown -----------------------------------------------------------------------


def test_cooldown_blocks_until_the_gap_has_passed(db: Database) -> None:
    _short_run(db, 5)

    verdict = _budget(db, min_gap=15).check()

    assert verdict.gate is BudgetGate.COOLDOWN
    assert verdict.gate.value == "cooldown"
    assert verdict.usage.last_run_ended_at == _ago(5)


def test_cooldown_ends_exactly_at_the_gap(db: Database) -> None:
    _short_run(db, 15)

    assert _budget(db, min_gap=15).check().allowed is True
    assert _budget(db, min_gap=16).check().gate is BudgetGate.COOLDOWN


def test_a_zero_gap_never_cools_down(db: Database) -> None:
    _short_run(db, 0)

    assert _budget(db, min_gap=0).check().allowed is True


def test_the_newest_end_decides_the_cooldown(db: Database) -> None:
    _short_run(db, 60)
    _short_run(db, 3)
    _short_run(db, 30)

    assert _budget(db, min_gap=15, max_runs=10).check().gate is BudgetGate.COOLDOWN


def test_a_running_run_is_not_a_cooldown(db: Database) -> None:
    _running(db, _ago(10), started=_ago(9))

    assert _budget(db, min_gap=60).check().allowed is True


def test_a_run_from_yesterday_that_ended_today_cools_down(db: Database) -> None:
    now = datetime(2026, 5, 4, 0, 10, 0, tzinfo=UTC)
    created = datetime(2026, 5, 3, 23, 50, 0, tzinfo=UTC)
    _finished(
        db,
        created,
        started=created,
        completed=datetime(2026, 5, 4, 0, 5, 0, tzinfo=UTC),
        duration=900,
    )

    verdict = _budget(db, min_gap=15, now=now).check()

    # It is yesterday's run (not counted today) but its end still cools down.
    assert verdict.usage.runs_today == 0
    assert verdict.gate is BudgetGate.COOLDOWN


def test_an_old_run_does_not_cool_down(db: Database) -> None:
    long_ago = _NOW - timedelta(days=5)
    _finished(
        db,
        long_ago,
        started=long_ago,
        completed=long_ago + timedelta(minutes=1),
        duration=60,
    )

    verdict = _budget(db, min_gap=15).check()

    assert verdict.allowed is True
    assert verdict.usage.last_run_ended_at is None


# --- gate order ---------------------------------------------------------------------


def test_the_run_cap_wins_over_the_minutes_cap_and_the_cooldown(
    db: Database,
) -> None:
    _short_run(db, 200, minutes=40)
    _short_run(db, 100, minutes=40)
    _short_run(db, 1, minutes=40)

    verdict = _budget(db, max_runs=3, max_minutes=60, min_gap=30).check()

    assert verdict.gate is BudgetGate.DAILY_RUN_CAP


def test_the_minutes_cap_wins_over_the_cooldown(db: Database) -> None:
    _short_run(db, 2, minutes=90)

    verdict = _budget(db, max_runs=3, max_minutes=60, min_gap=30).check()

    assert verdict.gate is BudgetGate.DAILY_MINUTES_CAP


# --- timezone -----------------------------------------------------------------------


def test_the_day_boundary_is_local_midnight(db: Database) -> None:
    # 2026-05-04 16:00 UTC is 2026-05-05 01:00 in Tokyo; Tokyo's day began at
    # 2026-05-04 15:00 UTC.
    now = datetime(2026, 5, 4, 16, 0, 0, tzinfo=UTC)
    _queued(db, datetime(2026, 5, 4, 14, 59, 0, tzinfo=UTC))  # Tokyo "yesterday"
    _queued(db, datetime(2026, 5, 4, 15, 0, 0, tzinfo=UTC))  # Tokyo "today"

    assert _budget(db, timezone=_TOKYO, now=now).usage().runs_today == 1
    assert _budget(db, timezone=UTC, now=now).usage().runs_today == 2


def test_the_day_length_follows_dst(db: Database) -> None:
    # New York springs forward on 2026-03-08: that local day is 23 hours long, so
    # the next day starts at 04:00 UTC (EDT), not 05:00.
    now = datetime(2026, 3, 8, 12, 0, 0, tzinfo=UTC)
    _queued(db, datetime(2026, 3, 9, 3, 59, 0, tzinfo=UTC))  # still the 8th locally
    _queued(db, datetime(2026, 3, 9, 4, 0, 0, tzinfo=UTC))  # the 9th locally

    budget = _budget(db, timezone=_NEW_YORK, now=now)

    assert budget.usage().runs_today == 1


@pytest.fixture
def host_zone_tokyo(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("TZ", "Asia/Tokyo")
    time_module.tzset()
    yield
    monkeypatch.undo()
    time_module.tzset()


@pytest.mark.usefixtures("host_zone_tokyo")
def test_no_timezone_means_the_host_zone(db: Database) -> None:
    now = datetime(2026, 5, 4, 16, 0, 0, tzinfo=UTC)
    _queued(db, datetime(2026, 5, 4, 14, 59, 0, tzinfo=UTC))
    _queued(db, datetime(2026, 5, 4, 15, 0, 0, tzinfo=UTC))

    assert _budget(db, timezone=None, now=now).usage().runs_today == 1


def test_a_naive_clock_is_refused(db: Database) -> None:
    budget = AgendaBudget(
        OpencodeRunRepository(db),
        max_runs_per_day=1,
        max_run_minutes_per_day=1,
        min_gap_minutes=0,
        clock=lambda: datetime(2026, 5, 4, 12, 0, 0),
    )

    with pytest.raises(ValueError, match="timezone-aware"):
        budget.check()


# --- construction and presentation --------------------------------------------------


def test_from_settings_reads_the_ceilings_and_the_zone(db: Database) -> None:
    settings = OpencodeSettings(
        timezone="Asia/Tokyo",
        agenda=OpencodeAgendaSettings(
            max_runs_per_day=2, max_run_minutes_per_day=30, min_gap_minutes=5
        ),
    )
    now = datetime(2026, 5, 4, 16, 0, 0, tzinfo=UTC)
    _queued(db, datetime(2026, 5, 4, 15, 30, 0, tzinfo=UTC))
    _short_run(db, 1, now=now)

    budget = AgendaBudget.from_settings(
        settings, OpencodeRunRepository(db), clock=lambda: now
    )

    verdict = budget.check()
    assert verdict.usage.max_runs == 2
    assert verdict.usage.max_minutes == 30
    # Two runs today in Tokyo (the second ended a minute ago, inside the 5 minute
    # gap): the run cap is checked first.
    assert verdict.gate is BudgetGate.DAILY_RUN_CAP


def test_the_summary_reads_n_of_m_runs_used_today(db: Database) -> None:
    _short_run(db, 100)

    assert _budget(db, max_runs=4).usage().runs_summary == "1 of 4 runs used today"


def test_the_default_clock_is_the_real_one(db: Database) -> None:
    budget = AgendaBudget(
        OpencodeRunRepository(db),
        max_runs_per_day=1,
        max_run_minutes_per_day=1,
        min_gap_minutes=0,
    )

    assert budget.check() == BudgetVerdict(
        gate=None,
        usage=BudgetUsage(0, 0.0, 1, 1, None),
    )
