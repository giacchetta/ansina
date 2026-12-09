-- Migration 0015: opencode_sessions (issue #96, M12 — Daily Autonomy Loop).
--
-- One row per calendar day: "today's OpenCode session", so every run Ansina starts
-- during a day goes into the same session instead of starting cold. `id` is the
-- OpenCode session id itself (assigned by the server, recorded from the first event
-- of the run that created it), `day` is the local calendar date in `[opencode]
-- timezone` (YYYY-MM-DD) and is UNIQUE, so "which session is today's" is one
-- indexed lookup that survives a daemon restart.
--
-- A narrow, mutable status table like `opencode_runs`/`sudo_lockouts`, not an
-- append-only one: `status` moves `active` -> `compacted` (end-of-day compaction,
-- issue #101, sets `compacted_at`) -> `closed`. `seeded_from` is the previous day's
-- session id that this one was forked from (also #101); no foreign key on it, for the
-- same reason `opencode_runs.retry_of` has none: a retention sweep may remove the
-- older row, and a dangling id is information, not corruption.
--
-- Every timestamp is caller-supplied ISO 8601 via `ansina.auth.clock`, never a
-- SQL-side `now`, like every other table in this codebase.
CREATE TABLE opencode_sessions (
    id           TEXT PRIMARY KEY,
    day          TEXT NOT NULL UNIQUE,
    created_at   TEXT NOT NULL,
    compacted_at TEXT,
    seeded_from  TEXT,
    status       TEXT NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'compacted', 'closed'))
);
