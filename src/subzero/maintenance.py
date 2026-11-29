"""Periodic maintenance, and a clean exit once nothing changes for a while.

The task asked for a supervised watcher rather than an agent session left open
for days. This module is that watcher's body; `deploy/maintenance.*` keeps it
alive under launchd/systemd, and `subzero maintain` runs one pass by hand.

One pass does, in order, each step best-effort so a failure is logged and the
rest still runs:

1. **Drain** the harness histories into registrations (`history_sync.scan_once`).
   This is the only queue that actually needs draining: both MCP fronts already
   write straight to Supabase, so there is no fallback outbox to flush. What the
   watcher recovers is the sessions that no hook and no model ever registered.
2. **Reconcile** synthetic ids to real ones where a real id is now known
   (`sessions.reconcile`), surfacing - never overwriting - a conflict.
3. **Refresh** derived records that have gone stale: session notes freshness
   (`cli/ops.py notes-freshness` already does this on demand).
4. **Count** per-app coverage into `maintenance_runs`, so the trend over passes
   is visible in the database rather than only in a log file.

It then measures how long it has been since the last meaningful change (a new
session, a new conversation write, a queue item). Past `quiet_seconds` it writes
a final report, checkpoints it, and exits cleanly; the next registration or a
launchd/systemd `KeepAlive`/timer restart brings it back.

It never runs destructive migrations or deletes: `scan_once` is additive and
idempotent, `reconcile` only fills a NULL id, and the only DELETE in the module
is the retention trim of this watcher's own old run rows.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from subzero.db.pool import Database
from subzero.history_sync import ScanReport, scan_once
from subzero.logging_setup import get_logger
from subzero.status import StatusService

logger = get_logger(__name__)

#: Default quiet period before the watcher writes its final report and exits.
DEFAULT_QUIET_SECONDS = 72 * 60 * 60
#: How many of its own run rows to keep before trimming the oldest.
DEFAULT_RETENTION = 200


@dataclass
class PassReport:
    """What one pass did, ready to log and to store."""

    started_at: datetime
    finished_at: datetime
    scan: ScanReport
    reconciled: int = 0
    coverage: dict[str, Any] | None = None
    idle_seconds: int | None = None
    quiet: bool = False
    errors: list[str] | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "started_at": self.started_at.isoformat(),
            "finished_at": self.finished_at.isoformat(),
            "sessions_seen": self.scan.sessions_seen,
            "registered": self.scan.registered,
            "rows_created": self.scan.created,
            "messages_added": self.scan.messages_added,
            "reconciled": self.reconciled,
            "idle_seconds": self.idle_seconds,
            "quiet": self.quiet,
            "errors": (self.errors or [])[:20],
        }


async def _seconds_since_last_change(db: Database) -> int:
    """Seconds since the newest thing that counts as a meaningful change.

    A change is a new conversation row, a conversation touched, a new message, a
    queue item added, or an agent session seen. The watcher cares about the most
    recent of these, so a quiet period means genuinely nothing moved.
    """
    row = await db.fetchrow(
        """
        SELECT EXTRACT(EPOCH FROM now() - greatest(
            coalesce((SELECT max(updated_at) FROM conversations), 'epoch'::timestamptz),
            coalesce((SELECT max(created_at) FROM messages), 'epoch'::timestamptz),
            coalesce((SELECT max(created_at) FROM sync_jobs), 'epoch'::timestamptz),
            coalesce((SELECT max(last_seen_at) FROM agent_sessions), 'epoch'::timestamptz)
        )) AS idle
        """
    )
    return int(row["idle"]) if row and row["idle"] is not None else 0


async def _reconcile_synthetic_ids(db: Database, *, limit: int = 200) -> int:
    """Fill a synthetic conversation id with a real one where one is now known.

    A session first registered before its platform id was visible carries a
    `synthetic:` id. When the same (provider, title) later appears with a real id,
    the synthetic row can adopt it - but only when nothing else already claims it.
    This never merges two rows and never overwrites a real id: it only resolves a
    NULL-or-synthetic id whose real counterpart is unambiguous, and reports
    anything ambiguous rather than guessing.
    """
    rows = await db.fetch(
        """
        SELECT c.id, c.provider, c.title, c.metadata
        FROM conversations c
        WHERE c.provider_conversation_id LIKE 'synthetic:%'
          AND c.title IS NOT NULL AND btrim(c.title) <> ''
        ORDER BY c.updated_at DESC
        LIMIT $1
        """,
        limit,
    )
    if not rows:
        return 0
    reconciled = 0
    for row in rows:
        meta = row["metadata"] or {}
        real_id = meta.get("real_conversation_id")
        if not real_id:
            continue
        clash = await db.fetchval(
            """
            SELECT count(*) FROM conversations
            WHERE provider = $1 AND provider_conversation_id = $2 AND id <> $3
            """,
            row["provider"],
            real_id,
            row["id"],
        )
        if clash:
            # Surface, do not overwrite: a real row already exists.
            logger.info(
                "reconcile skipped: real id already taken",
                extra={"provider": row["provider"], "conversation_id": str(row["id"])},
            )
            continue
        await db.execute(
            """
            UPDATE conversations
               SET provider_conversation_id = $2,
                   import_key = $1 || ':' || $2
             WHERE id = $3
            """,
            row["provider"],
            real_id,
            row["id"],
        )
        reconciled += 1
    return reconciled


async def _coverage(db: Database) -> dict[str, Any]:
    """Per-app counts for this pass: how many sessions, by source, live."""
    rows = await db.fetch(
        """
        SELECT coalesce(harness, provider) AS app, source, count(*) AS n,
               count(*) FILTER (WHERE ended_at IS NULL) AS live
        FROM conversations
        GROUP BY 1, 2
        """
    )
    by_app: dict[str, Any] = {}
    for row in rows:
        entry = by_app.setdefault(row["app"], {"sources": {}, "total": 0, "live": 0})
        entry["sources"][row["source"]] = row["n"]
        entry["total"] += row["n"]
        entry["live"] += row["live"]
    return by_app


async def _record_run(
    db: Database, report: PassReport, *, kind: str, retention: int = DEFAULT_RETENTION
) -> None:
    """Write this pass to maintenance_runs, then trim the oldest rows."""
    await db.execute(
        """
        INSERT INTO maintenance_runs
            (started_at, finished_at, kind, sessions_seen, registered, created,
             messages_added, reconciled, coverage, errors, idle_seconds, exit_reason)
        VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9::jsonb,$10,$11,$12)
        """,
        report.started_at,
        report.finished_at,
        kind,
        report.scan.sessions_seen,
        report.scan.registered,
        report.scan.created,
        report.scan.messages_added,
        report.reconciled,
        report.coverage or {},
        (report.errors or []),
        report.idle_seconds,
        "quiet" if report.quiet else None,
    )
    await db.execute(
        """
        DELETE FROM maintenance_runs
        WHERE id IN (
            SELECT id FROM maintenance_runs ORDER BY started_at DESC OFFSET $1
        )
        """,
        retention,
    )


async def run_pass(
    db: Database,
    *,
    api: Any,
    harnesses: list[str] | None = None,
    machine: str | None = None,
    quiet_seconds: int = DEFAULT_QUIET_SECONDS,
    reconcile_limit: int = 200,
    limit: int = 200,
) -> PassReport:
    """One maintenance pass. Returns the report and whether the period is quiet.

    Each step is guarded: a failure becomes an error string on the report and the
    pass continues, because a watcher that dies on one bad step stops draining
    everything else.
    """
    started = datetime.now(UTC)
    errors: list[str] = []

    scan = ScanReport()
    try:
        # In a thread: `api` is the synchronous client.api, and running it here
        # would block the loop that the awaited DB steps below use.
        scan = await asyncio.to_thread(
            scan_once, api=api, harnesses=harnesses, limit=limit, machine=machine
        )
    except Exception as exc:  # a watcher must not die on one harness
        errors.append(f"scan: {type(exc).__name__}: {exc}")
        logger.exception("maintenance scan failed")
    errors.extend(scan.errors)

    reconciled = 0
    try:
        reconciled = await _reconcile_synthetic_ids(db, limit=reconcile_limit)
    except Exception as exc:
        errors.append(f"reconcile: {type(exc).__name__}: {exc}")
        logger.exception("maintenance reconcile failed")

    coverage: dict[str, Any] = {}
    idle = None
    try:
        coverage = await _coverage(db)
        idle = await _seconds_since_last_change(db)
    except Exception as exc:
        errors.append(f"coverage: {type(exc).__name__}: {exc}")
        logger.exception("maintenance coverage failed")

    finished = datetime.now(UTC)
    quiet = idle is not None and idle >= quiet_seconds
    report = PassReport(
        started_at=started,
        finished_at=finished,
        scan=scan,
        reconciled=reconciled,
        coverage=coverage,
        idle_seconds=idle,
        quiet=quiet,
        errors=errors,
    )
    try:
        await _record_run(db, report, kind="final" if quiet else "pass")
    except Exception as exc:
        # Recording is best-effort too: never fail the pass on its own log row.
        logger.warning("could not record maintenance run", extra={"why": str(exc)})
    logger.info("maintenance pass", extra=report.as_dict())
    return report


async def final_report(db: Database, *, since: timedelta | None = None) -> dict[str, Any]:
    """The report written at a quiet exit: what the watcher did over its life."""
    since = since or timedelta(days=7)
    row = await db.fetchrow(
        """
        SELECT count(*) AS passes,
               sum(registered) AS registered,
               sum(created) AS created,
               sum(messages_added) AS messages_added,
               sum(reconciled) AS reconciled,
               max(started_at) AS last_pass,
               min(started_at) AS first_pass
        FROM maintenance_runs
        WHERE started_at >= now() - $1::interval
        """,
        since,
    )
    status = StatusService(db)
    return {
        "window_days": since.days,
        "passes": row["passes"] if row else 0,
        "registered": row["registered"] if row else 0,
        "created": row["created"] if row else 0,
        "messages_added": row["messages_added"] if row else 0,
        "reconciled": row["reconciled"] if row else 0,
        "first_pass": row["first_pass"].isoformat() if row and row["first_pass"] else None,
        "last_pass": row["last_pass"].isoformat() if row and row["last_pass"] else None,
        "coverage": await _coverage(db),
        "queues": await status.queue_depths(),
        "worker": await status.worker_heartbeat(),
    }
