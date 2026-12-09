"""`Agenda` — the operator's work window and prompt templates. See issue #97 (M12,
Daily Autonomy Loop).

Pure and side-effect free: it reads `[opencode.agenda]` (validated at load by
`ansina.config.settings.OpencodeAgendaSettings`) and `[opencode] timezone`, and
answers two questions for whoever decides to start work — "is this instant inside
the work window?" and "what is today's kickoff/continue/handoff prompt?". It starts
nothing and talks to nothing.

The prompts are the operator's own text. The only transformation is substituting the
two placeholders `{date}` and `{weekday}`; no model ever edits them.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, tzinfo
from typing import Self

from ansina.config.settings import (
    AGENDA_WEEKDAY_NAMES,
    AGENDA_WEEKDAYS,
    OpencodeSettings,
    render_agenda_template,
)


@dataclass(frozen=True, slots=True)
class Agenda:
    """Work window (`work_days`, `work_start` inclusive, `work_end` exclusive, all in
    `timezone`; `None` = the host's zone) plus the three prompt templates.
    """

    work_days: frozenset[int]  # `datetime.date.weekday()`: Monday == 0
    work_start: time
    work_end: time
    timezone: tzinfo | None
    kickoff_prompt: str
    continue_prompt: str
    handoff_prompt: str

    @classmethod
    def from_settings(cls, settings: OpencodeSettings) -> Self:
        agenda = settings.agenda
        return cls(
            work_days=frozenset(AGENDA_WEEKDAYS.index(day) for day in agenda.work_days),
            work_start=agenda.work_start,
            work_end=agenda.work_end,
            timezone=settings.zone,
            kickoff_prompt=agenda.kickoff_prompt,
            continue_prompt=agenda.continue_prompt,
            handoff_prompt=agenda.handoff_prompt,
        )

    def in_work_window(self, now: datetime) -> bool:
        """Whether the instant `now` falls on a work day between `work_start`
        (inclusive) and `work_end` (exclusive) on the local wall clock.

        The instant is converted to the zone first, so the local weekday is the one
        that counts (23:30 UTC on a Tuesday is already Wednesday in Tokyo) and a DST
        change moves the window with the wall clock rather than the UTC offset.
        """
        local = self._local(now)
        return (
            local.weekday() in self.work_days
            and self.work_start <= local.time() < self.work_end
        )

    def day_has_ended(self, day: str, now: datetime) -> bool:
        """Whether the working day `day` (`YYYY-MM-DD`, a local date) is over at `now`:
        a later local date, or the same date at or after `work_end`. This is when
        the end-of-day step closes that day's session, and it stays true forever
        after, so a daemon that was down at `work_end` catches up when it returns.
        """
        local = self._local(now)
        ended_on = date.fromisoformat(day)
        return local.date() > ended_on or (
            local.date() == ended_on and local.time() >= self.work_end
        )

    def kickoff(self, now: datetime) -> str:
        """The prompt sent when the day's session is created."""
        return self._render(self.kickoff_prompt, now)

    def continuation(self, now: datetime) -> str:
        """The prompt sent on every later start the same day."""
        return self._render(self.continue_prompt, now)

    def handoff(self, now: datetime) -> str:
        """The prompt of the end-of-day handoff run."""
        return self._render(self.handoff_prompt, now)

    def _local(self, now: datetime) -> datetime:
        if now.tzinfo is None:
            raise ValueError("now must be timezone-aware")
        return now.astimezone(self.timezone)

    def _render(self, template: str, now: datetime) -> str:
        local = self._local(now)
        return render_agenda_template(
            template,
            date=local.date().isoformat(),
            weekday=AGENDA_WEEKDAY_NAMES[local.weekday()],
        )
