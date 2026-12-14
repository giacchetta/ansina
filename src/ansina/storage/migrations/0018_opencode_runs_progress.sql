-- Migration 0018: a `handoff` run origin and a per-run edit-call count on opencode_runs
-- (issue #103, M13 — Heart Supervision).
--
-- Two additions the Heart's "no diff produced" signal needs:
--
--   - `edit_call_count`: how many `edit`/`write` tool calls the run made, counted live
--     next to `tool_call_count` (`ansina.opencode.progress.RunProgress`). The signal is
--     "an agenda-started run ended `succeeded` with zero of them".
--   - `origin = 'handoff'`: the end-of-day handoff run (`DayCloser`) used to share
--     `agenda` with the kickoff/continue runs, but it writes a summary rather than
--     code, so judging it for a diff would flag every day. A run's origin now says
--     which of the two it was, and the signal reads `origin = 'agenda'` only.
--
-- Widening `origin`'s `CHECK` has no `ALTER` path in SQLite, so this is the documented
-- table rebuild (https://www.sqlite.org/lang_altertable.html, "Making Other Kinds Of
-- Table Schema Changes"), the same one `0006_totp_credential.sql` used. Nothing
-- references `opencode_runs` through a foreign key (`retry_of` has none, see 0012), so
-- no other table is touched. Every existing row keeps its values; a handoff run written
-- before this migration stays `agenda`, and `edit_call_count` starts at 0 for old rows.
CREATE TABLE opencode_runs_new (
    id                       TEXT PRIMARY KEY,
    created_at               TEXT NOT NULL,
    started_at               TEXT,
    completed_at             TEXT,
    status                   TEXT NOT NULL CHECK (status IN
        ('queued', 'running', 'succeeded', 'failed', 'timeout', 'cancelled')),
    session_id               TEXT,
    prompt                   TEXT NOT NULL,
    model                    TEXT,
    agent                    TEXT,
    exit_code                INTEGER,
    error_detail             TEXT NOT NULL DEFAULT '',
    event_count              INTEGER NOT NULL DEFAULT 0,
    tool_call_count          INTEGER NOT NULL DEFAULT 0,
    permission_denied_count  INTEGER NOT NULL DEFAULT 0,
    parse_error_count        INTEGER NOT NULL DEFAULT 0,
    prompt_tokens            INTEGER,
    completion_tokens        INTEGER,
    duration_seconds         REAL,
    retry_of                 TEXT,
    intervention_count       INTEGER NOT NULL DEFAULT 0,
    origin                   TEXT NOT NULL DEFAULT 'manual'
        CHECK (origin IN ('manual', 'intervention', 'agenda', 'handoff')),
    edit_call_count          INTEGER NOT NULL DEFAULT 0
);

INSERT INTO opencode_runs_new
    (id, created_at, started_at, completed_at, status, session_id, prompt, model,
     agent, exit_code, error_detail, event_count, tool_call_count,
     permission_denied_count, parse_error_count, prompt_tokens, completion_tokens,
     duration_seconds, retry_of, intervention_count, origin)
    SELECT id, created_at, started_at, completed_at, status, session_id, prompt, model,
           agent, exit_code, error_detail, event_count, tool_call_count,
           permission_denied_count, parse_error_count, prompt_tokens, completion_tokens,
           duration_seconds, retry_of, intervention_count, origin
    FROM opencode_runs;

DROP TABLE opencode_runs;

ALTER TABLE opencode_runs_new RENAME TO opencode_runs;

CREATE INDEX idx_opencode_runs_created_at ON opencode_runs (created_at DESC, id DESC);
CREATE INDEX idx_opencode_runs_status ON opencode_runs (status);
