"""`AgendaStartHandler` — the Heart's gated start of the day's work. See issue #99 (M12,
Daily Autonomy Loop).

The decision at the core of M12: **inside deterministic gates, the Heart's `act` means
"start work now".** This amends M9's "the Heart never creates new work" line. Nothing
else changes about what the Heart is allowed to influence:

- The Heart's output is consumed only as act / don't act (`decision is
  TickDecision.ACT`). This handler is never given the model's reply (the loop parses it
  into a `TickDecision` first), and it never chooses the prompt, the session or the
  time.
- The *whether* is gated deterministically, in order: agenda enabled, in the work
  window, intake not paused, no active run, cooldown elapsed, daily cap not reached
  (`ansina.opencode.agenda_gates.AgendaGates`). Any failing gate means nothing starts
  and the journal names the first one.
- The *what* is the operator's template: the handler itself picks `kickoff_prompt` when
  today has no session yet, else `continue_prompt`, and submits it into the daily
  session (`OpencodeRunService.submit(..., use_daily_session=True)`), tagging the run
  `origin = agenda`.

Gated by `[heart.tick] agenda_start` **and** `[opencode.agenda] enabled` (both default
`false`): `build_tick_loop` never constructs this handler otherwise, leaving the exact
pre-#99 handler graph, the same verified-no-op discipline as #64/#79.

Every `act` tick writes one second `heart_journal` row sharing the tick's number
(append-only, like `BrainEscalationHandler`/`OpencodeInterventionHandler`): `started`
(with the run id and which template), `gated` (with the first failing gate), or `error`
when every gate passed but `submit()` still refused (a race with the kill switch or the
queue). A refusal never raises into the loop, so it can never trip the circuit breaker.
"""

from __future__ import annotations

import functools
from typing import Protocol

import anyio.to_thread

from ansina.auth.clock import Clock, iso, utc_now
from ansina.errors import AnsinaError
from ansina.heart.journal import AgendaStartStatus, HeartJournalRepository
from ansina.heart.tick.decision import TickDecision
from ansina.heart.tick.snapshot import TickPrompt
from ansina.heart.tick.sources.agenda_state import AgendaFactsProbe
from ansina.opencode.agenda import Agenda
from ansina.opencode.agenda_gates import StartGate
from ansina.opencode.events import RunRequest
from ansina.opencode.repository import OpencodeRun, OpencodeRunOrigin

# A refusal message must still never grow a journal row without limit.
_MAX_DETAIL_LENGTH = 500

_KICKOFF = "kickoff"
_CONTINUE = "continue"


class AgendaStartTarget(Protocol):
    """The one call this handler makes on the executor — satisfied structurally by
    `ansina.opencode.service.OpencodeRunService`. The signature carries a
    `RunRequest` the handler built from an operator template and two fixed flags; no
    other input exists.
    """

    async def submit(
        self,
        request: RunRequest,
        *,
        use_daily_session: bool,
        origin: OpencodeRunOrigin,
    ) -> OpencodeRun: ...


class AgendaStartHandler:
    """The `DecisionHandler` (issue #99). See module docstring."""

    def __init__(
        self,
        gates: AgendaFactsProbe,
        agenda: Agenda,
        target: AgendaStartTarget,
        repository: HeartJournalRepository,
        *,
        max_entries: int,
        retention_days: int,
        clock: Clock = utc_now,
    ) -> None:
        self._gates = gates
        self._agenda = agenda
        self._target = target
        self._repository = repository
        self._max_entries = max_entries
        self._retention_days = retention_days
        self._clock = clock

    async def handle(
        self,
        decision: TickDecision,
        prompt: TickPrompt,
        *,
        tick_number: int,
        duration_seconds: float,
    ) -> None:
        if decision is not TickDecision.ACT:
            return

        # Offloaded: the gates make several blocking sqlite reads, the same reason
        # `OpencodeInterventionHandler` offloads its policy.
        facts = await anyio.to_thread.run_sync(self._gates.facts)
        if facts.gate is not None:
            await self._journal(
                tick_number,
                prompt,
                outcome=AgendaStartStatus.GATED,
                gate=facts.gate,
            )
            return

        now = self._clock()
        if facts.has_session_today:
            template, text = _CONTINUE, self._agenda.continuation(now)
        else:
            template, text = _KICKOFF, self._agenda.kickoff(now)
        try:
            run = await self._target.submit(
                RunRequest(prompt=text),
                use_daily_session=True,
                origin=OpencodeRunOrigin.AGENDA,
            )
        except AnsinaError as exc:
            await self._journal(
                tick_number,
                prompt,
                outcome=AgendaStartStatus.ERROR,
                detail=str(exc)[:_MAX_DETAIL_LENGTH],
            )
            return
        await self._journal(
            tick_number,
            prompt,
            outcome=AgendaStartStatus.STARTED,
            run_id=run.id,
            detail=f"{template} prompt",
        )

    async def _journal(
        self,
        tick_number: int,
        prompt: TickPrompt,
        *,
        outcome: AgendaStartStatus,
        gate: StartGate | None = None,
        run_id: str | None = None,
        detail: str = "",
    ) -> None:
        await anyio.to_thread.run_sync(
            functools.partial(
                self._repository.append,
                created_at=iso(self._clock()),
                tick_number=tick_number,
                decision=TickDecision.ACT,
                note="",
                prompt_tokens=prompt.tokens,
                duration_seconds=0.0,
                max_entries=self._max_entries,
                retention_days=self._retention_days,
                opencode_run_id=run_id,
                opencode_detail=detail,
                agenda_outcome=outcome,
                agenda_gate=gate,
            )
        )
