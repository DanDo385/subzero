"""Register a session when it is created, with the fields that identify it.

MCP is not a transcript tap: the server only learns about a chat when a client
calls a tool. That makes the first call the registration point, and three
callers reach it - the MCP tools (a model choosing `session_open` or
`context_bootstrap`), a harness lifecycle hook (`subzero hook session-start`),
and a history watcher that sees a transcript file appear. All three must land
on one row with the same information, so the rule lives here once:

    provider + provider_conversation_id  ->  the conversation row

`provider_conversation_id` is what makes registration honest. A caller that can
see its platform's id (a hook reading the harness payload, a watcher reading the
filename, the browser extension reading the URL) supplies it and gets one row
per real chat. A caller that cannot (a chat app's model) supplies
`client_session_id`, the UUID the instructions tell it to generate per chat.
Neither is guessed: this module refuses to invent an id, because the store's
day-granular synthetic ids merge unrelated chats.

Rows carry `source` ('mcp' | 'hook' | 'watch' | 'ingest' | 'import'), which is
what the coverage matrix in docs/diagnostics counts per app and per route.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from subzero.auth import scopes
from subzero.db.pool import Database
from subzero.errors import ValidationError
from subzero.sessions.conversations import LIVE_ID_PREFIX, ConversationStore

#: Providers that are hosted chat apps rather than local coding harnesses. A
#: chat app has no harness: the app IS the provider, so `harness` stays NULL and
#: the coverage matrix counts it under the app. Anything else that can own a
#: conversation row (claude-code, codex-cli, omp, pi, opencode, cursor, agy,
#: firstmate) is a harness, and its provider id is the harness name.
CHAT_PROVIDERS = frozenset({"chatgpt", "claude", "gemini", "grok", "muse", "codex", "system"})

#: Where a registration came from. conversations.source has a CHECK with these.
SOURCES = ("mcp", "ingest", "hook", "watch", "import")

#: A registration has to identify one chat: the platform's own id, or the
#: caller's per-chat UUID. "A title and a hope" does not.
_MISSING_ID = (
    "Registration needs one of provider_conversation_id (the id your platform "
    "shows for this chat) or client_session_id (a UUID you generate once per "
    "chat and keep passing). Nothing was created."
)


def _clean(value: Any, limit: int, *, field: str) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if len(text) > limit:
        raise ValidationError(f"{field} must be at most {limit} characters.")
    return text


def _parent(value: Any) -> UUID | None:
    if value in (None, ""):
        return None
    try:
        return UUID(str(value))
    except ValueError as exc:
        raise ValidationError("parent_conversation_id must be a session id (UUID).") from exc


class SessionRegistration:
    """One place that turns a "this session exists" signal into a full row."""

    def __init__(self, db: Database, conversations: ConversationStore) -> None:
        self._db = db
        self._conversations = conversations
        self._providers: frozenset[str] | None = None

    async def register_from_call(
        self,
        *,
        principal: Any,
        provider: str | None = None,
        provider_conversation_id: str | None = None,
        client_session_id: str | None = None,
        title: str | None = None,
        model: str | None = None,
        source: str = "mcp",
        revive: bool = False,
    ) -> dict[str, Any]:
        """Register on the first tool call of a chat, from who is calling.

        `context_bootstrap` is the one call the server instructions require in
        every chat, and `session_open` is called almost never (1 call against
        131 bootstraps in the 2026-11-28 production log), so a read is the only
        reliable creation signal MCP gives. Identity fields come from the
        verified token (subject, app from redirect URIs), never from a name the
        client chose. A caller without `sessions:write` gets a clear refusal
        rather than a silent no-op, so coverage is never assumed.
        """
        if principal is None or principal.is_anonymous:
            return {"registered": False, "reason": "an authenticated caller is required."}
        if not principal.has(scopes.SESSIONS_WRITE):
            return {
                "registered": False,
                "reason": f"this client lacks the {scopes.SESSIONS_WRITE} scope, "
                "so Subzero recorded no session for it.",
            }
        known = await self._provider_ids()
        cleaned = (provider or principal.provider or "").strip().lower()
        if cleaned not in known:
            return {
                "registered": False,
                "reason": (
                    f"provider {cleaned or 'unknown'!r} is not a Subzero app. Pass the "
                    "app you are (chatgpt, claude, gemini, grok, muse, codex, or a "
                    "harness id) and the session will be recorded."
                ),
            }
        # Only a non-chat provider implies a harness; naming claude as the
        # harness of a claude.ai chat would double-count the same app.
        implied = (provider or "").strip().lower() or cleaned
        harness = implied if implied not in CHAT_PROVIDERS else None
        result = await self.register(
            provider=cleaned,
            source=source,
            provider_conversation_id=provider_conversation_id,
            client_session_id=client_session_id,
            harness=harness if harness in known else None,
            device_id=getattr(principal, "device_id", None),
            title=title,
            model=model,
            registered_by=principal.subject,
            revive=revive,
        )
        return {"registered": True, **result}

    async def register_for_caller(
        self,
        *,
        provider: str | None,
        subject: str,
        client_session_id: str | None = None,
        provider_conversation_id: str | None = None,
        source: str = "mcp",
        harness: str | None = None,
        machine: str | None = None,
        device_id: str | None = None,
        mode: str | None = None,
        title: str | None = None,
        model: str | None = None,
        parent_conversation_id: Any = None,
    ) -> dict[str, Any]:
        """Register the caller's live chat without asking the model to be exact.

        Used by `context_bootstrap` (the one call the instructions make in
        every chat) and by the hook endpoint. A caller that names its chat
        gets that id; one that cannot is attached deterministically to its own
        live session, which is what turns a first tool call into a session row.
        An unknown provider is reported, not guessed: rows must not be filed
        under an app the schema does not know.
        """
        known = await self._provider_ids()
        cleaned = (provider or "").strip().lower() or None
        if cleaned not in known:
            return {
                "registered": False,
                "reason": (
                    f"provider {cleaned or 'unknown'!r} is not a Subzero app, so no "
                    "session was created. Pass provider explicitly."
                ),
            }
        try:
            result = await self.register(
                provider=cleaned,
                source=source,
                provider_conversation_id=provider_conversation_id,
                client_session_id=client_session_id,
                harness=harness,
                machine=machine,
                device_id=device_id,
                mode=mode,
                title=title,
                model=model,
                parent_conversation_id=parent_conversation_id,
                registered_by=subject,
            )
        except ValidationError as exc:
            return {"registered": False, "reason": str(exc)}
        return {"registered": True, **result}

    async def _provider_ids(self) -> frozenset[str]:
        """Read once per instance, like `ingest._known_providers`.

        The list changes only through migrations, and a server that applies one
        restarts, so the cache cannot outlive its truth. It is per-instance, not
        per-class, because the test suite rebuilds the schema for every test.
        """
        if self._providers is None:
            rows = await self._db.fetch("SELECT id FROM providers")
            self._providers = frozenset(r["id"] for r in rows)
        return self._providers

    async def register(
        self,
        *,
        provider: str,
        source: str = "mcp",
        provider_conversation_id: str | None = None,
        client_session_id: str | None = None,
        harness: str | None = None,
        machine: str | None = None,
        device_id: str | None = None,
        mode: str | None = None,
        title: str | None = None,
        model: str | None = None,
        cwd: str | None = None,
        branch: str | None = None,
        parent_conversation_id: Any = None,
        agent_session_id: Any = None,
        started_at: Any = None,
        registered_by: str | None = None,
        revive: bool = False,
    ) -> dict[str, Any]:
        """Create or revive the conversation row for one session. Idempotent.

        Returns the row summary plus `created`, and links `agent_sessions` to
        the conversation when an agent-session id travels with the signal, so
        the live board and the memory plane name the same session.
        """
        if source not in SOURCES:
            raise ValidationError(f"source must be one of {', '.join(SOURCES)}.")
        cleaned_provider = _clean(provider, 40, field="provider")
        if not cleaned_provider:
            raise ValidationError("provider is required: which app or harness is this session?")

        # conversations.provider is a FK to providers, which only migrations
        # seed. Checked here because an uncaught ForeignKeyViolationError is
        # masked as "Internal error in Subzero" (mcp/errors.py has no FK
        # branch), which is what a firstmate/omp session did before 0027.
        known = await self._provider_ids()
        if cleaned_provider not in known:
            raise ValidationError(
                f"Unknown provider {cleaned_provider!r}. An app must be a row in "
                "`providers` (migrations seed the chat apps and harnesses), so a new "
                "harness needs a migration, not a guess. Known: " + ", ".join(sorted(known)) + "."
            )

        external = _clean(provider_conversation_id, 200, field="provider_conversation_id")
        client_id = _clean(client_session_id, 64, field="client_session_id")
        if not external and client_id:
            external = f"{LIVE_ID_PREFIX}{client_id}"
        caller = _clean(registered_by, 200, field="registered_by")
        if not external and not caller:
            # A named identity is enough: ensure_conversation derives the
            # deterministic live-session id from it. Without either, an id
            # would be invented from the title, which merges unrelated chats.
            raise ValidationError(_MISSING_ID)

        conversation_id, created = await self._conversations.ensure_conversation(
            provider=cleaned_provider,
            provider_conversation_id=external,
            title=title,
            model=model,
            started_at=started_at,
            harness=_clean(harness, 40, field="harness"),
            machine=_clean(machine, 60, field="machine"),
            device_id=_clean(device_id, 80, field="device_id"),
            mode=_clean(mode, 40, field="mode"),
            parent_conversation_id=_parent(parent_conversation_id),
            source=source,
            registered_by=caller,
            revive=revive,
            registration={
                "cwd": _clean(cwd, 500, field="cwd"),
                "branch": _clean(branch, 200, field="branch"),
            },
        )
        if agent_session_id is not None:
            await self._link_agent_session(conversation_id, agent_session_id)
        return {
            "session_id": str(conversation_id),
            "created": created,
            "provider": cleaned_provider,
            "source": source,
        }

    async def _link_agent_session(self, conversation_id: UUID, agent_session_id: Any) -> None:
        try:
            agent_uuid = UUID(str(agent_session_id))
        except ValueError as exc:
            raise ValidationError("agent_session_id must be a UUID.") from exc
        await self._db.execute(
            """
            UPDATE agent_sessions SET conversation_id = $2
             WHERE id = $1 AND conversation_id IS DISTINCT FROM $2
            """,
            agent_uuid,
            conversation_id,
        )

    async def register_for_agent_session(
        self,
        *,
        agent_session_id: str,
        harness: str,
        external_id: str | None,
        machine: str | None = None,
        device_id: str | None = None,
        cwd: str | None = None,
        branch: str | None = None,
        mode: str | None = None,
    ) -> str | None:
        """Register the memory row for a live coding session. Best-effort.

        A harness hook already POSTs /api/v1/agents/start with its own session
        id, machine, cwd and branch, so that call is a creation-time signal
        with no model in it; the agent row and the conversation row are then the
        same session, linked by agent_sessions.conversation_id.

        The id is the harness's own session id, with the "<harness>:" prefix the
        hook adds stripped, so an explicit /api/v1/sessions/register for the
        same chat resolves to this row instead of a second one.

        Returns None when nothing could be registered: an unknown harness (a
        distro name nobody migrated) must never fail the hook, because a hook
        that fails the harness is worse than a session nobody counted.
        """
        if not external_id:
            return None
        cleaned_harness = (harness or "").strip().lower()
        if cleaned_harness not in await self._provider_ids():
            return None
        conversation_key = external_id.removeprefix(f"{cleaned_harness}:") or external_id
        try:
            result = await self.register(
                provider=cleaned_harness,
                source="hook",
                provider_conversation_id=conversation_key,
                harness=cleaned_harness,
                machine=machine,
                device_id=device_id,
                mode=mode,
                cwd=cwd,
                branch=branch,
                agent_session_id=agent_session_id,
                registered_by=device_id or machine,
                revive=True,
            )
        except ValidationError:
            return None
        return str(result["session_id"])
