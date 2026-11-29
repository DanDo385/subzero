-- 0028: maintenance run log. The watcher records every pass here so a quiet
-- exit leaves a trail and an operator can see, without reading a log file, what
-- the last N passes found and did. Counts and errors only - never content.
-- Never edit this file after it has applied: add a new migration.

CREATE TABLE IF NOT EXISTS maintenance_runs (
    id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    started_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at   TIMESTAMPTZ,
    kind          TEXT NOT NULL DEFAULT 'pass' CHECK (kind IN ('pass', 'final')),
    sessions_seen INTEGER NOT NULL DEFAULT 0,
    registered    INTEGER NOT NULL DEFAULT 0,
    created       INTEGER NOT NULL DEFAULT 0,
    messages_added INTEGER NOT NULL DEFAULT 0,
    reconciled    INTEGER NOT NULL DEFAULT 0,
    -- Per-app coverage snapshot for this pass (provider -> counts), so the
    -- trend over passes is visible without a separate table.
    coverage      JSONB NOT NULL DEFAULT '{}'::jsonb,
    errors        TEXT[] NOT NULL DEFAULT '{}',
    -- Quiet-period bookkeeping: how stale the newest change was when this ran.
    idle_seconds  INTEGER,
    exit_reason   TEXT,
    created_by    TEXT NOT NULL DEFAULT 'maintainer'
);
CREATE INDEX IF NOT EXISTS maintenance_runs_started_idx
    ON maintenance_runs (started_at DESC);
