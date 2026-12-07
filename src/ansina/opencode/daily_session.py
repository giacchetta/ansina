"""`opencode_sessions` + `DailySessionService` — "today's OpenCode session". See
issue #96 (M12, Daily Autonomy Loop).

Ansina remembers one OpenCode session per calendar day so every run it starts on its
own during that day goes into the same session instead of starting cold. A "day" is a
calendar day in `[opencode] timezone` (default: the host's zone); midnight starts a
new session (end-of-day compaction, issue #101, runs before it).

Two pieces, in the shape of the rest of this package:

- `OpencodeSessionRepository` — CRUD on `opencode_sessions`, in
  `ansina.opencode.repository.OpencodeRunRepository`'s shape: the same
  `Database.connection()`/`Database.transaction()` foundation, and every timestamp is
  supplied by the caller (never a SQL-side `now`).
- `DailySessionService` — the one question "which session id should a new run use
  right now?": today's `active` session, or `None`, meaning the caller lets the
  runner create a fresh one and later reports its id back through `record_created()`
  (the id only exists once OpenCode has assigned it).

Nothing here is gated by a permission check or talks to OpenCode; it only remembers.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, tzinfo
from typing import Self

from ansina.auth.clock import Clock, iso, utc_now
from ansina.logging import get_logger
from ansina.storage.database import Database

logger = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class OpencodeSession:
    """A row in `opencode_sessions`."""

    id: str
    day: str
    created_at: str
    compacted_at: str | None
    seeded_from: str | None
    status: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Self:
        return cls(
            id=row["id"],
            day=row["day"],
            created_at=row["created_at"],
            compacted_at=row["compacted_at"],
            seeded_from=row["seeded_from"],
            status=row["status"],
        )


class OpencodeSessionRepository:
    """`get_for_day` / `create` / `mark_compacted` on `opencode_sessions`."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def get_for_day(self, day: str) -> OpencodeSession | None:
        row = (
            self._db.connection()
            .execute("SELECT * FROM opencode_sessions WHERE day = ?", (day,))
            .fetchone()
        )
        return None if row is None else OpencodeSession.from_row(row)

    def create(
        self,
        *,
        session_id: str,
        day: str,
        created_at: str,
        seeded_from: str | None = None,
    ) -> OpencodeSession:
        """Records `session_id` as `day`'s session and returns the row that now
        owns `day`. `day` is UNIQUE, so if another session already owns it nothing
        is written and *that* row comes back instead — the caller learns it lost a
        same-day race by comparing ids, never by catching an exception.
        """
        with self._db.transaction() as cursor:
            cursor.execute(
                """
                INSERT INTO opencode_sessions (id, day, created_at, seeded_from)
                VALUES (?, ?, ?, ?)
                ON CONFLICT (day) DO NOTHING
                """,
                (session_id, day, created_at, seeded_from),
            )
            row = cursor.execute(
                "SELECT * FROM opencode_sessions WHERE day = ?", (day,)
            ).fetchone()
        return OpencodeSession.from_row(row)

    def mark_compacted(self, session_id: str, *, compacted_at: str) -> OpencodeSession:
        """`active` -> `compacted`, once. A single `UPDATE ... WHERE status =
        'active'` plus a rowcount check, never a read-then-write race; a zero
        rowcount (unknown id, or already compacted/closed) is an internal invariant
        violation, asserted the way `OpencodeRunRepository.update_status` does.
        """
        with self._db.transaction() as cursor:
            cursor.execute(
                """
                UPDATE opencode_sessions
                   SET status = 'compacted', compacted_at = ?
                 WHERE id = ? AND status = 'active'
                """,
                (compacted_at, session_id),
            )
            assert cursor.rowcount == 1, (
                f"mark_compacted({session_id!r}): no row updated — either the "
                "session does not exist or it is not active"
            )
            row = cursor.execute(
                "SELECT * FROM opencode_sessions WHERE id = ?", (session_id,)
            ).fetchone()
        return OpencodeSession.from_row(row)


class DailySessionService:
    """Answers "which session should a run use right now?" for a calendar day in
    `timezone` (`None` = the host's zone). `clock` is injectable so the midnight and
    DST boundaries are testable without sleeping.
    """

    def __init__(
        self,
        repository: OpencodeSessionRepository,
        *,
        timezone: tzinfo | None = None,
        clock: Clock = utc_now,
    ) -> None:
        self._repository = repository
        self._timezone = timezone
        self._clock = clock

    def now(self) -> datetime:
        return self._clock()

    def today(self) -> str:
        """The current local calendar date as `YYYY-MM-DD`. `astimezone(None)`
        converts to the host's zone, which is what an unset `timezone` means.
        """
        return self._clock().astimezone(self._timezone).date().isoformat()

    def session_for(self, day: str) -> str | None:
        """`day`'s session id if it is still `active`; `None` when there is none, or
        it was compacted/closed (the caller then starts a fresh one).
        """
        session = self._repository.get_for_day(day)
        if session is None or session.status != "active":
            return None
        return session.id

    def record_created(self, session_id: str, *, day: str) -> bool:
        """Remembers `session_id` as `day`'s session. `False` (logged) when a
        different session already owns `day` — a same-day race the loser's run
        survives with its own one-off session.
        """
        stored = self._repository.create(
            session_id=session_id, day=day, created_at=iso(self._clock())
        )
        if stored.id != session_id:
            logger.warning(
                "daily session: another session already owns this day, "
                "not recording this run's session",
                extra={"day": day, "kept_session_id": stored.id},
            )
            return False
        return True
