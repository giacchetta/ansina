-- Migration 0017: how a daily session ended (issue #101, M12 — Daily Autonomy Loop).
--
-- The end-of-day step (`ansina.opencode.end_of_day.DayCloser`) either compacts the
-- day's session (`status = 'compacted'`, `compacted_at`, already in 0015) or, when the
-- handoff run or the compaction failed, closes it uncompacted (`status = 'closed'`).
-- A closed session is how the next kickoff knows there is no summary to fork from, so
-- it starts fresh with a note, instead of continuing a stale session.
--
-- `close_detail` is the code-generated reason for that failure (empty otherwise); it
-- is the durable record of a failed close, next to the log line. `closed_at` is
-- caller-supplied ISO 8601 via `ansina.auth.clock`, never a SQL-side `now`.
ALTER TABLE opencode_sessions ADD COLUMN closed_at TEXT;
ALTER TABLE opencode_sessions ADD COLUMN close_detail TEXT NOT NULL DEFAULT '';
