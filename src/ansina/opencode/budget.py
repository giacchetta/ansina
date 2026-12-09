"""`AgendaBudget` — the hard daily ceiling on Heart-started runs. See issue #98 (M12,
Daily Autonomy Loop).

Three deterministic gates sit behind the Heart's yes/no: a cap on how many runs
may have started today (`daily_run_cap`), a cap on the wall-clock minutes those runs
used (`daily_minutes_cap`), and a cooldown between a run ending and the next start
(`cooldown`). `check()` names the first one that trips, in that order, or `None`.

What is counted and what is gated are deliberately different:

- **Counted: every run, whatever its origin** — Heart-started, API-submitted,
  retries, nudges — read straight from `opencode_runs`, so the cap cannot be
  sidestepped by starting work some other way, and a restart loses nothing.
- **Gated: Heart-started runs only.** This class only answers; the caller (the
  Heart's start gate) is the only place that acts on the answer. A manual
  `POST /opencode/runs`, `pause_intake` and interventions are never blocked by it,
  and a cap never cancels a run already in progress.

"Today" is the calendar day in `[opencode] timezone` (empty = the host's zone), the
same day boundary as `ansina.opencode.daily_session`. A run belongs to the day its
row was created. Its minutes are `duration_seconds` once it ended, the time since
`started_at` while it runs, and `0` while it is only queued. A run swept to `failed`
after a crash has no duration; it counts `completed_at - started_at`, which can
overstate by the downtime — the safe direction for a ceiling.

The cooldown looks at the newest `completed_at` among today's and the previous
day's runs (a run created late yesterday may end today).

Pure apart from one `OpencodeRunRepository` read per call: the clock is injected,
nothing is cached, nothing is written.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from enum import StrEnum
from typing import Self

from ansina.auth.clock import Clock, iso, parse_iso, utc_now
from ansina.config.settings import OpencodeSettings
from ansina.opencode.repository import OpencodeRunRepository, RunTiming

_ACTIVE_STATUSES = frozenset({"queued", "running"})


class BudgetGate(StrEnum):
    """The gate names the Heart's journal records when a start is refused."""

    DAILY_RUN_CAP = "daily_run_cap"
    DAILY_MINUTES_CAP = "daily_minutes_cap"
    COOLDOWN = "cooldown"


@dataclass(frozen=True, slots=True)
class BudgetUsage:
    """What today has used, next to the ceilings it is measured against."""

    runs_today: int
    minutes_today: float
    max_runs: int
    max_minutes: int
    last_run_ended_at: datetime | None

    @property
    def runs_summary(self) -> str:
        """`"N of M runs used today"`, for the Heart's state snapshot."""
        return f"{self.runs_today} of {self.max_runs} runs used today"


@dataclass(frozen=True, slots=True)
class BudgetVerdict:
    """`gate` is the first tripped gate, or `None` when a Heart start is allowed."""

    gate: BudgetGate | None
    usage: BudgetUsage

    @property
    def allowed(self) -> bool:
        return self.gate is None


class AgendaBudget:
    """Computes today's usage from `opencode_runs` and checks it against the
    `[opencode.agenda]` ceilings. `timezone=None` means the host's zone.
    """

    def __init__(
        self,
        repository: OpencodeRunRepository,
        *,
        max_runs_per_day: int,
        max_run_minutes_per_day: int,
        min_gap_minutes: int,
        timezone: tzinfo | None = None,
        clock: Clock = utc_now,
    ) -> None:
        self._repository = repository
        self._max_runs = max_runs_per_day
        self._max_minutes = max_run_minutes_per_day
        self._min_gap = timedelta(minutes=min_gap_minutes)
        self._timezone = timezone
        self._clock = clock

    @classmethod
    def from_settings(
        cls,
        settings: OpencodeSettings,
        repository: OpencodeRunRepository,
        *,
        clock: Clock = utc_now,
    ) -> Self:
        agenda = settings.agenda
        return cls(
            repository,
            max_runs_per_day=agenda.max_runs_per_day,
            max_run_minutes_per_day=agenda.max_run_minutes_per_day,
            min_gap_minutes=agenda.min_gap_minutes,
            timezone=settings.zone,
            clock=clock,
        )

    def usage(self) -> BudgetUsage:
        return self.check().usage

    def check(self) -> BudgetVerdict:
        """Reads today's runs once and returns the verdict with the usage behind it."""
        now = self._now()
        local_day = now.astimezone(self._timezone).date()
        today_start = self._day_start(local_day)
        tomorrow_start = self._day_start(local_day + timedelta(days=1))
        timings = self._repository.run_timings_between(
            iso(today_start - timedelta(days=1)), iso(tomorrow_start)
        )
        today = [t for t in timings if t.created_at >= iso(today_start)]
        last_ended = max(
            (parse_iso(t.completed_at) for t in timings if t.completed_at),
            default=None,
        )
        usage = BudgetUsage(
            runs_today=len(today),
            minutes_today=sum(_run_seconds(t, now) for t in today) / 60,
            max_runs=self._max_runs,
            max_minutes=self._max_minutes,
            last_run_ended_at=last_ended,
        )
        return BudgetVerdict(gate=self._tripped(usage, now), usage=usage)

    def _tripped(self, usage: BudgetUsage, now: datetime) -> BudgetGate | None:
        if usage.runs_today >= self._max_runs:
            return BudgetGate.DAILY_RUN_CAP
        if usage.minutes_today >= self._max_minutes:
            return BudgetGate.DAILY_MINUTES_CAP
        if (
            usage.last_run_ended_at is not None
            and now < usage.last_run_ended_at + self._min_gap
        ):
            return BudgetGate.COOLDOWN
        return None

    def _now(self) -> datetime:
        now = self._clock()
        if now.tzinfo is None:
            raise ValueError("clock must return a timezone-aware datetime")
        return now

    def _day_start(self, day: date) -> datetime:
        """Local midnight of `day` as a UTC instant. A naive datetime means the
        host's zone to `astimezone`, which is what `timezone=None` stands for.
        """
        midnight = datetime.combine(day, time.min)
        if self._timezone is not None:
            midnight = midnight.replace(tzinfo=self._timezone)
        return midnight.astimezone(UTC)


def _run_seconds(timing: RunTiming, now: datetime) -> float:
    """Wall-clock seconds one run has used: nothing before it started, the live
    elapsed time while it is queued/running, else its recorded duration.
    """
    if timing.started_at is None:
        return 0.0
    started = parse_iso(timing.started_at)
    if timing.status in _ACTIVE_STATUSES:
        return max(0.0, (now - started).total_seconds())
    if timing.duration_seconds is not None:
        return timing.duration_seconds
    if timing.completed_at is not None:
        return max(0.0, (parse_iso(timing.completed_at) - started).total_seconds())
    return 0.0
