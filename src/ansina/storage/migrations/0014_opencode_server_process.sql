-- Migration 0014: opencode_server_process (issue #107).
--
-- At most ONE row (`id = 1`): the supervised `opencode serve` this daemon last
-- started and has not yet cleanly stopped. Its only purpose is crash recovery. A
-- daemon that dies uncleanly (SIGKILL, power loss) leaves the server running and
-- holding its fixed port, and the next boot must be able to tell "my own orphan"
-- from "a stranger on that port": it reaps the former and still refuses the latter.
-- Proof of ownership is the pid plus the process's start time and full argv as
-- `ps` reports them, so a recycled pid is never mistaken for the server.
--
-- Deliberately in SQLite and not a pidfile in the workspace: the workspace is
-- writable by OpenCode itself, whose tools run there.
--
-- `recorded_at` is caller-supplied ISO 8601 via `ansina.auth.clock`, never a
-- SQL-side `now`, like every other table in this codebase.
CREATE TABLE opencode_server_process (
    id          INTEGER PRIMARY KEY CHECK (id = 1),
    pid         INTEGER NOT NULL,
    started     TEXT NOT NULL,
    args        TEXT NOT NULL,
    port        INTEGER NOT NULL,
    recorded_at TEXT NOT NULL
);
