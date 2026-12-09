-- Migration 0016: agenda-start columns on heart_journal, `origin` on opencode_runs
-- (issue #99, M12 — Daily Autonomy Loop).
--
-- The Heart's gated start (`AgendaStartHandler`) writes a second journal row per `act`
-- tick, the same shape `0011`/`0013` use for the Brain and the interventions:
-- `agenda_outcome` says whether a run was started, refused by a deterministic gate, or
-- failed at submit, and `agenda_gate` names the first failing gate when it was
-- refused. The run it started is the existing `opencode_run_id` column, and a short
-- code-generated detail goes in `opencode_detail`.
--
-- NULL means "not applicable" (every row that is not an agenda start), never
-- "unknown". Plain `ALTER TABLE ... ADD COLUMN` with a new `CHECK`, like `0011`/`0013`:
-- only widening an *existing* `CHECK` needs the table rebuild. The gate names are the
-- values of `ansina.opencode.agenda_gates.StartGate`.
ALTER TABLE heart_journal ADD COLUMN agenda_outcome TEXT
    CHECK (agenda_outcome IS NULL OR agenda_outcome IN ('started', 'gated', 'error'));
ALTER TABLE heart_journal ADD COLUMN agenda_gate TEXT
    CHECK (agenda_gate IS NULL OR agenda_gate IN
        ('disabled', 'outside_window', 'intake_paused', 'run_active',
         'cooldown', 'daily_run_cap', 'daily_minutes_cap'));

-- Who started each run. `manual` is every run submitted through the API (and the
-- default for every row written before this migration), `intervention` a Heart retry
-- or nudge, `agenda` a run the Heart's gated start began. M13's no-diff signal reads
-- it to judge Heart-started work only.
ALTER TABLE opencode_runs ADD COLUMN origin TEXT NOT NULL DEFAULT 'manual'
    CHECK (origin IN ('manual', 'intervention', 'agenda'));
