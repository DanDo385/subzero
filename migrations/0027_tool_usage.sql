-- 0027_tool_usage.sql
-- One row per MCP tool call, so the operator can see which tools are used and
-- which are dead weight. Arguments and results are never stored: this is a
-- usage counter, not a transcript. Never edit this file after it has applied.
--
-- Reverse:
--   DROP TABLE IF EXISTS mcp_tool_calls;
--   DELETE FROM schema_migrations WHERE version = '0027_tool_usage';

CREATE TABLE IF NOT EXISTS mcp_tool_calls (
    id          BIGSERIAL PRIMARY KEY,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    tool        TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'ok' CHECK (status IN ('ok', 'error')),
    error_class TEXT,
    duration_ms INTEGER,
    principal   TEXT,
    client_id   TEXT,
    provider    TEXT,
    request_id  TEXT
);

CREATE INDEX IF NOT EXISTS mcp_tool_calls_tool_idx
    ON mcp_tool_calls (tool, created_at DESC);
CREATE INDEX IF NOT EXISTS mcp_tool_calls_created_idx
    ON mcp_tool_calls (created_at DESC);
