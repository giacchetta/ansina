from __future__ import annotations

from datetime import UTC, datetime, time
from zoneinfo import ZoneInfo

import pytest

from ansina.config.settings import OpencodeAgendaSettings, OpencodeSettings
from ansina.opencode.agenda import Agenda


def _agenda(
    *,
    timezone: str = "UTC",
    work_days: tuple[str, ...] = ("mon", "tue", "wed", "thu", "fri"),
    work_start: str = "09:00",
    work_end: str = "18:00",
    kickoff: str = "Kick off {weekday} {date}.",
    continuation: str = "Continue {date}.",
    handoff: str = "Hand off {weekday}.",
) -> Agenda:
    return Agenda.from_settings(
        OpencodeSettings(
            timezone=timezone,
            agenda=OpencodeAgendaSettings.model_validate(
                {
                    "enabled": True,
                    "work_days": work_days,
                    "work_start": work_start,
                    "work_end": work_end,
                    "kickoff_prompt": kickoff,
                    "continue_prompt": continuation,
                    "handoff_prompt": handoff,
                }
            ),
        )
    )


def _utc(
    year: int, month: int, day: int, hour: int = 0, minute: int = 0, second: int = 0
) -> datetime:
    return datetime(year, month, day, hour, minute, second, tzinfo=UTC)


def test_from_settings_maps_weekdays_zone_and_prompts() -> None:
    agenda = _agenda(timezone="Europe/Madrid", work_days=("mon", "sun"))

    assert agenda.work_days == frozenset({0, 6})
    assert agenda.work_start == time(9, 0)
    assert agenda.work_end == time(18, 0)
    assert agenda.timezone == ZoneInfo("Europe/Madrid")
    assert agenda.kickoff_prompt == "Kick off {weekday} {date}."


def test_empty_timezone_means_the_host_zone() -> None:
    settings = OpencodeSettings(timezone="")

    assert Agenda.from_settings(settings).timezone is None


# 2026-05-04 is a Monday.


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (_utc(2026, 5, 4, 8, 59, 59), False),
        (_utc(2026, 5, 4, 9, 0), True),  # start is inclusive
        (_utc(2026, 5, 4, 17, 59, 59), True),
        (_utc(2026, 5, 4, 18, 0), False),  # end is exclusive
        (_utc(2026, 5, 4, 0, 0), False),
        (_utc(2026, 5, 8, 12, 0), True),  # Friday
        (_utc(2026, 5, 9, 12, 0), False),  # Saturday
        (_utc(2026, 5, 10, 12, 0), False),  # Sunday
    ],
)
def test_in_work_window_utc(now: datetime, expected: bool) -> None:
    assert _agenda().in_work_window(now) is expected


def test_in_work_window_uses_the_local_weekday_across_midnight() -> None:
    # Mon 23:30 UTC is already Tue 08:30 in Tokyo (UTC+9): the zone, not UTC,
    # picks the day.
    tokyo = _agenda(timezone="Asia/Tokyo", work_days=("tue",), work_start="08:00")
    assert tokyo.in_work_window(_utc(2026, 5, 4, 23, 30)) is True
    assert tokyo.in_work_window(_utc(2026, 5, 4, 22, 30)) is False  # Tue 07:30 local

    # Fri 22:00 UTC is already Sat 07:00 in Tokyo; Fri 01:00 UTC is Fri 10:00.
    friday_only = _agenda(timezone="Asia/Tokyo", work_days=("fri",))
    assert friday_only.in_work_window(_utc(2026, 5, 8, 22, 0)) is False  # Sat local
    assert friday_only.in_work_window(_utc(2026, 5, 8, 1, 0)) is True  # Fri 10:00


def test_in_work_window_utc_evening_is_the_previous_local_day() -> None:
    # Tue 03:00 UTC is Mon 23:00 in New York: outside hours Monday, and Tuesday
    # 09:00 local is not until 13:00 UTC.
    new_york = _agenda(timezone="America/New_York", work_days=("mon", "tue"))
    assert new_york.in_work_window(_utc(2026, 5, 5, 3, 0)) is False
    assert new_york.in_work_window(_utc(2026, 5, 5, 12, 59)) is False
    assert new_york.in_work_window(_utc(2026, 5, 5, 13, 0)) is True


def test_in_work_window_follows_the_wall_clock_across_spring_forward() -> None:
    # US DST began Sun 2026-03-08. 09:00 New York is 14:00 UTC on Fri 03-06 (EST)
    # but 13:00 UTC on Mon 03-09 (EDT): the window moves with the wall clock.
    agenda = _agenda(timezone="America/New_York")

    assert agenda.in_work_window(_utc(2026, 3, 6, 13, 59)) is False
    assert agenda.in_work_window(_utc(2026, 3, 6, 14, 0)) is True
    assert agenda.in_work_window(_utc(2026, 3, 9, 12, 59)) is False
    assert agenda.in_work_window(_utc(2026, 3, 9, 13, 0)) is True
    # 18:00 local closes at 23:00 UTC on Friday (EST) but 22:00 UTC on Monday (EDT).
    assert agenda.in_work_window(_utc(2026, 3, 6, 22, 59)) is True
    assert agenda.in_work_window(_utc(2026, 3, 6, 23, 0)) is False
    assert agenda.in_work_window(_utc(2026, 3, 9, 21, 59)) is True
    assert agenda.in_work_window(_utc(2026, 3, 9, 22, 0)) is False


def test_in_work_window_follows_the_wall_clock_across_fall_back() -> None:
    # US DST ended Sun 2026-11-01. 09:00 New York: 13:00 UTC on Fri 10-30 (EDT),
    # 14:00 UTC on Mon 11-02 (EST).
    agenda = _agenda(timezone="America/New_York")

    assert agenda.in_work_window(_utc(2026, 10, 30, 13, 0)) is True
    assert agenda.in_work_window(_utc(2026, 11, 2, 13, 59)) is False
    assert agenda.in_work_window(_utc(2026, 11, 2, 14, 0)) is True


def test_in_work_window_inside_a_repeated_and_a_skipped_hour() -> None:
    # A window sitting on the DST transition hour itself. Sun 2026-03-08 02:00
    # New York never happens (clocks jump 02:00 -> 03:00); Sun 2026-11-01 01:00
    # happens twice. Both instants of the repeated hour read 01:30 local.
    early = _agenda(
        timezone="America/New_York",
        work_days=("sun",),
        work_start="01:00",
        work_end="03:30",
    )

    # 06:59 UTC is 01:59 EST; 07:00 UTC is 03:00 EDT (02:xx skipped).
    assert early.in_work_window(_utc(2026, 3, 8, 6, 59)) is True
    assert early.in_work_window(_utc(2026, 3, 8, 7, 0)) is True
    assert early.in_work_window(_utc(2026, 3, 8, 7, 30)) is False  # 03:30 EDT

    repeated = _agenda(
        timezone="America/New_York",
        work_days=("sun",),
        work_start="01:00",
        work_end="02:00",
    )
    assert repeated.in_work_window(_utc(2026, 11, 1, 5, 30)) is True  # 01:30 EDT
    assert repeated.in_work_window(_utc(2026, 11, 1, 6, 30)) is True  # 01:30 EST
    assert repeated.in_work_window(_utc(2026, 11, 1, 7, 0)) is False  # 02:00 EST


def test_in_work_window_with_the_host_zone(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TZ", "Asia/Tokyo")
    import time as time_module

    time_module.tzset()
    try:
        agenda = _agenda(timezone="", work_days=("tue",), work_start="08:00")
        assert agenda.in_work_window(_utc(2026, 5, 4, 23, 30)) is True
    finally:
        monkeypatch.undo()
        time_module.tzset()


def test_in_work_window_requires_an_aware_datetime() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        _agenda().in_work_window(datetime(2026, 5, 4, 12, 0))


def test_prompts_render_the_local_date_and_weekday() -> None:
    agenda = _agenda(timezone="Asia/Tokyo")
    now = _utc(2026, 5, 4, 23, 30)  # Tue 2026-05-05 08:30 in Tokyo

    assert agenda.kickoff(now) == "Kick off Tuesday 2026-05-05."
    assert agenda.continuation(now) == "Continue 2026-05-05."
    assert agenda.handoff(now) == "Hand off Tuesday."


@pytest.mark.parametrize(
    ("day", "name"),
    [
        (4, "Monday"),
        (5, "Tuesday"),
        (6, "Wednesday"),
        (7, "Thursday"),
        (8, "Friday"),
        (9, "Saturday"),
        (10, "Sunday"),
    ],
)
def test_weekday_names_are_english_and_complete(day: int, name: str) -> None:
    assert _agenda(kickoff="{weekday}").kickoff(_utc(2026, 5, day, 12, 0)) == name


def test_prompt_text_is_otherwise_untouched() -> None:
    agenda = _agenda(kickoff="  Use skill `daily-plan` $HOME %s\n\n{date} {date}  ")

    assert (
        agenda.kickoff(_utc(2026, 5, 4, 12, 0))
        == "  Use skill `daily-plan` $HOME %s\n\n2026-05-04 2026-05-04  "
    )


def test_prompt_rendering_requires_an_aware_datetime() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        _agenda().kickoff(datetime(2026, 5, 4, 12, 0))


# --- issue #101: day_has_ended -------------------------------------------------------


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (datetime(2026, 5, 4, 9, 0, tzinfo=UTC), False),  # the day has barely begun
        (datetime(2026, 5, 4, 17, 59, 59, tzinfo=UTC), False),  # one second to go
        (datetime(2026, 5, 4, 18, 0, tzinfo=UTC), True),  # work_end is exclusive
        (datetime(2026, 5, 4, 23, 59, tzinfo=UTC), True),
        (datetime(2026, 5, 5, 0, 0, tzinfo=UTC), True),  # a later date, always over
        (datetime(2026, 5, 7, 9, 0, tzinfo=UTC), True),  # a daemon down for days
        (datetime(2026, 5, 3, 23, 0, tzinfo=UTC), False),  # an earlier date
    ],
)
def test_day_has_ended(now: datetime, expected: bool) -> None:
    assert _agenda().day_has_ended("2026-05-04", now) is expected


def test_day_has_ended_uses_the_local_wall_clock() -> None:
    agenda = _agenda(timezone="America/New_York")
    # 21:59 UTC is 17:59 in New York (EDT): still the working day there ...
    assert not agenda.day_has_ended(
        "2026-05-04", datetime(2026, 5, 4, 21, 59, tzinfo=UTC)
    )
    # ... and 22:00 UTC is 18:00 local: over.
    assert agenda.day_has_ended("2026-05-04", datetime(2026, 5, 4, 22, 0, tzinfo=UTC))
    # 02:00 UTC on the 5th is still the evening of the 4th in New York, so a day
    # that began at that local date has ended (past 18:00) but "the 5th" has not.
    assert not agenda.day_has_ended(
        "2026-05-05", datetime(2026, 5, 5, 2, 0, tzinfo=UTC)
    )


def test_day_has_ended_requires_an_aware_datetime() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        _agenda().day_has_ended("2026-05-04", datetime(2026, 5, 4, 19, 0))
