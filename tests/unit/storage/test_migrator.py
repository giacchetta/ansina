from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from ansina.storage.database import Database
from ansina.storage.migrator import MigrationError, _discover_migrations, run_migrations

# What the real 0001_init.sql creates, reused by tests that fake a migration set.
_SCHEMA_VERSION_SQL = (
    "CREATE TABLE schema_version (version INTEGER PRIMARY KEY, name TEXT NOT NULL);"
)


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Database]:
    database = Database(tmp_path / "ansina.db")
    database.connect()
    yield database
    database.close()


def _write(migrations_dir: Path, filename: str, sql: str) -> None:
    (migrations_dir / filename).write_text(sql, encoding="utf-8")


def test_fresh_database_reaches_the_latest_version(db: Database) -> None:
    run_migrations(db)

    rows = (
        db.connection().execute("SELECT version, name FROM schema_version").fetchall()
    )
    assert [tuple(row) for row in rows] == [
        (1, "init"),
        (2, "rbac"),
        (3, "sudo"),
        (4, "user_tombstone"),
        (5, "resource_verbs"),
        (6, "totp_credential"),
        (7, "role_mapping_provenance"),
        (8, "oidc_login_state"),
        (9, "login_throttle"),
        (10, "heart_journal"),
        (11, "heart_journal_brain_outcome"),
        (12, "opencode_runs"),
        (13, "heart_journal_opencode_intervention"),
        (14, "opencode_server_process"),
        (15, "opencode_sessions"),
        (16, "heart_journal_agenda_start"),
        (17, "opencode_sessions_close"),
    ]


def test_second_run_is_idempotent(db: Database) -> None:
    run_migrations(db)
    run_migrations(db)

    rows = db.connection().execute("SELECT version FROM schema_version").fetchall()
    assert [row[0] for row in rows] == [
        1,
        2,
        3,
        4,
        5,
        6,
        7,
        8,
        9,
        10,
        11,
        12,
        13,
        14,
        15,
        16,
        17,
    ]


def test_applies_only_pending_migrations(db: Database, tmp_path: Path) -> None:
    migrations_dir = tmp_path / "migrations"
    migrations_dir.mkdir()
    _write(migrations_dir, "0001_init.sql", _SCHEMA_VERSION_SQL)
    _write(migrations_dir, "0002_second.sql", "CREATE TABLE t (id INTEGER);")

    run_migrations(db, root=migrations_dir)
    rows = db.connection().execute("SELECT version FROM schema_version").fetchall()
    assert [row[0] for row in rows] == [1, 2]

    # A second call with the same migration set applies nothing further.
    run_migrations(db, root=migrations_dir)
    rows = db.connection().execute("SELECT version FROM schema_version").fetchall()
    assert [row[0] for row in rows] == [1, 2]


def test_a_failing_migration_is_rolled_back_entirely(
    db: Database, tmp_path: Path
) -> None:
    """A migration that fails partway (bad SQL after valid DDL) leaves no trace: its
    own transaction rolls back, so neither the DDL nor the `schema_version` row lands.
    """
    migrations_dir = tmp_path / "migrations"
    migrations_dir.mkdir()
    _write(
        migrations_dir,
        "0001_bad.sql",
        f"{_SCHEMA_VERSION_SQL}\nTHIS IS NOT VALID SQL;",
    )

    with pytest.raises(Exception, match="syntax error"):
        run_migrations(db, root=migrations_dir)

    table = (
        db.connection()
        .execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_version'"
        )
        .fetchone()
    )
    assert table is None


def test_a_later_failing_migration_leaves_earlier_ones_committed(
    db: Database, tmp_path: Path
) -> None:
    """Migrations apply one transaction each, not one transaction for the whole
    batch — an already-committed earlier migration survives a later failure.
    """
    migrations_dir = tmp_path / "migrations"
    migrations_dir.mkdir()
    _write(migrations_dir, "0001_init.sql", _SCHEMA_VERSION_SQL)
    _write(migrations_dir, "0002_bad.sql", "THIS IS NOT VALID SQL;")

    with pytest.raises(Exception, match="syntax error"):
        run_migrations(db, root=migrations_dir)

    rows = db.connection().execute("SELECT version FROM schema_version").fetchall()
    assert [row[0] for row in rows] == [1]


def test_discover_rejects_a_gap_in_versions(tmp_path: Path) -> None:
    migrations_dir = tmp_path / "migrations"
    migrations_dir.mkdir()
    _write(migrations_dir, "0001_init.sql", "CREATE TABLE t (id INTEGER);")
    _write(migrations_dir, "0003_skip.sql", "CREATE TABLE u (id INTEGER);")

    with pytest.raises(MigrationError, match="contiguous"):
        _discover_migrations(migrations_dir)


def test_discover_rejects_a_duplicate_version(tmp_path: Path) -> None:
    migrations_dir = tmp_path / "migrations"
    migrations_dir.mkdir()
    _write(migrations_dir, "0001_init.sql", "CREATE TABLE t (id INTEGER);")
    _write(migrations_dir, "0001_also_init.sql", "CREATE TABLE u (id INTEGER);")

    with pytest.raises(MigrationError, match="duplicate"):
        _discover_migrations(migrations_dir)


def test_ignores_files_that_do_not_match_the_naming_pattern(tmp_path: Path) -> None:
    migrations_dir = tmp_path / "migrations"
    migrations_dir.mkdir()
    _write(migrations_dir, "0001_init.sql", "CREATE TABLE t (id INTEGER);")
    _write(migrations_dir, "README.md", "not a migration")

    migrations = _discover_migrations(migrations_dir)

    assert [m.version for m in migrations] == [1]


def test_ignores_subdirectories(tmp_path: Path) -> None:
    """A stray subdirectory under `migrations/` (e.g. `__pycache__`) is skipped by the
    `is_file()` check rather than blowing up on `read_text()`.
    """
    migrations_dir = tmp_path / "migrations"
    migrations_dir.mkdir()
    _write(migrations_dir, "0001_init.sql", "CREATE TABLE t (id INTEGER);")
    (migrations_dir / "0002_not_a_file").mkdir()

    migrations = _discover_migrations(migrations_dir)

    assert [m.version for m in migrations] == [1]


def test_rejects_applied_versions_with_a_gap(db: Database, tmp_path: Path) -> None:
    migrations_dir = tmp_path / "migrations"
    migrations_dir.mkdir()
    _write(migrations_dir, "0001_init.sql", _SCHEMA_VERSION_SQL)
    _write(migrations_dir, "0002_second.sql", "CREATE TABLE t (id INTEGER);")
    _write(migrations_dir, "0003_third.sql", "CREATE TABLE u (id INTEGER);")

    # Simulate a database that somehow has 1 and 3 applied but not 2.
    conn = db.connection()
    conn.execute(
        "CREATE TABLE schema_version (version INTEGER PRIMARY KEY, name TEXT NOT NULL)"
    )
    conn.execute("INSERT INTO schema_version (version, name) VALUES (1, 'init')")
    conn.execute("INSERT INTO schema_version (version, name) VALUES (3, 'third')")

    with pytest.raises(MigrationError, match="not a contiguous sequence"):
        run_migrations(db, root=migrations_dir)


def test_totp_credential_type_is_accepted_after_migration_0006(db: Database) -> None:
    """Issue #41: the 12-step table rebuild in `0006_totp_credential.sql` must widen
    `credentials.type`'s `CHECK` to accept `'totp'` without losing any pre-existing
    row — inserted here directly at the SQL layer, ahead of any `CredentialRepository`
    convenience method, to prove the rebuilt table itself is correct.
    """
    run_migrations(db)
    conn = db.connection()
    conn.execute(
        "INSERT INTO users (id, username) VALUES ('u1', 'alice')",
    )
    conn.execute(
        "INSERT INTO credentials (id, user_id, type, hash) "
        "VALUES ('c1', 'u1', 'api_token', 'existing-hash')"
    )

    conn.execute(
        "INSERT INTO credentials (id, user_id, type, hash) "
        "VALUES ('c2', 'u1', 'totp', 'v1:nonce:ciphertext')"
    )

    rows = conn.execute("SELECT id, type, hash FROM credentials ORDER BY id").fetchall()
    assert [tuple(row) for row in rows] == [
        ("c1", "api_token", "existing-hash"),
        ("c2", "totp", "v1:nonce:ciphertext"),
    ]


def test_totp_credential_type_check_still_rejects_unknown_types(
    db: Database,
) -> None:
    run_migrations(db)
    conn = db.connection()
    conn.execute("INSERT INTO users (id, username) VALUES ('u1', 'alice')")

    with pytest.raises(Exception, match="CHECK constraint failed"):
        conn.execute(
            "INSERT INTO credentials (id, user_id, type, hash) "
            "VALUES ('c1', 'u1', 'not-a-real-type', 'hash')"
        )


def test_only_one_totp_credential_per_user_is_allowed(db: Database) -> None:
    run_migrations(db)
    conn = db.connection()
    conn.execute("INSERT INTO users (id, username) VALUES ('u1', 'alice')")
    conn.execute(
        "INSERT INTO credentials (id, user_id, type, hash) "
        "VALUES ('c1', 'u1', 'totp', 'v1:a:b')"
    )

    with pytest.raises(Exception, match="UNIQUE constraint failed"):
        conn.execute(
            "INSERT INTO credentials (id, user_id, type, hash) "
            "VALUES ('c2', 'u1', 'totp', 'v1:c:d')"
        )


def test_role_assignment_source_defaults_to_local(db: Database) -> None:
    """Issue #42 AC: `source` backfills to `'local'` for every historical row —
    inserted here without naming the column, exactly as a pre-0007 row would have
    been written.
    """
    run_migrations(db)
    conn = db.connection()
    conn.execute("INSERT INTO users (id, username) VALUES ('u1', 'alice')")
    conn.execute("INSERT INTO roles (id, slug, name) VALUES ('r1', 'read', 'Read')")

    conn.execute(
        "INSERT INTO role_assignments (id, subject_type, subject_id, role_id) "
        "VALUES ('a1', 'user', 'u1', 'r1')"
    )

    (source,) = conn.execute(
        "SELECT source FROM role_assignments WHERE id = 'a1'"
    ).fetchone()
    assert source == "local"


def test_role_mappings_unique_index_rejects_a_duplicate_tuple(db: Database) -> None:
    run_migrations(db)
    conn = db.connection()
    conn.execute("INSERT INTO roles (id, slug, name) VALUES ('r1', 'read', 'Read')")
    conn.execute(
        "INSERT INTO role_mappings (id, provider, claim, value, role_id) "
        "VALUES ('m1', 'acme', 'groups', 'ops', 'r1')"
    )

    with pytest.raises(Exception, match="UNIQUE constraint failed"):
        conn.execute(
            "INSERT INTO role_mappings (id, provider, claim, value, role_id) "
            "VALUES ('m2', 'acme', 'groups', 'ops', 'r1')"
        )


def test_login_attempts_scope_check_rejects_an_unknown_scope(db: Database) -> None:
    """Issue #49: `login_attempts.scope` is constrained to 'username'/'ip' the same
    way `role_assignments.subject_type` is constrained to 'user'/'group'.
    """
    run_migrations(db)
    conn = db.connection()

    with pytest.raises(Exception, match="CHECK constraint failed"):
        conn.execute(
            "INSERT INTO login_attempts (scope, key, failed_count) "
            "VALUES ('not-a-real-scope', 'alice', 1)"
        )


def test_login_attempts_primary_key_rejects_a_duplicate_scope_key(
    db: Database,
) -> None:
    run_migrations(db)
    conn = db.connection()
    conn.execute(
        "INSERT INTO login_attempts (scope, key, failed_count) "
        "VALUES ('username', 'alice', 1)"
    )

    with pytest.raises(Exception, match="UNIQUE constraint failed"):
        conn.execute(
            "INSERT INTO login_attempts (scope, key, failed_count) "
            "VALUES ('username', 'alice', 2)"
        )


def test_rejects_a_database_ahead_of_the_bundled_migrations(
    db: Database, tmp_path: Path
) -> None:
    migrations_dir = tmp_path / "migrations"
    migrations_dir.mkdir()
    _write(migrations_dir, "0001_init.sql", _SCHEMA_VERSION_SQL)

    conn = db.connection()
    conn.execute(
        "CREATE TABLE schema_version (version INTEGER PRIMARY KEY, name TEXT NOT NULL)"
    )
    conn.execute("INSERT INTO schema_version (version, name) VALUES (1, 'init')")
    conn.execute("INSERT INTO schema_version (version, name) VALUES (2, 'future')")

    with pytest.raises(MigrationError, match="newer schema"):
        run_migrations(db, root=migrations_dir)
