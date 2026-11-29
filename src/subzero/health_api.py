"""`GET /status`: one endpoint for which front answered and how backed up it is.

The deployment has two stateless MCP fronts over one Postgres
(docs/diagnostics/STATE-2026-11-28.md §1), which makes three questions that
`/healthz` and `/readyz` cannot answer: *which process replied*, *is it dialled
into the database I think it is*, and *how deep are the queues right now*.
Operators asked all three by hand during the 2026-11-28 CLI-tools investigation;
this route is the written-down version of that check.

Body is identity and counts only, never user content, so both fronts answer
with the same shape and the response is safe to log. `runs_cli_here` states
which front can serve `run_cli_on_mbp` (mcp/tools_cli.py hides the tools
everywhere else), which is what a connector configuration bug looks like from
outside.

Auth mirrors the agents API (a live MCP access token or an agents-scoped
device token), and over the Funnel the route 404s with every other non-chat
path (server.py FunnelGuardMiddleware), so it stays tailnet-only.
"""

from __future__ import annotations

import os
import socket
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from subzero.cli_host.runner import runs_on_this_host
from subzero.config import Settings
from subzero.db.pool import Database
from subzero.logging_setup import get_logger
from subzero.status import StatusService

logger = get_logger(__name__)


async def bearer_is_authenticated(request: Request, *, auth: Any, db: Database) -> bool:
    """MCP access token, or an agents-scoped device token; nothing else.

    The OAuth token a chat app already holds and the device token a machine
    already holds both prove the caller is one of ours; an arbitrary bearer
    string verifies against neither. With `auth_mode="none"` (development
    only, refused at startup in production) every request is as authenticated
    as the tools themselves.
    """
    if auth is None:
        return True
    header = request.headers.get("authorization", "")
    if not header.startswith("Bearer "):
        return False
    token = header[7:].strip()
    if not token:
        return False
    try:
        if await auth.verify_token(token) is not None:
            return True
    except Exception:
        logger.warning("status token verification failed", exc_info=True)
    from subzero.ingest import _validate_device_token

    try:
        device = await _validate_device_token(db, token)
    except Exception:
        device = None
    return bool(device and "agents" in (device.get("scopes") or []))


def build_status_route(settings: Settings, *, services: Any, auth: Any = None) -> list[Route]:
    """Build /status as a closure over THIS app's settings (see server.py)."""
    status_service: StatusService = services.status
    db: Database = services.db

    async def status(request: Request) -> Response:
        if not await bearer_is_authenticated(request, auth=auth, db=db):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        if not db.is_open:
            return JSONResponse({"error": "unavailable"}, status_code=503)
        try:
            depths = await status_service.queue_depths()
            heartbeat = await status_service.worker_heartbeat()
            counts = await status_service.inventory_counts()
            coverage = await status_service.registration_coverage()
        except Exception:
            logger.exception("status query failed")
            return JSONResponse({"error": "unavailable"}, status_code=503)
        return JSONResponse(
            {
                "service": "subzero",
                "served_by": f"{socket.gethostname()}:{os.getpid()}",
                "base_url": str(settings.base_url).rstrip("/"),
                "cli_runner": settings.cli_runner,
                "runs_cli_here": runs_on_this_host(settings),
                "backend": {
                    "database_target": settings.database_target(),
                    "database": settings.database_target().split(" on ")[0],
                },
                "queues": {
                    "vault_writes": {
                        "queued": depths.get("vault_pending", 0),
                        "leased": depths.get("vault_leased", 0),
                        "conflicts": depths.get("vault_conflicts", 0),
                    },
                    "reclassification": depths.get("reclassification", 0),
                    "dispatch": depths.get("dispatch", 0),
                    "review": depths.get("review", 0),
                },
                "worker": heartbeat,
                "counts": counts,
                "coverage": coverage,
            }
        )

    return [Route("/status", status, methods=["GET"])]
