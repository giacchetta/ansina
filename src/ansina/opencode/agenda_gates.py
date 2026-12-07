"""`AgendaGates` — the deterministic gates in front of the Heart's start. See issue #99
(M12, Daily Autonomy Loop).

Inside these gates the Heart's `act` means "start work now": the Heart says *whether*,
the operator's templates say *what*, the clock and the budget say *when*. This module
is the one place that decides whether starting is allowed, so the facts the Heart reads
in its snapshot (`AgendaStateSource`) and the gates the start handler enforces
(`AgendaStartHandler`) can never disagree.

`facts()` reads the current state and names the first failing gate, in this order:

1. `disabled`: `[opencode.agenda] enabled` is false.
2. `outside_window`: not a work day, or outside `work_start` <= now < `work_end`.
3. `intake_paused`: the operator's (or the Heart's) kill switch is set.
4. `run_active`: a run is queued or running; one executor, one run at a time.
5. The daily budget (`ansina.opencode.budget`): `cooldown`, `daily_run_cap` or
   `daily_minutes_cap`, whichever `AgendaBudget.check()` reports first.

Nothing here knows about the board: it sees runs, sessions, the clock and the budget,
and nothing about what the work is. Reads only (a handful of small queries); nothing is
cached or written, and the clock is injected.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Self

from ansina.auth.clock import Clock, utc_now
from ansina.config.settings import OpencodeSettings
from ansina.opencode.agenda import Agenda
from ansina.opencode.budget import AgendaBudget
from ansina.opencode.daily_session import DailySessionService, OpencodeSessionRepository
from ansina.opencode.repository import OpencodeRunRepository
from ansina.storage.database import Database


class StartGate(StrEnum):
    """The gate names the journal records (`heart_journal.agenda_gate`'s own `CHECK`).
    The last three are `ansina.opencode.budget.BudgetGate`'s values verbatim.
    """

    DISABLED = "disabled"
    OUTSIDE_WINDOW = "outside_window"
    INTAKE_PAUSED = "intake_paused"
    RUN_ACTIVE = "run_active"
    COOLDOWN = "cooldown"
    DAILY_RUN_CAP = "daily_run_cap"
    DAILY_MINUTES_CAP = "daily_minutes_cap"


@dataclass(frozen=True, slots=True)
class AgendaFacts:
    """Everything the Heart's snapshot reports and the start handler checks.

    `gate` is the first failing gate, or `None` when a start is allowed.
    `minutes_since_last_run` is `None` when no run has ended (today or yesterday);
    `last_run_outcome` is the newest ended run's status, or `None`.
    """

    window_open: bool
    has_session_today: bool
    active_runs: int
    intake_paused: bool
    minutes_since_last_run: float | None
    last_run_outcome: str | None
    runs_today: int
    max_runs_per_day: int
    gate: StartGate | None

    @property
    def executor_idle(self) -> bool:
        return self.active_runs == 0

    @property
    def start_allowed(self) -> bool:
        return self.gate is None


class AgendaGates:
    """Reads the live state and applies the gates. `intake_paused` is a callable
    because the flag lives in memory on `OpencodeRunService`.
    """

    def __init__(
        self,
        *,
        enabled: bool,
        agenda: Agenda,
        budget: AgendaBudget,
        runs: OpencodeRunRepository,
        daily_sessions: DailySessionService,
        intake_paused: Callable[[], bool],
        clock: Clock = utc_now,
    ) -> None:
        self._enabled = enabled
        self._agenda = agenda
        self._budget = budget
        self._runs = runs
        self._daily_sessions = daily_sessions
        self._intake_paused = intake_paused
        self._clock = clock

    @classmethod
    def from_settings(
        cls,
        settings: OpencodeSettings,
        db: Database,
        *,
        intake_paused: Callable[[], bool],
        clock: Clock = utc_now,
    ) -> Self:
        runs = OpencodeRunRepository(db)
        return cls(
            enabled=settings.agenda.enabled,
            agenda=Agenda.from_settings(settings),
            budget=AgendaBudget.from_settings(settings, runs, clock=clock),
            runs=runs,
            daily_sessions=DailySessionService(
                OpencodeSessionRepository(db), timezone=settings.zone, clock=clock
            ),
            intake_paused=intake_paused,
            clock=clock,
        )

    def facts(self) -> AgendaFacts:
        now = self._clock()
        verdict = self._budget.check()
        usage = verdict.usage
        window_open = self._agenda.in_work_window(now)
        intake_paused = self._intake_paused()
        counts = self._runs.counts_by_status()
        active_runs = counts.get("queued", 0) + counts.get("running", 0)
        return AgendaFacts(
            window_open=window_open,
            has_session_today=(
                self._daily_sessions.session_for(self._daily_sessions.today())
                is not None
            ),
            active_runs=active_runs,
            intake_paused=intake_paused,
            minutes_since_last_run=_minutes_since(usage.last_run_ended_at, now),
            last_run_outcome=self._runs.last_finished_status(),
            runs_today=usage.runs_today,
            max_runs_per_day=usage.max_runs,
            gate=self._first_failing(
                window_open=window_open,
                intake_paused=intake_paused,
                active_runs=active_runs,
                budget_gate=None if verdict.gate is None else verdict.gate.value,
            ),
        )

    def _first_failing(
        self,
        *,
        window_open: bool,
        intake_paused: bool,
        active_runs: int,
        budget_gate: str | None,
    ) -> StartGate | None:
        if not self._enabled:
            return StartGate.DISABLED
        if not window_open:
            return StartGate.OUTSIDE_WINDOW
        if intake_paused:
            return StartGate.INTAKE_PAUSED
        if active_runs:
            return StartGate.RUN_ACTIVE
        if budget_gate is not None:
            return StartGate(budget_gate)
        return None


def _minutes_since(ended: datetime | None, now: datetime) -> float | None:
    if ended is None:
        return None
    return max(0.0, (now - ended).total_seconds() / 60)
