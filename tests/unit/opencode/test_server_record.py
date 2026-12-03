from __future__ import annotations

from ansina.opencode.proctree import ProcessIdentity
from ansina.opencode.server_record import OpencodeServerRecordRepository, ServerRecord
from ansina.storage.database import Database


def _record(pid: int = 100, port: int = 4096) -> ServerRecord:
    return ServerRecord(
        pid=pid,
        identity=ProcessIdentity(
            started="Thu Dec  3 15:43:31 2026", args="opencode serve --port 4096"
        ),
        port=port,
        recorded_at="2026-12-03T15:43:31.000Z",
    )


def test_load_is_none_when_nothing_was_saved(db: Database) -> None:
    assert OpencodeServerRecordRepository(db).load() is None


def test_save_then_load_round_trips(db: Database) -> None:
    repository = OpencodeServerRecordRepository(db)

    repository.save(_record())

    assert repository.load() == _record()


def test_a_second_save_replaces_the_one_row(db: Database) -> None:
    repository = OpencodeServerRecordRepository(db)
    repository.save(_record(pid=100))

    repository.save(_record(pid=200, port=5000))

    assert repository.load() == _record(pid=200, port=5000)
    count = db.connection().execute("SELECT COUNT(*) FROM opencode_server_process")
    assert count.fetchone()[0] == 1


def test_clear_removes_the_row_and_is_idempotent(db: Database) -> None:
    repository = OpencodeServerRecordRepository(db)
    repository.save(_record())

    repository.clear()
    repository.clear()

    assert repository.load() is None
