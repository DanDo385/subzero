"""Read-only inventory, queue depth and heartbeat counts.

Feeds the `subzero://status` MCP resource, the `sync_status` tool and the
`/status` HTTP route. Counts only: nothing here returns a snippet of stored
content, a name, or a path, because the response is written for dashboards
and smoke scripts that log it.

The deployed topology is one database behind two stateless fronts
(docs/diagnostics/STATE-2026-11-28.md §1). These queries make that claim
operable: /status names the database the answering process is dialled into,
so two fronts either agree or the disagreement is visible.
"""

from __future__ import annotations

from typing import Any

from subzero.db.pool import Database


class StatusService:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def inventory_counts(self) -> dict[str, Any]:
        """Counts only, no snippets of stored content."""
        row = await self._db.fetchrow(
            """
            SELECT
              (SELECT count(*) FROM memories WHERE status = 'active') AS memories,
              (SELECT count(*) FROM conversations) AS conversations,
              (SELECT count(*) FROM session_summaries) AS summaries,
              (SELECT count(*) FROM projects WHERE status = 'active') AS active_projects,
              (SELECT count(*) FROM tasks WHERE status IN ('open','blocked')) AS open_tasks,
              (SELECT count(*) FROM notes) AS notes,
              (SELECT count(*) FROM artifacts) AS artifacts,
              (SELECT count(*) FROM artifacts WHERE storage_status = 'captured')
                  AS artifacts_captured,
              (SELECT count(*) FROM review_queue WHERE status = 'open') AS open_reviews,
              (SELECT count(*) FROM sync_jobs
                WHERE status IN ('queued','approved','leased')) AS pending_vault_writes
            """
        )
        return dict(row) if row else {}

    async def queue_depths(self) -> dict[str, Any]:
        """Every durable queue in one statement, by status.

        `review` is the human triage queue (no automated consumer exists);
        its depth is the number of decisions waiting on a person.
        """
        row = await self._db.fetchrow(
            """
            SELECT
              (SELECT count(*) FILTER (WHERE status IN ('queued','approved'))
                 FROM sync_jobs) AS vault_pending,
              (SELECT count(*) FILTER (WHERE status = 'leased')
                 FROM sync_jobs) AS vault_leased,
              (SELECT count(*) FILTER (WHERE status = 'conflict')
                 FROM sync_jobs) AS vault_conflicts,
              (SELECT count(*) FROM reclassification_queue) AS reclassification,
              (SELECT count(*) FROM dispatch_jobs
                WHERE status IN ('queued','claimed')) AS dispatch,
              (SELECT count(*) FROM review_queue WHERE status = 'open') AS review
            """
        )
        return dict(row) if row else {}

    async def worker_heartbeat(self) -> dict[str, Any]:
        """Age of the last obsidian-sync event and which process holds each loop.

        `loop_leases` is how two fronts prove they do not double-run the
        embedding and classify loops: exactly one holder per name, or the
        lease is broken and visible here.
        """
        row = await self._db.fetchrow(
            """
            SELECT
              EXTRACT(EPOCH FROM now() - max(created_at)) AS last_event_age,
              max(worker_id) AS last_worker,
              max(created_at) AS last_event_at
            FROM sync_events
            """
        )
        leases = await self._db.fetch(
            "SELECT name, holder FROM background_leases WHERE expires_at > now() ORDER BY name"
        )
        last_event_at = (row or {}).get("last_event_at")
        return {
            "last_event_age_seconds": (
                int(row["last_event_age"]) if row and row["last_event_age"] is not None else None
            ),
            "last_event_at": last_event_at.isoformat() if last_event_at else None,
            "last_worker": (row or {}).get("last_worker"),
            "loop_leases": [dict(r) for r in leases],
        }

    async def registration_coverage(self) -> dict[str, Any]:
        """Per-app coverage: sessions registered, live, and how each arrived.

        The coverage matrix in docs/diagnostics is generated from this, not from
        a hand-count, so a claim of capture can be re-checked at any time.
        `live` counts rows not ended, `by_source` splits the routes (mcp tool,
        hook, watcher, browser ingest, import).
        """
        rows = await self._db.fetch(
            """
            SELECT provider,
                   coalesce(harness, '-') AS harness,
                   source,
                   count(*) AS sessions,
                   count(*) FILTER (WHERE ended_at IS NULL) AS live,
                   count(*) FILTER (WHERE provider_conversation_id LIKE 'synthetic:%')
                       AS synthetic_ids,
                   max(updated_at) AS last_seen
            FROM conversations
            GROUP BY 1, 2, 3
            ORDER BY sessions DESC
            """
        )
        agents = await self._db.fetchrow(
            """
            SELECT count(*) AS agent_sessions,
                   count(*) FILTER (WHERE ended_at IS NULL) AS agent_live,
                   count(*) FILTER (WHERE conversation_id IS NOT NULL) AS linked
            FROM agent_sessions
            """
        )
        return {
            "apps": [
                {
                    "provider": r["provider"],
                    "harness": None if r["harness"] == "-" else r["harness"],
                    "source": r["source"],
                    "sessions": r["sessions"],
                    "live": r["live"],
                    "synthetic_ids": r["synthetic_ids"],
                    "last_seen": r["last_seen"].isoformat() if r["last_seen"] else None,
                }
                for r in rows
            ],
            "agents": dict(agents) if agents else {},
        }
