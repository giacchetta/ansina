"""The one-row record of the supervised `opencode serve` this daemon started
(issue #107): the crash-recovery half of "no unmanaged `opencode` process". See
`0014_opencode_server_process.sql` for why it exists and why it is SQLite.
"""

from __future__ import annotations

from dataclasses import dataclass

from ansina.opencode.proctree import ProcessIdentity
from ansina.storage.database import Database


@dataclass(frozen=True, slots=True)
class ServerRecord:
    pid: int
    identity: ProcessIdentity
    port: int
    recorded_at: str


class OpencodeServerRecordRepository:
    def __init__(self, db: Database) -> None:
        self._db = db

    def save(self, record: ServerRecord) -> None:
        with self._db.transaction() as cursor:
            cursor.execute(
                """
                INSERT INTO opencode_server_process
                    (id, pid, started, args, port, recorded_at)
                VALUES (1, ?, ?, ?, ?, ?)
                ON CONFLICT (id) DO UPDATE SET
                    pid = excluded.pid, started = excluded.started,
                    args = excluded.args, port = excluded.port,
                    recorded_at = excluded.recorded_at
                """,
                (
                    record.pid,
                    record.identity.started,
                    record.identity.args,
                    record.port,
                    record.recorded_at,
                ),
            )

    def load(self) -> ServerRecord | None:
        row = (
            self._db.connection()
            .execute("SELECT * FROM opencode_server_process WHERE id = 1")
            .fetchone()
        )
        if row is None:
            return None
        return ServerRecord(
            pid=row["pid"],
            identity=ProcessIdentity(started=row["started"], args=row["args"]),
            port=row["port"],
            recorded_at=row["recorded_at"],
        )

    def clear(self) -> None:
        with self._db.transaction() as cursor:
            cursor.execute("DELETE FROM opencode_server_process WHERE id = 1")
