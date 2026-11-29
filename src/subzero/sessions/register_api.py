"""`POST /api/v1/sessions/register`: hook and watcher registration, no model.

MCP cannot see a session a model never mentions, so a harness lifecycle hook
(`subzero hook session-start`) and a history watcher register over REST with the
machine's device token instead. One endpoint serves both, and `source` is what
tells them apart in the coverage counts (sessions/registration.py).

Auth mirrors the ingest API: a live device token whose scopes include `ingest`
(a paired browser) or `agents` (a paired machine). That is deliberate: the
browser's ingest token must be able to register the chat it is about to capture,
while an arbitrary bearer string still gets 401. Funnel traffic 404s here with
every other non-chat route, so registration happens on the tailnet.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from subzero.db.pool import Database
from subzero.errors import SubzeroError
from subzero.sessions.registration import SOURCES, SessionRegistration

#: Fields a hook payload may name. Anything else is ignored, so a harness whose
#: payload grows cannot break registration.
_MAX_CHARS = {"provider": 40, "title": 200, "model": 120, "harness": 40, "machine": 60}


def _text(body: dict[str, Any], key: str, limit: int = 200) -> str | None:
    value = body.get(key)
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text[:limit] or None


def build_registration_routes(
    db: Database, registration: SessionRegistration, sessions: Any = None
) -> list[Route]:
    """Routes for registering a session at creation time.

    `sessions` is the SessionService; when present the route can also store the
    transcript a history watcher read from the harness's own files, in the same
    call as the registration. Messages are deduped by provider_message_id, so a
    watcher may re-send a session it has already seen without duplicating turns.
    """

    async def register(request: Request) -> JSONResponse:
        from subzero.ingest import _bearer_token, _validate_device_token

        token = _bearer_token(request)
        if not token:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        device = await _validate_device_token(db, token)
        if device is None:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        scopes = device.get("scopes") or []
        if not {"ingest", "agents"} & set(scopes):
            return JSONResponse(
                {"error": "this device token cannot register sessions"}, status_code=403
            )

        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "invalid json"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "expected object"}, status_code=400)

        source = _text(body, "source", 20) or "hook"
        if source not in SOURCES:
            return JSONResponse(
                {"error": f"source must be one of {', '.join(SOURCES)}"}, status_code=400
            )
        provider = _text(body, "provider", _MAX_CHARS["provider"])
        if not provider:
            return JSONResponse({"error": "provider is required"}, status_code=400)
        external = _text(body, "provider_conversation_id", 200)
        client_id = _text(body, "client_session_id", 64)
        if not external and not client_id:
            # A hook always knows its session id; refusing here keeps a
            # half-wired adapter from silently piling everything into one row.
            return JSONResponse(
                {
                    "error": "provider_conversation_id or client_session_id is required",
                    "hint": (
                        "read the id from your harness's session-start payload "
                        "(session_id / conversation_id) or the transcript filename"
                    ),
                },
                status_code=400,
            )

        try:
            result = await registration.register(
                provider=provider,
                source=source,
                provider_conversation_id=external,
                client_session_id=client_id,
                harness=_text(body, "harness", _MAX_CHARS["harness"]),
                machine=_text(body, "machine", _MAX_CHARS["machine"]) or device.get("device_name"),
                device_id=str(device.get("device_id") or ""),
                mode=_text(body, "mode", 40),
                title=_text(body, "title", _MAX_CHARS["title"]),
                model=_text(body, "model", _MAX_CHARS["model"]),
                cwd=_text(body, "cwd", 500),
                branch=_text(body, "branch", 200),
                parent_conversation_id=body.get("parent_conversation_id"),
                # A watcher names its parent by the harness's own session id.
                parent_ref=_text(body, "parent_ref", 200),
                agent_session_id=body.get("agent_session_id"),
                registered_by=str(device.get("device_id") or ""),
                revive=body.get("revive") is not False,
            )
        except SubzeroError as exc:
            # Readable, and never a masked internal error: an unknown provider
            # is the single most likely mistake in a new adapter.
            return JSONResponse({"error": str(exc)}, status_code=400)
        messages = body.get("messages")
        inserted = 0
        if messages and sessions is not None:
            if not isinstance(messages, list):
                return JSONResponse({"error": "messages must be a list"}, status_code=400)
            from subzero.importers.base import parse_timestamp

            normalized: list[dict[str, Any]] = []
            for message in messages:
                if not isinstance(message, dict) or not isinstance(message.get("content"), str):
                    continue
                if not message["content"].strip():
                    continue
                normalized.append(
                    {
                        **message,
                        "content": message["content"].replace("\x00", ""),
                        "created_at": parse_timestamp(message.get("created_at")),
                        # A harness transcript is the app's own record: imported
                        # metadata, not something a model asserted here.
                        "provenance": "imported_metadata",
                    }
                )
            inserted = await sessions.add_messages(
                UUID(str(result["session_id"])), normalized, provider=result["provider"]
            )
        payload = dict(result)
        if messages is not None:
            payload["messages_added"] = inserted
        status = 201 if result["created"] else 200
        return JSONResponse(payload, status_code=status)

    return [Route("/api/v1/sessions/register", register, methods=["POST"])]
