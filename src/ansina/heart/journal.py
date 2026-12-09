"""`heart_journal` — a durable, readable trace of what every completed tick decided.
See issue #55.

Heart domain, not `auth/repositories.py`: this table has nothing to do with RBAC, and
nothing here is gated by a permission check (that's `api/routes/heart_journal.py`'s
job). Mirrors `auth.repositories.LoginAttemptRepository`'s shape closely — same
`Database.connection()`/`Database.transaction()` foundation, same caller-supplied-clock
discipline, same "bounded retention swept as a side effect of the write path" pattern
`LoginThrottle.record_failure` already established for `login_attempts`.

`JournalEntry.id` is a `uuid.uuid4().hex` string, the same convention
`auth/repositories.py`'s `_new_id()` already uses for every other table in this
codebase.

`TickDecision` (`heart.tick.decision`) is only ever imported here under
`TYPE_CHECKING`, with one deferred, function-scoped import in `JournalEntry.from_row`
for its single real runtime use — never at module scope. `heart.tick`'s own package
`__init__` imports this module (via `journal_handler.py`/`loop.py`/
`sources/recent_journal.py`), so a module-scope `from ansina.heart.tick.decision
import TickDecision` here would make `ansina.heart.journal` and `ansina.heart.tick`
need each other fully initialized before either can finish — which Python's import
system can't satisfy regardless of which one a caller touches first, since
`ansina.heart.tick.decision` (a submodule) can't be reached without first running
`ansina.heart.tick`'s own `__init__.py`. Deferring the one real runtime need avoids
that entirely: by the time `from_row()` is ever actually called, the whole package
graph has long finished importing.
"""

from __future__ import annotations

import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, Self

from ansina.auth.clock import iso, parse_iso
from ansina.storage.database import Database

if TYPE_CHECKING:
    from ansina.heart.tick.decision import TickDecision
    from ansina.opencode.agenda_gates import StartGate
    from ansina.opencode.interventions import OpencodeAction


class BrainEscalationStatus(StrEnum):
    """What happened when `heart.tick.brain_escalation_handler.BrainEscalationHandler`
    tried to hand an `escalate` decision to `BrainProvider.stream()`. See issue #64.

    Defined here, not in `heart.tick.brain_escalation_handler` (where the handler that
    produces it lives): `heart_journal.brain_status`'s own `CHECK` constraint is a fact
    about *this table's* schema — the same reason `TickDecision` would live here too if
    it didn't already exist in `heart.tick.decision` for an unrelated, older reason (see
    this module's own docstring on the deferred import that avoids). No circular-import
    risk here either way, since nothing outside this module needs to define it.
    """

    CALLED = "called"
    DECLINED = "declined"
    ERROR = "error"


class OpencodeInterventionStatus(StrEnum):
    """What happened when `heart.tick.opencode_intervention_handler
    .OpencodeInterventionHandler` attempted an `OpencodeAction` against a run. See
    issue #79.

    Defined here, not in `ansina.opencode.interventions` (where `OpencodeAction`
    itself lives): `heart_journal.opencode_outcome`'s own `CHECK` constraint is a
    fact about *this table's* schema — the identical reasoning
    `BrainEscalationStatus` above already documents for the same split (the action
    lives downstack in the domain it acts on; the outcome enum lives here, next to
    this table's other status enum, since both are facts about this schema).
    """

    APPLIED = "applied"
    DECLINED = "declined"
    UNSUPPORTED = "unsupported"
    ERROR = "error"


class AgendaStartStatus(StrEnum):
    """What `heart.tick.agenda_start_handler.AgendaStartHandler` did with an `act`
    decision. See issue #99. Defined here for the same reason as the two enums above:
    `heart_journal.agenda_outcome`'s `CHECK` is a fact about this table's schema.

    `STARTED`: a run was submitted. `GATED`: a deterministic gate refused (the
    journal row names it in `agenda_gate`). `ERROR`: every gate passed but `submit()`
    still refused (a race with the kill switch or the queue), so nothing started.
    """

    STARTED = "started"
    GATED = "gated"
    ERROR = "error"


@dataclass(frozen=True, slots=True)
class JournalEntry:
    """A row in `heart_journal` — one completed tick's decision and (for `act`/
    `escalate`) the code-generated note explaining what triggered it.

    `brain_status`/`brain_detail`/`brain_prompt_tokens`/`brain_completion_tokens`
    (issue #64) are `None`/`""` for every `idle`/`act` row and for an `escalate` row
    that predates this issue — they're only ever set on the *second* row
    `heart.tick.brain_escalation_handler.BrainEscalationHandler` appends after a
    `JournalDecisionHandler`-written `escalate` row, sharing its `tick_number`.
    Defaulted here so every pre-#64 `JournalEntry(...)` construction (tests
    included) stays valid.
    """

    id: str
    created_at: str
    tick_number: int
    decision: TickDecision
    note: str
    prompt_tokens: int
    duration_seconds: float
    brain_status: BrainEscalationStatus | None = None
    brain_detail: str = ""
    brain_prompt_tokens: int | None = None
    brain_completion_tokens: int | None = None
    opencode_run_id: str | None = None
    opencode_action: OpencodeAction | None = None
    opencode_outcome: OpencodeInterventionStatus | None = None
    opencode_detail: str = ""
    agenda_outcome: AgendaStartStatus | None = None
    agenda_gate: StartGate | None = None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Self:
        # Deferred imports — see this module's own docstring for why `TickDecision`
        # is never imported at module scope here; `OpencodeAction` follows the
        # identical reasoning for the new, symmetric heart->opencode direction
        # (issue #79): `ansina.opencode` imports nothing from `ansina.heart`, so
        # there is no real import cycle here, but keeping both deferred imports in
        # the same place/shape avoids a module-scope import of a package this
        # module's own callers don't all need loaded.
        from ansina.heart.tick.decision import TickDecision
        from ansina.opencode.agenda_gates import StartGate
        from ansina.opencode.interventions import OpencodeAction

        brain_status = row["brain_status"]
        opencode_action = row["opencode_action"]
        opencode_outcome = row["opencode_outcome"]
        agenda_outcome = row["agenda_outcome"]
        agenda_gate = row["agenda_gate"]
        return cls(
            id=row["id"],
            created_at=row["created_at"],
            tick_number=row["tick_number"],
            decision=TickDecision(row["decision"]),
            note=row["note"],
            prompt_tokens=row["prompt_tokens"],
            duration_seconds=row["duration_seconds"],
            brain_status=(
                BrainEscalationStatus(brain_status)
                if brain_status is not None
                else None
            ),
            brain_detail=row["brain_detail"],
            brain_prompt_tokens=row["brain_prompt_tokens"],
            brain_completion_tokens=row["brain_completion_tokens"],
            opencode_run_id=row["opencode_run_id"],
            opencode_action=(
                OpencodeAction(opencode_action) if opencode_action is not None else None
            ),
            opencode_outcome=(
                OpencodeInterventionStatus(opencode_outcome)
                if opencode_outcome is not None
                else None
            ),
            opencode_detail=row["opencode_detail"],
            agenda_outcome=(
                AgendaStartStatus(agenda_outcome)
                if agenda_outcome is not None
                else None
            ),
            agenda_gate=StartGate(agenda_gate) if agenda_gate is not None else None,
        )


class HeartJournalRepository:
    """CRUD on `heart_journal`. Policy-free, like `CredentialRepository.set_password`:
    retention *numbers* (`max_entries`/`retention_days`) are always supplied by the
    caller (`heart.tick.journal_handler.JournalDecisionHandler`, reading
    `HeartSettings.journal`), never read from config here.
    """

    def __init__(self, db: Database) -> None:
        self._db = db

    def append(
        self,
        *,
        created_at: str,
        tick_number: int,
        decision: TickDecision,
        note: str,
        prompt_tokens: int,
        duration_seconds: float,
        max_entries: int,
        retention_days: int,
        brain_status: BrainEscalationStatus | None = None,
        brain_detail: str = "",
        brain_prompt_tokens: int | None = None,
        brain_completion_tokens: int | None = None,
        opencode_run_id: str | None = None,
        opencode_action: OpencodeAction | None = None,
        opencode_outcome: OpencodeInterventionStatus | None = None,
        opencode_detail: str = "",
        agenda_outcome: AgendaStartStatus | None = None,
        agenda_gate: StartGate | None = None,
    ) -> JournalEntry:
        """Inserts one row, then sweeps bounded retention as a documented side
        effect — the same "sweep on the already-writing path" shape
        `LoginThrottle.record_failure` uses for `login_attempts`.

        `brain_status`/`brain_detail`/`brain_prompt_tokens`/`brain_completion_tokens`
        (issue #64) are optional, keyword-only, and default to "no Brain interaction" —
        every caller before issue #64 (`JournalDecisionHandler`) is unaffected.
        `heart.tick.brain_escalation_handler.BrainEscalationHandler` is the one caller
        that passes them, appending a *second* row for the same `tick_number` (this
        repository is deliberately append-only — see the class docstring — so a second
        row, not an update to the first, is how a later-arriving Brain-call outcome is
        recorded).

        `opencode_run_id`/`opencode_action`/`opencode_outcome`/`opencode_detail`
        (issue #79) are the symmetric widening for a bounded Heart intervention on the
        OpenCode executor — optional, keyword-only, defaulting to "no intervention."
        `heart.tick.opencode_intervention_handler.OpencodeInterventionHandler` is the
        one caller that passes them, appending its own second row the same way
        `BrainEscalationHandler` does (sharing `tick_number`, `decision=
        TickDecision.ACT`) — except for its `ESCALATE_TO_BRAIN` action, which
        populates *both* this widening's columns and the `brain_*` ones above on one
        shared second row, reusing the existing Brain-call journaling rather than
        inventing a second one.

        `agenda_outcome`/`agenda_gate` (issue #99) are the widening for the Heart's
        gated start: `heart.tick.agenda_start_handler.AgendaStartHandler` appends its
        own second row the same way, with `opencode_run_id` the run it started (if
        any), `opencode_detail` a short code-generated detail, and `agenda_gate` the
        first failing gate when the outcome is `gated`.
        """
        entry_id = uuid.uuid4().hex
        with self._db.transaction() as cursor:
            cursor.execute(
                """
                INSERT INTO heart_journal
                    (id, created_at, tick_number, decision, note, prompt_tokens,
                     duration_seconds, brain_status, brain_detail,
                     brain_prompt_tokens, brain_completion_tokens,
                     opencode_run_id, opencode_action, opencode_outcome,
                     opencode_detail, agenda_outcome, agenda_gate)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry_id,
                    created_at,
                    tick_number,
                    decision.value,
                    note,
                    prompt_tokens,
                    duration_seconds,
                    brain_status.value if brain_status is not None else None,
                    brain_detail,
                    brain_prompt_tokens,
                    brain_completion_tokens,
                    opencode_run_id,
                    opencode_action.value if opencode_action is not None else None,
                    opencode_outcome.value if opencode_outcome is not None else None,
                    opencode_detail,
                    agenda_outcome.value if agenda_outcome is not None else None,
                    agenda_gate.value if agenda_gate is not None else None,
                ),
            )
            row = cursor.execute(
                "SELECT * FROM heart_journal WHERE id = ?", (entry_id,)
            ).fetchone()
        entry = JournalEntry.from_row(row)
        self.sweep(
            parse_iso(created_at),
            max_entries=max_entries,
            retention_days=retention_days,
        )
        return entry

    def list_recent(
        self, *, limit: int, since: str | None = None
    ) -> list[JournalEntry]:
        """Newest-first, up to `limit` rows. `since` (an ISO 8601 string) filters to
        `created_at > since` by direct string comparison, no parse — the same
        lexicographic-ISO-8601-sorts-as-text property `SudoGrantRepository.find_active`
        already relies on for `expires_at > ?`.
        """
        if since is None:
            rows = (
                self._db.connection()
                .execute(
                    "SELECT * FROM heart_journal "
                    "ORDER BY created_at DESC, id DESC LIMIT ?",
                    (limit,),
                )
                .fetchall()
            )
        else:
            rows = (
                self._db.connection()
                .execute(
                    "SELECT * FROM heart_journal WHERE created_at > ? "
                    "ORDER BY created_at DESC, id DESC LIMIT ?",
                    (since, limit),
                )
                .fetchall()
            )
        return [JournalEntry.from_row(row) for row in rows]

    def sweep(self, now: datetime, *, max_entries: int, retention_days: int) -> int:
        """Deletes every row that is either older than `retention_days` *or* outside
        the newest `max_entries` — two independent bounds, not one, the same
        reasoning `LoginAttemptRepository.delete_expired`'s two separate cutoffs
        document: nothing guarantees one bound is tighter than the other, so a row
        failing either test must go. Returns the number of rows deleted.
        """
        cutoff = iso(now - timedelta(days=retention_days))
        with self._db.transaction() as cursor:
            cursor.execute(
                """
                DELETE FROM heart_journal
                 WHERE created_at < ?
                    OR id NOT IN (
                        SELECT id FROM heart_journal
                        ORDER BY created_at DESC, id DESC
                        LIMIT ?
                    )
                """,
                (cutoff, max_entries),
            )
            return cursor.rowcount
