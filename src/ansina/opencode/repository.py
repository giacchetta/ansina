"""`opencode_runs` — the mutable run-status table. See issue #77.

Opencode domain, not `auth/repositories.py`: this table has nothing to do with RBAC,
and nothing here is gated by a permission check (that's `api/routes/opencode_runs.py`'s
job). Mirrors `ansina.heart.journal.HeartJournalRepository`'s shape closely — same
`Database.connection()`/`Database.transaction()` foundation, same caller-supplied-clock
discipline, same "bounded retention swept as a side effect" pattern — but
**mutable**, not append-only: see `0012_opencode_runs.sql`'s own header comment for
why a run's lifecycle is tracked as "what is true right now" here, while the
append-only trace of that same lifecycle is the telemetry stream
(`ansina.opencode.telemetry.OpencodeTelemetryWriter`, issue #76), not this table.

`OpencodeRun.id` is a `uuid.uuid4().hex` string, the same convention
`auth/repositories.py`'s `_new_id()` and `HeartJournalRepository.append` already use.
"""

from __future__ import annotations

import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Self

from ansina.auth.clock import iso
from ansina.storage.database import Database

# A run's status is never updated once it reaches one of these — enforced by
# `update_status()` below, not merely documented.
_TERMINAL_STATUSES: frozenset[str] = frozenset(
    {"succeeded", "failed", "timeout", "cancelled"}
)
_ACTIVE_STATUSES: tuple[str, ...] = ("queued", "running")


class OpencodeRunOrigin(StrEnum):
    """Who started a run — `opencode_runs.origin`'s own `CHECK` (migration `0018`).

    `MANUAL` is every run submitted through the API and the default; `INTERVENTION` a
    Heart retry or nudge (`apply_intervention`); `AGENDA` a run the Heart's gated start
    began (`AgendaStartHandler`); `HANDOFF` the end-of-day handoff run (`DayCloser`),
    kept apart from `AGENDA` because it writes a summary, not code, so the "no diff
    produced" signal must not judge it.
    """

    MANUAL = "manual"
    INTERVENTION = "intervention"
    AGENDA = "agenda"
    HANDOFF = "handoff"

    @property
    def telemetry_value(self) -> str:
        """What the corpus contract's `submitted.origin` carries: the contract lists
        `manual|intervention|agenda` and counts the handoff as `agenda`, so a handoff
        reports `agenda` there rather than widening a consumer-facing enum.
        """
        return OpencodeRunOrigin.AGENDA.value if self is self.HANDOFF else self.value


@dataclass(frozen=True, slots=True)
class OpencodeRun:
    """A row in `opencode_runs` — the current state of one submitted run."""

    id: str
    created_at: str
    started_at: str | None
    completed_at: str | None
    status: str
    session_id: str | None
    prompt: str
    model: str | None
    agent: str | None
    exit_code: int | None
    error_detail: str
    event_count: int
    tool_call_count: int
    permission_denied_count: int
    parse_error_count: int
    prompt_tokens: int | None
    completion_tokens: int | None
    duration_seconds: float | None
    retry_of: str | None
    intervention_count: int
    origin: OpencodeRunOrigin = OpencodeRunOrigin.MANUAL
    edit_call_count: int = 0

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Self:
        return cls(
            id=row["id"],
            created_at=row["created_at"],
            started_at=row["started_at"],
            completed_at=row["completed_at"],
            status=row["status"],
            session_id=row["session_id"],
            prompt=row["prompt"],
            model=row["model"],
            agent=row["agent"],
            exit_code=row["exit_code"],
            error_detail=row["error_detail"],
            event_count=row["event_count"],
            tool_call_count=row["tool_call_count"],
            permission_denied_count=row["permission_denied_count"],
            parse_error_count=row["parse_error_count"],
            prompt_tokens=row["prompt_tokens"],
            completion_tokens=row["completion_tokens"],
            duration_seconds=row["duration_seconds"],
            retry_of=row["retry_of"],
            intervention_count=row["intervention_count"],
            origin=OpencodeRunOrigin(row["origin"]),
            edit_call_count=row["edit_call_count"],
        )


@dataclass(frozen=True, slots=True)
class RunTiming:
    """The few columns of a run the daily budget needs — never the prompt."""

    created_at: str
    status: str
    started_at: str | None
    completed_at: str | None
    duration_seconds: float | None


class OpencodeRunRepository:
    """CRUD + the one status mutator on `opencode_runs`."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def create(
        self,
        *,
        created_at: str,
        prompt: str,
        session_id: str | None = None,
        model: str | None = None,
        agent: str | None = None,
        retry_of: str | None = None,
        origin: OpencodeRunOrigin = OpencodeRunOrigin.MANUAL,
    ) -> OpencodeRun:
        """Inserts one `status='queued'` row. Never sweeps as a side effect, unlike
        `HeartJournalRepository.append()` — `OpencodeRunService.submit()` checks
        `count_active()` against `[opencode] queue_max_depth` itself *before* calling
        this, so a sweep here would only ever race against a service that has already
        made its own admission decision.
        """
        run_id = uuid.uuid4().hex
        with self._db.transaction() as cursor:
            cursor.execute(
                """
                INSERT INTO opencode_runs
                    (id, created_at, status, session_id, prompt, model, agent,
                     error_detail, retry_of, origin)
                VALUES (?, ?, 'queued', ?, ?, ?, ?, '', ?, ?)
                """,
                (
                    run_id,
                    created_at,
                    session_id,
                    prompt,
                    model,
                    agent,
                    retry_of,
                    origin.value,
                ),
            )
            row = cursor.execute(
                "SELECT * FROM opencode_runs WHERE id = ?", (run_id,)
            ).fetchone()
        return OpencodeRun.from_row(row)

    def update_status(
        self,
        run_id: str,
        status: str,
        *,
        started_at: str | None = None,
        completed_at: str | None = None,
        exit_code: int | None = None,
        error_detail: str | None = None,
        event_count: int | None = None,
        tool_call_count: int | None = None,
        permission_denied_count: int | None = None,
        edit_call_count: int | None = None,
        parse_error_count: int | None = None,
        prompt_tokens: int | None = None,
        completion_tokens: int | None = None,
        duration_seconds: float | None = None,
        intervention_count: int | None = None,
    ) -> OpencodeRun:
        """The one mutator. Every keyword past `status` is optional and, when
        omitted (`None`), leaves that column untouched via `COALESCE(?, column)` —
        so a caller only ever states the fields it actually knows this transition
        changed (e.g. `update_status(id, "running", started_at=now)` touches nothing
        about `exit_code`/counters).

        Refuses a transition out of a terminal status (`succeeded`/`failed`/
        `timeout`/`cancelled`) — implemented as a single `UPDATE ... WHERE id = ?
        AND status NOT IN (...)` plus a rowcount check, never a read-then-write
        race. A zero rowcount here is an internal invariant violation, not a
        client-facing condition: no designed route path can ever call this twice
        with a terminal status already set (`OpencodeRunService._execute`'s own
        state machine calls this at most once per terminal outcome per run), so
        this asserts rather than raising a typed `AnsinaError` — the same
        "`assert principal is not None`" shape `api/authorization.py`'s `require()`
        already uses for a condition only a bug, never a caller, could trigger.
        """
        with self._db.transaction() as cursor:
            cursor.execute(
                f"""
                UPDATE opencode_runs
                   SET status = ?,
                       started_at = COALESCE(?, started_at),
                       completed_at = COALESCE(?, completed_at),
                       exit_code = COALESCE(?, exit_code),
                       error_detail = COALESCE(?, error_detail),
                       event_count = COALESCE(?, event_count),
                       tool_call_count = COALESCE(?, tool_call_count),
                       permission_denied_count =
                           COALESCE(?, permission_denied_count),
                       edit_call_count = COALESCE(?, edit_call_count),
                       parse_error_count = COALESCE(?, parse_error_count),
                       prompt_tokens = COALESCE(?, prompt_tokens),
                       completion_tokens = COALESCE(?, completion_tokens),
                       duration_seconds = COALESCE(?, duration_seconds),
                       intervention_count = COALESCE(?, intervention_count)
                 WHERE id = ?
                   AND status NOT IN ({",".join("?" * len(_TERMINAL_STATUSES))})
                """,
                (
                    status,
                    started_at,
                    completed_at,
                    exit_code,
                    error_detail,
                    event_count,
                    tool_call_count,
                    permission_denied_count,
                    edit_call_count,
                    parse_error_count,
                    prompt_tokens,
                    completion_tokens,
                    duration_seconds,
                    intervention_count,
                    run_id,
                    *_TERMINAL_STATUSES,
                ),
            )
            assert cursor.rowcount == 1, (
                f"update_status({run_id!r}, {status!r}): no row updated — either "
                "the run does not exist, or its status is already terminal "
                "(a transition out of a terminal status is refused, never applied)"
            )
            row = cursor.execute(
                "SELECT * FROM opencode_runs WHERE id = ?", (run_id,)
            ).fetchone()
        return OpencodeRun.from_row(row)

    def get(self, run_id: str) -> OpencodeRun | None:
        row = (
            self._db.connection()
            .execute("SELECT * FROM opencode_runs WHERE id = ?", (run_id,))
            .fetchone()
        )
        return None if row is None else OpencodeRun.from_row(row)

    def list_recent(self, *, limit: int, since: str | None = None) -> list[OpencodeRun]:
        """Newest-first, up to `limit` rows — byte-for-byte the
        `HeartJournalRepository.list_recent` shape (`since` filters to
        `created_at > since` by direct string comparison, no parse, relying on the
        same lexicographic-ISO-8601-sorts-as-text property every caller-supplied-clock
        table in this codebase does).
        """
        if since is None:
            rows = (
                self._db.connection()
                .execute(
                    "SELECT * FROM opencode_runs "
                    "ORDER BY created_at DESC, id DESC LIMIT ?",
                    (limit,),
                )
                .fetchall()
            )
        else:
            rows = (
                self._db.connection()
                .execute(
                    "SELECT * FROM opencode_runs WHERE created_at > ? "
                    "ORDER BY created_at DESC, id DESC LIMIT ?",
                    (since, limit),
                )
                .fetchall()
            )
        return [OpencodeRun.from_row(row) for row in rows]

    def count_active(self) -> int:
        """How many rows are currently `queued` or `running` — the service's own
        backlog check (`OpencodeRunService.submit()` against
        `[opencode] queue_max_depth`) and a later issue's active-run count.
        """
        (count,) = (
            self._db.connection()
            .execute(
                "SELECT COUNT(*) FROM opencode_runs WHERE status IN (?, ?)",
                _ACTIVE_STATUSES,
            )
            .fetchone()
        )
        return int(count)

    def counts_by_status(self) -> dict[str, int]:
        """`{"queued": n, "running": n}` — one `GROUP BY` query against
        `idx_opencode_runs_status`, never a per-run scan. Issue #78's
        `OpencodeStateSource` needs the two counts split (unlike `count_active()`'s
        single combined total) so it can report them separately in its activity
        item; a status with zero current rows is omitted from the result rather
        than reported as an explicit `0`, so the caller decides the default.
        """
        rows = self._db.connection().execute(
            "SELECT status, COUNT(*) FROM opencode_runs "
            "WHERE status IN (?, ?) GROUP BY status",
            _ACTIVE_STATUSES,
        )
        return {row["status"]: int(row[1]) for row in rows}

    def list_running(self) -> list[OpencodeRun]:
        """Every `status = 'running'` row — the same `idx_opencode_runs_status`
        index `count_active()`/`counts_by_status()` already use, naturally bounded
        by `[opencode] max_concurrent_runs` (small). Backs issue #78's
        `OpencodeStateSource`'s stalled-run detection, which needs each running
        run's own `started_at` (and, from the service's in-memory tracking, its
        `last_event_at`) — not just a count.
        """
        rows = (
            self._db.connection()
            .execute("SELECT * FROM opencode_runs WHERE status = 'running'")
            .fetchall()
        )
        return [OpencodeRun.from_row(row) for row in rows]

    def recent_outcome_counts(self, since: str) -> tuple[int, int, int, int]:
        """`(failed, timeout, permission_denied_total, no_diff)` for every row with
        `created_at > since` — one query against `idx_opencode_runs_created_at` (a
        `created_at` range scan), never a per-run scan. `permission_denied_total` sums
        `permission_denied_count` across every recent row regardless of status (a run
        can rack up denials without ever failing outright). `no_diff` counts runs the
        Heart's gated start began (`origin = 'agenda'`: never a handoff, retry, nudge or
        manual run) that ended `succeeded` having made no `edit`/`write` tool call.
        """
        row = (
            self._db.connection()
            .execute(
                """
            SELECT
                COUNT(CASE WHEN status = 'failed' THEN 1 END),
                COUNT(CASE WHEN status = 'timeout' THEN 1 END),
                COALESCE(SUM(permission_denied_count), 0),
                COUNT(CASE WHEN status = 'succeeded' AND origin = 'agenda'
                                AND edit_call_count = 0 THEN 1 END)
            FROM opencode_runs
            WHERE created_at > ?
            """,
                (since,),
            )
            .fetchone()
        )
        return (int(row[0]), int(row[1]), int(row[2]), int(row[3]))

    def last_finished_status(self) -> str | None:
        """The status of the run that ended most recently (`succeeded`/`failed`/
        `timeout`/`cancelled`), whatever its origin, or `None` when none has ended.
        Backs the Heart's agenda snapshot ("the last run failed"); the table is
        retention-bounded, so the unindexed `completed_at` ordering stays small.
        """
        row = (
            self._db.connection()
            .execute(
                "SELECT status FROM opencode_runs WHERE completed_at IS NOT NULL "
                "ORDER BY completed_at DESC, id DESC LIMIT 1"
            )
            .fetchone()
        )
        return None if row is None else str(row["status"])

    def run_timings_between(self, since: str, until: str) -> list[RunTiming]:
        """Timing columns of every run with `since <= created_at < until`, whatever
        its origin (Heart-started, API-submitted, retry, nudge) — one range scan on
        `idx_opencode_runs_created_at`, which backs `ansina.opencode.budget`'s daily
        caps. Both bounds are `iso()` strings compared as text, like every other
        `created_at` filter here.
        """
        rows = (
            self._db.connection()
            .execute(
                "SELECT created_at, status, started_at, completed_at, "
                "duration_seconds FROM opencode_runs "
                "WHERE created_at >= ? AND created_at < ?",
                (since, until),
            )
            .fetchall()
        )
        return [
            RunTiming(
                created_at=row["created_at"],
                status=row["status"],
                started_at=row["started_at"],
                completed_at=row["completed_at"],
                duration_seconds=row["duration_seconds"],
            )
            for row in rows
        ]

    def sweep(self, now: datetime, *, max_entries: int, retention_days: int) -> int:
        """Deletes every row that is either older than `retention_days` *or* outside
        the newest `max_entries` — the same two-independent-bounds reasoning
        `HeartJournalRepository.sweep`/`LoginAttemptRepository.delete_expired`
        already document. Returns the number of rows deleted.
        """
        cutoff = iso(now - timedelta(days=retention_days))
        with self._db.transaction() as cursor:
            cursor.execute(
                """
                DELETE FROM opencode_runs
                 WHERE created_at < ?
                    OR id NOT IN (
                        SELECT id FROM opencode_runs
                        ORDER BY created_at DESC, id DESC
                        LIMIT ?
                    )
                """,
                (cutoff, max_entries),
            )
            return cursor.rowcount

    def recent_retryable_runs(self, since: str) -> list[OpencodeRun]:
        """Every `failed`/`timeout` row created after `since`, newest first — the
        read `heart.tick.opencode_intervention_handler
        .DeterministicInterventionPolicy` scans for an `OpencodeAction.RETRY`
        candidate (issue #79). Bounded by `since` the same way
        `recent_outcome_counts` already is — never a full-table scan — and
        ordered the same `idx_opencode_runs_created_at` way `list_recent` already
        uses.
        """
        rows = (
            self._db.connection()
            .execute(
                "SELECT * FROM opencode_runs WHERE created_at > ? "
                "AND status IN ('failed', 'timeout') "
                "ORDER BY created_at DESC, id DESC",
                (since,),
            )
            .fetchall()
        )
        return [OpencodeRun.from_row(row) for row in rows]

    def increment_intervention_count(self, run_id: str) -> int:
        """Bumps `intervention_count` by one and returns the new value — issue #79's
        own mutator, deliberately **not** `update_status()`: that method's `WHERE
        status NOT IN (<terminal>)` guard would silently refuse to touch an
        already-`failed`/`timeout` run, but a `retry`/`nudge` attempted against
        exactly such a run must still count against it. No status guard here at
        all — an intervention attempt is counted regardless of the run's current
        status.

        Asserts a row existed, the same "internal invariant, not a caller-facing
        condition" posture `update_status()` already uses for its own rowcount
        check — every designed caller (`OpencodeRunService.apply_intervention`)
        only ever calls this with a run id it just read from this repository.
        """
        with self._db.transaction() as cursor:
            cursor.execute(
                "UPDATE opencode_runs SET intervention_count = intervention_count + 1 "
                "WHERE id = ?",
                (run_id,),
            )
            assert cursor.rowcount == 1, (
                f"increment_intervention_count({run_id!r}): no row updated — the "
                "run does not exist"
            )
            (count,) = cursor.execute(
                "SELECT intervention_count FROM opencode_runs WHERE id = ?", (run_id,)
            ).fetchone()
            return int(count)

    def sweep_stale_on_boot(self, now: datetime) -> int:
        """Crash recovery (issue #77's own AC): any row left `queued`/`running` from
        a previous process (the daemon crashed or was killed mid-run, never reaching
        a terminal status) is swept to `failed` with a fixed `error_detail` —
        otherwise a later issue's active-run count is permanently poisoned by one
        crash, since `count_active()` would count it forever. Called once from
        `create_app`'s lifespan, after `run_migrations`, before `OpencodeRunService`
        is ever handed a request. Returns the number of rows swept.
        """
        completed_at = iso(now)
        with self._db.transaction() as cursor:
            cursor.execute(
                """
                UPDATE opencode_runs
                   SET status = 'failed',
                       error_detail = 'daemon restarted',
                       completed_at = ?
                 WHERE status IN (?, ?)
                """,
                (completed_at, *_ACTIVE_STATUSES),
            )
            return cursor.rowcount
