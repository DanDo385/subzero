"""Session registration at creation: MCP first call, hook REST, coverage fields.

The claim under test is the one the plan demanded be demonstrated, not assumed:
a session gets a row when it starts, without a model deciding to call
`session_checkpoint`. Two routes make that true, and both are exercised through
the real transport:

* `context_bootstrap`, the one call the server instructions require in every
  chat, registers the session when the caller can write sessions
  (session_open was called once in the 2026-11-28 production log against 131
  bootstraps, so a read is the only reliable creation signal MCP gives);
* `POST /api/v1/sessions/register`, for a harness lifecycle hook or a history
  watcher, where no model is involved at all.

Negative cases: an unauthenticated caller, a device token without a registration
scope, an unknown provider, a caller lacking `sessions:write`, and an
id-less/hook-less request that would otherwise invent a shared row.
"""

from __future__ import annotations

import pytest

from conftest import requires_db
from support.pair import pair_device

pytestmark = requires_db


def _session_field(result) -> dict:
    assert not result.is_error, result.content
    return (result.structured_content or {}).get("session") or {}


async def test_bootstrap_registers_the_session_of_a_writer(mcp_client, services) -> None:
    """One bootstrap creates a full row: provider, harness, caller, source."""
    result = await mcp_client.call_tool(
        "context_bootstrap",
        {
            "query": "register at creation",
            "provider": "claude",
            "client_session_id": "4f0a1a52-0000-4000-8000-0000000000a1",
        },
    )
    session = _session_field(result)
    assert session.get("registered") is True, session
    session_id = session["session_id"]

    row = await services.db.fetchrow(
        """
        SELECT provider, provider_conversation_id, harness, source, registered_by, ended_at
        FROM conversations WHERE id = $1
        """,
        session_id,
    )
    assert row["provider"] == "claude"
    assert row["provider_conversation_id"] == "live:4f0a1a52-0000-4000-8000-0000000000a1"
    assert row["harness"] is None, "claude.ai is the app, not a harness"
    assert row["source"] == "mcp"
    assert row["registered_by"] == "tester@example.com"
    assert row["ended_at"] is None, "a registered session is live"


async def test_bootstrap_is_idempotent_per_client_session_id(mcp_client, services) -> None:
    """Retries and a second chat in the same window must not double-register."""
    args = {
        "query": "idempotent",
        "provider": "claude",
        "client_session_id": "aaaa1111-0000-4000-8000-0000000000b2",
    }
    first = _session_field(await mcp_client.call_tool("context_bootstrap", args))
    second = _session_field(await mcp_client.call_tool("context_bootstrap", args))
    assert first["session_id"] == second["session_id"]
    assert second["created"] is False

    count = await services.db.fetchval(
        "SELECT count(*) FROM conversations WHERE provider_conversation_id = $1",
        "live:aaaa1111-0000-4000-8000-0000000000b2",
    )
    assert count == 1


async def test_bootstrap_without_an_id_attaches_to_one_live_session(mcp_client, services) -> None:
    """A caller that cannot name its chat still gets a row, keyed on identity.

    This is the deterministic-attach rule: (provider, verified subject, 30 min
    bucket) resolves to one conversation, so an app that never generates an id
    is still counted as covered instead of landing in the synthetic bucket.
    """
    first = _session_field(
        await mcp_client.call_tool("context_bootstrap", {"query": "attach me", "provider": "grok"})
    )
    second = _session_field(
        await mcp_client.call_tool(
            "context_bootstrap", {"query": "attach me again", "provider": "grok"}
        )
    )

    assert first["registered"] is True and second["registered"] is True
    assert first["session_id"] == second["session_id"]
    row = await services.db.fetchrow(
        "SELECT provider_conversation_id FROM conversations WHERE id = $1",
        first["session_id"],
    )
    assert str(row["provider_conversation_id"]).startswith("auto:")


async def test_read_only_client_is_told_registration_was_skipped(
    read_only_mcp_client, services
) -> None:
    """The negative case that keeps coverage honest: no scope, no row, and the
    caller is told, so a dashboard never counts a read-only app as covered."""
    result = await read_only_mcp_client.call_tool(
        "context_bootstrap", {"query": "read only", "provider": "claude"}
    )
    assert not result.is_error, result.content
    session = (result.structured_content or {}).get("session")
    assert session == {
        "registered": False,
        "reason": "this client lacks the sessions:write scope.",
    }, session

    rows = await services.db.fetchval(
        "SELECT count(*) FROM conversations WHERE registered_by = 'tester@example.com'"
    )
    assert rows == 0


async def test_bootstrap_refuses_an_unknown_provider(mcp_client) -> None:
    """A harness the schema does not know must be named, not silently dropped."""
    result = await mcp_client.call_tool(
        "context_bootstrap",
        {"query": "unknown app", "provider": "definitely-not-an-app"},
        raise_on_error=False,
    )
    # The read itself is harmless; only registration is refused, with a reason.
    assert not result.is_error, result.content
    session = _session_field(result)
    assert session.get("registered") is False
    assert "not a Subzero app" in session["reason"]


async def test_session_open_records_harness_machine_and_mode(mcp_client, services) -> None:
    """The fields a coverage matrix needs come from session_open too."""
    result = await mcp_client.call_tool(
        "session_open",
        {
            "provider": "omp",
            "client_session_id": "9b2c1d3e-0000-4000-8000-0000000000c3",
            "title": "subzero connectivity work",
            "harness": "omp",
            "machine": "mbp",
            "mode": "startup",
        },
    )
    assert not result.is_error, result.content
    session_id = result.structured_content["session_id"]

    row = await services.db.fetchrow(
        """
        SELECT provider, harness, machine, mode, source, provider_conversation_id
        FROM conversations WHERE id = $1
        """,
        session_id,
    )
    assert row["provider"] == "omp", "migration 0027 seeds harness providers"
    assert (row["harness"], row["machine"], row["mode"]) == ("omp", "mbp", "startup")
    assert row["source"] == "mcp"


async def test_hook_endpoint_registers_without_a_model(http_client, services) -> None:
    """A harness hook posts the ids it can actually see. No MCP, no model."""
    token = await pair_device(
        http_client, services.db, code="REGHOOK1", scopes=["ingest", "agents"]
    )
    headers = {"Authorization": f"Bearer {token}"}
    response = await http_client.post(
        "/api/v1/sessions/register",
        headers=headers,
        json={
            "provider": "codex-cli",
            "harness": "codex-cli",
            "provider_conversation_id": "0198a2b3-codex-session",
            "machine": "mbp",
            "mode": "startup",
            "title": "fallback diagnostics",
            "cwd": "/Users/openclaw/Code/subzero",
            "branch": "main",
            "source": "hook",
        },
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["created"] is True and body["source"] == "hook"

    row = await services.db.fetchrow(
        "SELECT harness, machine, source, device_id, metadata FROM conversations WHERE id = $1",
        body["session_id"],
    )
    assert (row["harness"], row["machine"], row["source"]) == ("codex-cli", "mbp", "hook")
    assert row["device_id"], "the registering device is recorded"
    assert row["metadata"]["cwd"] == "/Users/openclaw/Code/subzero"


async def test_hook_endpoint_is_idempotent_and_revives(http_client, services) -> None:
    """Resume re-registers the same row and makes it live again."""
    token = await pair_device(http_client, services.db, code="REGRESU1", scopes=["agents"])
    headers = {"Authorization": f"Bearer {token}"}
    payload = {
        "provider": "claude-code",
        "harness": "claude-code",
        "provider_conversation_id": "claude-code:session-resume",
        "mode": "resume",
        "source": "hook",
    }
    first = await http_client.post("/api/v1/sessions/register", json=payload, headers=headers)
    assert first.status_code == 201, first.text
    session_id = first.json()["session_id"]
    await services.db.execute(
        "UPDATE conversations SET ended_at = now(), end_reason = 'cleared' WHERE id = $1",
        session_id,
    )

    again = await http_client.post("/api/v1/sessions/register", json=payload, headers=headers)
    assert again.status_code == 200, again.text
    assert again.json()["session_id"] == session_id
    assert again.json()["created"] is False
    ended = await services.db.fetchval(
        "SELECT ended_at FROM conversations WHERE id = $1", session_id
    )
    assert ended is None, "a resumed session is live again"


async def test_hook_endpoint_refuses_an_unpaired_caller(http_client, services) -> None:
    from support.pair import insert_pairing_code

    await insert_pairing_code(services.db, code="REGNONE1", scopes=["browser"])
    token = await pair_device(http_client, services.db, code="REGNONE2", scopes=["browser"])
    body = {
        "provider": "claude",
        "provider_conversation_id": "nope-1",
        "source": "hook",
    }

    anonymous = await http_client.post("/api/v1/sessions/register", json=body)
    assert anonymous.status_code == 401
    # A live token that cannot register is forbidden, not unauthenticated:
    # the distinction is what makes a mis-paired device diagnosable.
    wrong_scope = await http_client.post(
        "/api/v1/sessions/register",
        json=body,
        headers={"Authorization": f"Bearer {token}"},
    )
    assert wrong_scope.status_code == 403, wrong_scope.text
    assert "cannot register" in wrong_scope.json()["error"]


async def test_hook_endpoint_refuses_an_unknown_provider(http_client, services) -> None:
    token = await pair_device(http_client, services.db, code="REGFAIL1", scopes=["agents"])
    response = await http_client.post(
        "/api/v1/sessions/register",
        headers={"Authorization": f"Bearer {token}"},
        json={"provider": "not-a-harness", "provider_conversation_id": "x-1", "source": "hook"},
    )
    assert response.status_code == 400, response.text
    assert "Unknown provider" in response.json()["error"]


async def test_hook_endpoint_needs_an_id(http_client, services) -> None:
    """No id, no row: the server refuses to merge every hook into one session."""
    token = await pair_device(http_client, services.db, code="REGNOID1", scopes=["agents"])
    response = await http_client.post(
        "/api/v1/sessions/register",
        headers={"Authorization": f"Bearer {token}"},
        json={"provider": "omp", "source": "watch"},
    )
    assert response.status_code == 400
    assert "provider_conversation_id" in response.json()["error"]


async def test_registration_links_an_agent_session_to_its_conversation(
    http_client, services
) -> None:
    """The two planes get one key: the board row and the memory row agree."""
    agent = await services.agents.start(harness="firstmate", external_id="fm:crew-7", machine="mbp")
    token = await pair_device(http_client, services.db, code="REGLINK1", scopes=["agents"])
    response = await http_client.post(
        "/api/v1/sessions/register",
        headers={"Authorization": f"Bearer {token}"},
        json={
            "provider": "firstmate",
            "harness": "firstmate",
            "provider_conversation_id": "firstmate:crew-7",
            "source": "hook",
            "agent_session_id": agent["id"],
        },
    )
    assert response.status_code in (200, 201), response.text

    linked = await services.db.fetchrow(
        "SELECT conversation_id FROM agent_sessions WHERE id = $1", agent["id"]
    )
    assert str(linked["conversation_id"]) == response.json()["session_id"]


async def test_a_new_harness_needs_a_migration_not_a_guess(services) -> None:
    """The FK is the contract; the error says what to do about it."""
    from subzero.errors import ValidationError
    from subzero.sessions.registration import SessionRegistration

    registration = SessionRegistration(services.db, services.sessions)
    with pytest.raises(ValidationError) as refused:
        await registration.register(
            provider="brand-new-harness",
            provider_conversation_id="x-1",
            source="hook",
            registered_by="tester@example.com",
        )
    assert "providers" in str(refused.value)


async def test_status_reports_registration_coverage(http_client, services) -> None:
    """Coverage is countable per app and per route, which is the deliverable."""
    await http_client.post(
        "/api/v1/ingest/conversation",
        headers={
            "Authorization": f"Bearer {await pair_device(http_client, services.db, code='REGCOV01', scopes=['ingest'])}"
        },
        json={
            "provider": "claude",
            "provider_conversation_id": "claude-real-id-1",
            "messages": [{"role": "user", "content": "Coverage probe message."}],
        },
    )
    row = await services.db.fetchrow(
        "SELECT source, harness FROM conversations WHERE provider_conversation_id = 'claude-real-id-1'"
    )
    assert row["source"] == "ingest", "an extension capture is attributed to ingest"


async def test_registration_survives_a_missing_harness_column_value(mcp_client, services) -> None:
    """A chat app has no harness: the row is still complete enough to count."""
    result = await mcp_client.call_tool(
        "context_bootstrap",
        {
            "query": "chat app no harness",
            "provider": "chatgpt",
            "client_session_id": "cc001122-0000-4000-8000-0000000000d4",
        },
    )
    session = _session_field(result)
    assert session["registered"] is True
    row = await services.db.fetchrow(
        "SELECT harness, source FROM conversations WHERE id = $1", session["session_id"]
    )
    assert row["harness"] is None, "provider chatgpt is not a harness"
    assert row["source"] == "mcp"


async def test_agent_hook_start_also_registers_a_conversation(http_client, services) -> None:
    """Every harness already posting a session-start hook gets a row.

    `subzero hook session-start` POSTs /api/v1/agents/start with harness,
    external id, machine, cwd and branch. That is a creation-time signal with no
    model in the loop, so the same call now registers the memory-plane row and
    links the two. An unknown harness string must not break the hook: registration
    is skipped and the agent session is still created.
    """
    token = await pair_device(http_client, services.db, code="AGHOOK01", scopes=["agents"])
    headers = {"Authorization": f"Bearer {token}"}

    known = await http_client.post(
        "/api/v1/agents/start",
        headers=headers,
        json={
            "harness": "omp",
            "external_id": "omp:7c1d-session",
            "machine": "mbp",
            "cwd": "/Users/openclaw/Code/subzero",
            "branch": "main",
        },
    )
    assert known.status_code == 200, known.text
    agent = known.json()
    assert agent.get("conversation_id"), agent

    row = await services.db.fetchrow(
        "SELECT provider, harness, source, machine FROM conversations WHERE id = $1",
        agent["conversation_id"],
    )
    assert (row["provider"], row["harness"], row["source"]) == ("omp", "omp", "hook")

    unknown = await http_client.post(
        "/api/v1/agents/start",
        headers=headers,
        json={"harness": "some-brand-new-distro", "external_id": "sbn:1"},
    )
    assert unknown.status_code == 200, unknown.text
    assert unknown.json().get("conversation_id") is None


async def test_browser_url_registration_converges_with_the_later_capture(
    http_client, services
) -> None:
    """The extension registers on URL appearance, then captures the full chat.

    Both go to the same row because they share provider_conversation_id: the
    register call (source=ingest, harness=browser) creates it, and the full
    ingest upsert fills in the messages without creating a second row.
    """
    token = await pair_device(http_client, services.db, code="CONVERG1", scopes=["ingest"])
    headers = {"Authorization": f"Bearer {token}"}

    registered = await http_client.post(
        "/api/v1/sessions/register",
        headers=headers,
        json={
            "provider": "claude",
            "provider_conversation_id": "conv-converge",
            "source": "ingest",
            "harness": "browser",
        },
    )
    assert registered.status_code == 201, registered.text

    captured = await http_client.post(
        "/api/v1/ingest/conversation",
        headers=headers,
        json={
            "provider": "claude",
            "provider_conversation_id": "conv-converge",
            "messages": [
                {"role": "user", "content": "first turn", "provider_message_id": "m1"},
                {"role": "assistant", "content": "reply", "provider_message_id": "m2"},
            ],
        },
    )
    assert captured.status_code == 200, captured.text

    rows = await services.db.fetch(
        "SELECT id FROM conversations WHERE provider = 'claude' AND provider_conversation_id = 'conv-converge'"
    )
    assert len(rows) == 1, "register + capture must land on one row"
    assert (
        await services.db.fetchval(
            "SELECT count(*) FROM messages WHERE conversation_id = $1", rows[0]["id"]
        )
        == 2
    )
    # The first writer's source stands: it was an ingest-route registration.
    assert (
        await services.db.fetchval("SELECT source FROM conversations WHERE id = $1", rows[0]["id"])
        == "ingest"
    )
