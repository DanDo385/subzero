-- 0027: register a session when it is created, not when a model remembers.
--
-- Phase 3 of the capture work. Three gaps this closes:
--   * `conversations` recorded none of where a session came from. harness and
--     machine lived on `agent_sessions`, device only on `device_tokens`, and
--     no key joined the two planes, so "which app opened which chat" was
--     unanswerable (docs/diagnostics/STATE-2026-11-28.md §2.6, agent://CaptureMap).
--   * Harnesses had no `providers` row, so registering an omp/opencode/pi/
--     cursor/agy/firstmate conversation failed the FK and surfaced as a masked
--     "Internal error" (mcp/errors.py has no ForeignKeyViolation branch).
--   * Nothing recorded *how* a row was created, so coverage per route (MCP
--     tool, hook, watcher, ingest, import) could not be counted.
-- Never edit this file after it has applied: add a new migration.

ALTER TABLE conversations ADD COLUMN IF NOT EXISTS harness TEXT;
ALTER TABLE conversations ADD COLUMN IF NOT EXISTS device_id TEXT;
ALTER TABLE conversations ADD COLUMN IF NOT EXISTS machine TEXT;
ALTER TABLE conversations ADD COLUMN IF NOT EXISTS parent_conversation_id UUID
    REFERENCES conversations(id) ON DELETE SET NULL;
ALTER TABLE conversations ADD COLUMN IF NOT EXISTS mode TEXT;
-- The verified identity that registered the session, so a later call that
-- names no session can attach to it (sessions/registration.py). Never taken
-- from a client-chosen display name.
ALTER TABLE conversations ADD COLUMN IF NOT EXISTS registered_by TEXT;
ALTER TABLE conversations ADD COLUMN IF NOT EXISTS source TEXT NOT NULL DEFAULT 'mcp'
    CHECK (source IN ('mcp', 'ingest', 'hook', 'watch', 'import'));

-- The two planes finally share a key: a hook-registered agent session points
-- at the conversation row it registered, so a live coding session and its
-- checkpointed transcript are the same session.
ALTER TABLE agent_sessions ADD COLUMN IF NOT EXISTS conversation_id UUID
    REFERENCES conversations(id) ON DELETE SET NULL;

-- Coverage counts (per app, per route, live vs ended) go through these.
CREATE INDEX IF NOT EXISTS conversations_harness_idx
    ON conversations (harness, updated_at DESC) WHERE harness IS NOT NULL;
CREATE INDEX IF NOT EXISTS conversations_source_idx
    ON conversations (source, updated_at DESC);
-- The attach lookup: one live session per (provider, caller) in a window.
CREATE INDEX IF NOT EXISTS conversations_attach_idx
    ON conversations (provider, registered_by, updated_at DESC)
    WHERE ended_at IS NULL;

-- Harnesses are providers too now that they own conversation rows. Add every
-- id a registration route can name here; the FK rejects anything else, and
-- `ingest._provider_exists` caches the list per process.
-- Only harnesses that are their own app get a row. Claude Code and the Codex
-- CLI are not new apps: sessions/registration.py maps those harness names onto
-- the existing `claude` and `codex` provider ids and records the harness
-- separately, so one chat cannot be filed under two ids.
INSERT INTO providers (id, name) VALUES
    ('pi', 'Pi'),
    ('omp', 'omp'),
    ('opencode', 'OpenCode'),
    ('cursor', 'Cursor'),
    ('agy', 'Antigravity'),
    ('firstmate', 'Firstmate')
ON CONFLICT (id) DO NOTHING;
