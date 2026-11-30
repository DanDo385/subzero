"""Which MCP tools are actually called, and which never are.

Every tool call is written to ``mcp_tool_calls`` by a middleware, best effort:
the name, the outcome, the duration and who called. Arguments and results are
never stored, so the table is safe to keep and cheap to aggregate.

``subzero usage`` reads it against the tool surface this code registers, which
is the evidence for retiring a tool rather than guessing from the source.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, cast
from unittest.mock import MagicMock

from fastmcp import FastMCP
from fastmcp.server.middleware import Middleware, MiddlewareContext

from subzero.auth.principal import current_principal
from subzero.db.pool import Database
from subzero.logging_setup import get_logger, request_id_var
from subzero.mcp import register_all
from subzero.services import Services

logger = get_logger(__name__)

#: A slow audit must never slow the tool it describes.
_RECORD_TIMEOUT_S = 0.5


class ToolUsageMiddleware(Middleware):
    """Record one row per tool call. Never fails the call it observes."""

    def __init__(self, *, db: Database) -> None:
        self._db = db

    async def on_call_tool(self, context: MiddlewareContext, call_next):  # type: ignore[no-untyped-def]
        tool = getattr(context.message, "name", None) or "?"
        started = time.perf_counter()
        status, error_class = "ok", None
        try:
            return await call_next(context)
        except Exception as exc:
            status, error_class = "error", type(exc).__name__
            raise
        finally:
            await self._record(
                tool, status, error_class, int((time.perf_counter() - started) * 1000)
            )

    async def _record(self, tool: str, status: str, error_class: str | None, ms: int) -> None:
        try:
            principal = current_principal()
            await asyncio.wait_for(
                self._db.execute(
                    """
                    INSERT INTO mcp_tool_calls (
                        tool, status, error_class, duration_ms,
                        principal, client_id, provider, request_id
                    ) VALUES ($1,$2,$3,$4,$5,$6,$7,$8)
                    """,
                    tool,
                    status,
                    error_class,
                    ms,
                    principal.subject,
                    principal.client_id,
                    principal.provider,
                    request_id_var.get(),
                ),
                timeout=_RECORD_TIMEOUT_S,
            )
        except Exception:
            # Usage data is an observation, not the request. Say so once and move on.
            logger.warning("tool usage write failed", extra={"tool": tool})


@dataclass(frozen=True)
class ToolStat:
    tool: str
    calls: int
    errors: int
    last_called: datetime | None


@dataclass
class UsageReport:
    days: int | None
    stats: list[ToolStat] = field(default_factory=list)
    unused: list[str] = field(default_factory=list)

    @property
    def total_calls(self) -> int:
        return sum(stat.calls for stat in self.stats)

    @property
    def used(self) -> int:
        return len(self.stats)


async def registered_tools() -> list[str]:
    """Every tool this code registers, with no auth filter and no database.

    A plain FastMCP plus stubbed services is the same registration the server
    builds; nothing here calls a tool, so the stubs are never used.
    """
    mcp = FastMCP(name="usage")
    register_all(mcp, cast(Services, MagicMock()))
    return sorted(tool.name for tool in await mcp.list_tools())


async def collect(
    db: Database,
    *,
    days: int = 30,
    registered: list[str] | None = None,
) -> UsageReport:
    """Calls per tool in the window, plus the registered tools that never ran."""
    window = days if days and days > 0 else None
    rows = await db.fetch(
        """
        SELECT tool,
               count(*) AS calls,
               count(*) FILTER (WHERE status = 'error') AS errors,
               max(created_at) AS last_called
        FROM mcp_tool_calls
        WHERE $1::int IS NULL OR created_at >= now() - make_interval(days => $1::int)
        GROUP BY tool
        ORDER BY calls DESC, tool
        """,
        window,
    )
    stats = [
        ToolStat(
            tool=row["tool"],
            calls=int(row["calls"]),
            errors=int(row["errors"]),
            last_called=row["last_called"],
        )
        for row in rows
    ]
    if registered is None:
        registered = await registered_tools()
    called = {stat.tool for stat in stats}
    return UsageReport(
        days=window,
        stats=stats,
        unused=sorted(set(registered) - called),
    )


def when(value: datetime | None) -> str:
    if value is None:
        return "never"
    seconds = max(0, int((datetime.now(UTC) - value).total_seconds()))
    if seconds < 60:
        return "just now"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes}m ago"
    hours = minutes // 60
    if hours < 24:
        return f"{hours}h ago"
    return f"{hours // 24}d ago"


def as_json(report: UsageReport) -> dict[str, Any]:
    return {
        "days": report.days,
        "total_calls": report.total_calls,
        "tools_used": report.used,
        "stats": [
            {
                "tool": stat.tool,
                "calls": stat.calls,
                "errors": stat.errors,
                "last_called": stat.last_called.isoformat() if stat.last_called else None,
            }
            for stat in report.stats
        ],
        "unused": report.unused,
    }
