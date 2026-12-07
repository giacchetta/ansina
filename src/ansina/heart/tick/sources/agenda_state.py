"""`AgendaStateSource` — the tick loop's fourth `StateSnapshotSource`. See issue #99
(M12, Daily Autonomy Loop).

It tells the Heart the facts a "should work start now?" decision needs: is the work
window open, is the executor idle or busy, has today's session started, how long ago
the last run ended and how it went, and how much of the daily run budget is used.
Inside the deterministic gates (`ansina.opencode.agenda_gates`) the Heart's `act` means
"start work now", so the first item is worded to make that reading natural: "window
open, executor idle, no run today" reads as work pending. It never mentions the board
(the Heart cannot see it) or any prompt text.

Registered only together with `AgendaStartHandler`, i.e. only when `[heart.tick]
agenda_start` and `[opencode.agenda] enabled` are both true, so the default prompt is
unchanged. Depends on one small structural `Protocol` (`AgendaFactsProbe`), satisfied by
`ansina.opencode.agenda_gates.AgendaGates`, like the other sources' probes.

**Priority band**: every item sits at 20, above the nominal bands (`DaemonStateSource`
10, `OpencodeStateSource` info 5) and below every fault band (50, 100), so a live fault
is still the last thing dropped and the journal note of an `act` tick explains the
start decision when nothing is wrong:

    DaemonStateSource fault    = 100
    OpencodeStateSource fault  =  50
    AgendaStateSource          =  20   <- this module
    DaemonStateSource nominal  =  10
    OpencodeStateSource info   =   5
    DaemonStateSource activity/background = 0
    RecentJournalSource        = -10
"""

from __future__ import annotations

from typing import Protocol

from ansina.heart.tick.snapshot import SnapshotItem
from ansina.opencode.agenda_gates import AgendaFacts, StartGate

_PRIORITY = 20

_GATE_REASON: dict[StartGate, str] = {
    StartGate.DISABLED: "the agenda is switched off",
    StartGate.OUTSIDE_WINDOW: "the work window is closed",
    StartGate.INTAKE_PAUSED: "intake is paused",
    StartGate.RUN_ACTIVE: "a run is already in progress",
    StartGate.COOLDOWN: "the previous run ended too recently",
    StartGate.DAILY_RUN_CAP: "today's run limit is reached",
    StartGate.DAILY_MINUTES_CAP: "today's run-time limit is reached",
}


class AgendaFactsProbe(Protocol):
    """The one read this source needs — satisfied structurally by
    `ansina.opencode.agenda_gates.AgendaGates`. Synchronous: `collect()` already runs
    in a worker thread (`TickLoop.tick_once()` offloads it).
    """

    def facts(self) -> AgendaFacts: ...


class AgendaStateSource:
    """A `StateSnapshotSource` over the daily agenda's live state. `collect()` reads
    the probe fresh every call and returns exactly five items, always, so the prompt
    shape is stable.
    """

    name = "agenda_state"

    def __init__(self, probe: AgendaFactsProbe) -> None:
        self._probe = probe

    def collect(self) -> tuple[SnapshotItem, ...]:
        facts = self._probe.facts()
        return (
            self._item(_verdict_text(facts)),
            self._item(
                "Work window: open (a work day, inside work hours)."
                if facts.window_open
                else "Work window: closed."
            ),
            self._item(_executor_text(facts)),
            self._item(_today_text(facts)),
            self._item(_last_run_text(facts)),
        )

    def _item(self, text: str) -> SnapshotItem:
        return SnapshotItem(source=self.name, text=text, priority=_PRIORITY)


def _verdict_text(facts: AgendaFacts) -> str:
    if facts.gate is None:
        text = "Work is pending: the work window is open and the executor is idle."
        if facts.runs_today == 0:
            text += " No run has started today."
        return text
    return f"No work should start now: {_GATE_REASON[facts.gate]}."


def _executor_text(facts: AgendaFacts) -> str:
    state = (
        "idle" if facts.executor_idle else f"busy ({facts.active_runs} run(s) active)"
    )
    intake = "paused" if facts.intake_paused else "open"
    return f"OpenCode executor: {state}. Intake {intake}."


def _today_text(facts: AgendaFacts) -> str:
    session = "already started" if facts.has_session_today else "not started yet"
    return (
        f"Today's OpenCode session: {session}. "
        f"{facts.runs_today} of {facts.max_runs_per_day} runs used today."
    )


def _last_run_text(facts: AgendaFacts) -> str:
    if facts.minutes_since_last_run is None or facts.last_run_outcome is None:
        return "No OpenCode run has finished recently."
    return (
        f"Last OpenCode run ended {facts.minutes_since_last_run:.0f} minute(s) ago: "
        f"{facts.last_run_outcome}."
    )
