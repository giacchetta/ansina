from __future__ import annotations

import logging
from datetime import UTC, datetime, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from ansina.auth.clock import iso
from ansina.opencode.daily_session import (
    DailySessionService,
    OpencodeSessionRepository,
)
from ansina.storage.database import Database
from ansina.storage.migrator import run_migrations

_NEW_YORK = ZoneInfo("America/New_York")
_TOKYO = ZoneInfo("Asia/Tokyo")
_NOW = datetime(2026, 5, 1, 12, 0, 0, tzinfo=UTC)


def _service(
    db: Database,
    *,
    timezone: tzinfo | None = None,
    now: datetime = _NOW,
) -> tuple[DailySessionService, OpencodeSessionRepository]:
    repository = OpencodeSessionRepository(db)
    return DailySessionService(repository, timezone=timezone, clock=lambda: now), (
        repository
    )


# --- repository ---------------------------------------------------------------------


def test_get_for_day_is_none_when_nothing_is_recorded(db: Database) -> None:
    assert OpencodeSessionRepository(db).get_for_day("2026-05-01") is None


def test_create_records_an_active_session_for_the_day(db: Database) -> None:
    repository = OpencodeSessionRepository(db)

    session = repository.create(
        session_id="ses_1", day="2026-05-01", created_at=iso(_NOW)
    )

    assert session.id == "ses_1"
    assert session.day == "2026-05-01"
    assert session.created_at == iso(_NOW)
    assert session.status == "active"
    assert session.compacted_at is None
    assert session.seeded_from is None
    assert repository.get_for_day("2026-05-01") == session


def test_create_persists_seeded_from(db: Database) -> None:
    repository = OpencodeSessionRepository(db)

    session = repository.create(
        session_id="ses_2",
        day="2026-05-02",
        created_at=iso(_NOW),
        seeded_from="ses_1",
    )

    assert session.seeded_from == "ses_1"


def test_create_returns_the_existing_row_when_the_day_is_taken(db: Database) -> None:
    repository = OpencodeSessionRepository(db)
    first = repository.create(
        session_id="ses_1", day="2026-05-01", created_at=iso(_NOW)
    )

    second = repository.create(
        session_id="ses_other", day="2026-05-01", created_at=iso(_NOW)
    )

    assert second == first
    assert repository.get_for_day("2026-05-01") == first


def test_mark_compacted_moves_active_to_compacted(db: Database) -> None:
    repository = OpencodeSessionRepository(db)
    repository.create(session_id="ses_1", day="2026-05-01", created_at=iso(_NOW))

    session = repository.mark_compacted("ses_1", compacted_at=iso(_NOW))

    assert session.status == "compacted"
    assert session.compacted_at == iso(_NOW)


def test_mark_compacted_refuses_an_unknown_or_already_compacted_session(
    db: Database,
) -> None:
    repository = OpencodeSessionRepository(db)
    repository.create(session_id="ses_1", day="2026-05-01", created_at=iso(_NOW))
    repository.mark_compacted("ses_1", compacted_at=iso(_NOW))

    with pytest.raises(AssertionError):
        repository.mark_compacted("ses_1", compacted_at=iso(_NOW))
    with pytest.raises(AssertionError):
        repository.mark_compacted("missing", compacted_at=iso(_NOW))


def test_mark_closed_moves_active_to_closed_and_records_why(db: Database) -> None:
    repository = OpencodeSessionRepository(db)
    repository.create(session_id="ses_1", day="2026-05-01", created_at=iso(_NOW))

    session = repository.mark_closed("ses_1", closed_at=iso(_NOW), detail="no model")

    assert session.status == "closed"
    assert session.closed_at == iso(_NOW)
    assert session.close_detail == "no model"
    assert session.compacted_at is None
    assert repository.get_for_day("2026-05-01") == session


def test_a_fresh_session_has_no_close_record(db: Database) -> None:
    session = OpencodeSessionRepository(db).create(
        session_id="ses_1", day="2026-05-01", created_at=iso(_NOW)
    )

    assert (session.closed_at, session.close_detail) == (None, "")


def test_mark_closed_refuses_an_unknown_or_already_ended_session(db: Database) -> None:
    repository = OpencodeSessionRepository(db)
    repository.create(session_id="ses_1", day="2026-05-01", created_at=iso(_NOW))
    repository.create(session_id="ses_2", day="2026-05-02", created_at=iso(_NOW))
    repository.mark_closed("ses_1", closed_at=iso(_NOW), detail="x")
    repository.mark_compacted("ses_2", compacted_at=iso(_NOW))

    for session_id in ("ses_1", "ses_2", "missing"):
        with pytest.raises(AssertionError):
            repository.mark_closed(session_id, closed_at=iso(_NOW), detail="again")


def test_list_active_is_the_active_sessions_oldest_day_first(db: Database) -> None:
    repository = OpencodeSessionRepository(db)
    for session_id, day in (
        ("c", "2026-05-03"),
        ("a", "2026-05-01"),
        ("b", "2026-05-02"),
    ):
        repository.create(session_id=session_id, day=day, created_at=iso(_NOW))
    repository.mark_compacted("b", compacted_at=iso(_NOW))

    assert [s.id for s in repository.list_active()] == ["a", "c"]


def test_list_active_is_empty_with_no_sessions(db: Database) -> None:
    assert OpencodeSessionRepository(db).list_active() == []


def test_latest_before_is_the_newest_earlier_day_whatever_its_status(
    db: Database,
) -> None:
    repository = OpencodeSessionRepository(db)
    for session_id, day in (
        ("a", "2026-05-01"),
        ("b", "2026-05-02"),
        ("c", "2026-05-04"),
    ):
        repository.create(session_id=session_id, day=day, created_at=iso(_NOW))
    repository.mark_closed("b", closed_at=iso(_NOW), detail="x")

    before = repository.latest_before("2026-05-04")
    assert before is not None and (before.id, before.status) == ("b", "closed")
    assert repository.latest_before("2026-05-02") is not None
    assert repository.latest_before("2026-05-01") is None


def test_status_check_constraint_rejects_an_unknown_status(db: Database) -> None:
    import sqlite3

    with pytest.raises(sqlite3.IntegrityError):
        db.connection().execute(
            "INSERT INTO opencode_sessions (id, day, created_at, status) "
            "VALUES ('s', '2026-05-01', 'x', 'bogus')"
        )


# --- DailySessionService.today(): day boundaries -----------------------------------


def test_today_is_the_local_date_in_the_configured_zone(db: Database) -> None:
    # 03:30 UTC on May 2nd is still the evening of May 1st in New York ...
    service, _ = _service(
        db, timezone=_NEW_YORK, now=datetime(2026, 5, 2, 3, 30, tzinfo=UTC)
    )
    assert service.today() == "2026-05-01"


def test_today_rolls_over_at_local_midnight_not_utc_midnight(db: Database) -> None:
    before = datetime(2026, 5, 2, 3, 59, 59, tzinfo=UTC)  # 23:59:59 EDT
    after = datetime(2026, 5, 2, 4, 0, 0, tzinfo=UTC)  # 00:00:00 EDT
    assert _service(db, timezone=_NEW_YORK, now=before)[0].today() == "2026-05-01"
    assert _service(db, timezone=_NEW_YORK, now=after)[0].today() == "2026-05-02"


def test_today_in_a_zone_ahead_of_utc_differs_from_the_utc_date(db: Database) -> None:
    now = datetime(2026, 5, 1, 20, 0, tzinfo=UTC)  # 05:00 on May 2nd in Tokyo
    assert _service(db, timezone=_TOKYO, now=now)[0].today() == "2026-05-02"
    assert _service(db, timezone=UTC, now=now)[0].today() == "2026-05-01"


def test_today_across_spring_forward_dst(db: Database) -> None:
    # New York skipped 02:00-03:00 on 2026-03-08: local midnight is EST (05:00 UTC),
    # 23:59 that night is EDT (03:59 UTC next day).
    start = datetime(2026, 3, 8, 5, 0, tzinfo=UTC)
    end = datetime(2026, 3, 9, 3, 59, tzinfo=UTC)
    nxt = datetime(2026, 3, 9, 4, 0, tzinfo=UTC)
    assert _service(db, timezone=_NEW_YORK, now=start)[0].today() == "2026-03-08"
    assert _service(db, timezone=_NEW_YORK, now=end)[0].today() == "2026-03-08"
    assert _service(db, timezone=_NEW_YORK, now=nxt)[0].today() == "2026-03-09"


def test_today_across_fall_back_dst(db: Database) -> None:
    # New York repeated 01:00-02:00 on 2026-11-01 (a 25-hour day): local midnight is
    # EDT (04:00 UTC), the next midnight is EST (05:00 UTC).
    start = datetime(2026, 11, 1, 4, 0, tzinfo=UTC)
    repeated = datetime(2026, 11, 1, 6, 30, tzinfo=UTC)  # 01:30 EST, second pass
    end = datetime(2026, 11, 2, 4, 59, tzinfo=UTC)
    nxt = datetime(2026, 11, 2, 5, 0, tzinfo=UTC)
    assert _service(db, timezone=_NEW_YORK, now=start)[0].today() == "2026-11-01"
    assert _service(db, timezone=_NEW_YORK, now=repeated)[0].today() == "2026-11-01"
    assert _service(db, timezone=_NEW_YORK, now=end)[0].today() == "2026-11-01"
    assert _service(db, timezone=_NEW_YORK, now=nxt)[0].today() == "2026-11-02"


def test_today_with_no_timezone_uses_the_host_zone(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    monkeypatch.setenv("TZ", "Asia/Tokyo")
    time.tzset()
    try:
        now = datetime(2026, 5, 1, 20, 0, tzinfo=UTC)  # May 2nd, 05:00 in Tokyo
        assert _service(db, timezone=None, now=now)[0].today() == "2026-05-02"
    finally:
        monkeypatch.undo()
        time.tzset()


def test_now_returns_the_injected_clock_value(db: Database) -> None:
    assert _service(db)[0].now() == _NOW


# --- DailySessionService.session_for / record_created ------------------------------


def test_session_for_is_none_before_any_session_is_recorded(db: Database) -> None:
    service, _ = _service(db)
    assert service.session_for("2026-05-01") is None


def test_two_runs_on_one_day_share_the_session(db: Database) -> None:
    service, _ = _service(db)
    day = service.today()

    assert service.record_created("ses_1", day=day) is True

    assert service.session_for(day) == "ses_1"
    assert service.session_for(service.today()) == "ses_1"


def test_a_new_day_has_no_session_yet(db: Database) -> None:
    service, _ = _service(db, timezone=_NEW_YORK, now=_NOW)
    service.record_created("ses_1", day=service.today())

    next_day = _service(
        db, timezone=_NEW_YORK, now=datetime(2026, 5, 2, 12, 0, tzinfo=UTC)
    )[0]

    assert next_day.session_for(next_day.today()) is None


def test_session_for_ignores_a_compacted_session(db: Database) -> None:
    service, repository = _service(db)
    service.record_created("ses_1", day="2026-05-01")
    repository.mark_compacted("ses_1", compacted_at=iso(_NOW))

    assert service.session_for("2026-05-01") is None


def test_record_created_reports_a_lost_same_day_race(
    db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    service, _ = _service(db)
    service.record_created("ses_1", day="2026-05-01")

    with caplog.at_level(logging.WARNING):
        recorded = service.record_created("ses_2", day="2026-05-01")

    assert recorded is False
    assert service.session_for("2026-05-01") == "ses_1"
    assert any("another session already owns" in r.getMessage() for r in caplog.records)


def test_restarting_keeps_todays_session(tmp_path: Path) -> None:
    path = tmp_path / "restart.db"
    first = Database(path)
    first.connect()
    run_migrations(first)
    service, _ = _service(first)
    service.record_created("ses_1", day=service.today())
    first.close()

    second = Database(path)
    second.connect()
    try:
        restarted, _ = _service(second)
        assert restarted.session_for(restarted.today()) == "ses_1"
    finally:
        second.close()


# --- issue #101: previous_session() and seeded_from ---------------------------------


def test_previous_session_is_the_newest_earlier_day(db: Database) -> None:
    service, repository = _service(db)
    repository.create(session_id="ses_0", day="2026-04-30", created_at=iso(_NOW))
    repository.create(session_id="ses_1", day="2026-05-01", created_at=iso(_NOW))

    previous = service.previous_session("2026-05-02")
    assert previous is not None and previous.id == "ses_1"
    previous = service.previous_session("2026-05-01")
    assert previous is not None and previous.id == "ses_0"
    assert service.previous_session("2026-04-30") is None


def test_record_created_can_record_the_session_it_forked(db: Database) -> None:
    service, repository = _service(db)

    assert service.record_created("ses_2", day="2026-05-02", seeded_from="ses_1")

    stored = repository.get_for_day("2026-05-02")
    assert stored is not None and stored.seeded_from == "ses_1"
