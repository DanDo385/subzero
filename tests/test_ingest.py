"""Integration tests for the browser extension ingest endpoint.

Pairing/401 smoke: tests/e2e/test_capture.py. This module keeps handoff,
screening, batch ordering, muse, and multi-provider ingest.
"""

from __future__ import annotations

from uuid import UUID

import httpx
import pytest

from conftest import requires_db
from subzero.auth.principal import Principal
from support.ingest import load_fixture
from support.pair import insert_pairing_code

pytestmark = requires_db


@pytest.fixture
async def pairing_code(services):
    return await insert_pairing_code(services.db, code="TESTPAIR42")


@pytest.fixture
async def device_token(http_client: httpx.AsyncClient, pairing_code: str) -> str:
    response = await http_client.post(
        "/api/v1/auth/pair-device", json={"pairing_code": pairing_code}
    )
    assert response.status_code == 200, response.text
    return response.json()["device_token"]


async def test_legacy_unauthenticated_registration_is_disabled(http_client):
    response = await http_client.post(
        "/api/v1/auth/register-device", json={"device_name": "attacker"}
    )
    assert response.status_code == 404


async def test_pairing_rejects_unknown_code(http_client):
    response = await http_client.post(
        "/api/v1/auth/pair-device", json={"pairing_code": "UNKNOWN42"}
    )
    assert response.status_code == 403


async def test_unauthorized_handoff(http_client):
    """Handoff without a token returns 401."""
    resp = await http_client.get("/api/v1/handoff")
    assert resp.status_code == 401


async def test_ingest_missing_fields(http_client, device_token):
    """Ingest without required fields returns 400."""
    resp = await http_client.post(
        "/api/v1/ingest/conversation",
        json={"messages": []},
        headers={"Authorization": f"Bearer {device_token}"},
    )
    assert resp.status_code == 400


@pytest.mark.parametrize("provider", ["claude", "chatgpt", "gemini", "grok"])
async def test_ingest_new_conversation(http_client, device_token, provider):
    """Ingest a new conversation creates it."""
    payload = load_fixture(provider)
    resp = await http_client.post(
        "/api/v1/ingest/conversation",
        json=payload,
        headers={"Authorization": f"Bearer {device_token}"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "created"
    assert data["messages_inserted"] == len(payload["messages"])
    assert data["messages_skipped"] == 0


@pytest.mark.parametrize("provider", ["claude", "chatgpt", "gemini", "grok"])
async def test_ingest_idempotent(http_client, device_token, provider):
    """Re-sending the same conversation is idempotent."""
    payload = load_fixture(provider)
    # First send.
    resp1 = await http_client.post(
        "/api/v1/ingest/conversation",
        json=payload,
        headers={"Authorization": f"Bearer {device_token}"},
    )
    assert resp1.status_code == 200
    data1 = resp1.json()

    # Second send — same payload.
    resp2 = await http_client.post(
        "/api/v1/ingest/conversation",
        json=payload,
        headers={"Authorization": f"Bearer {device_token}"},
    )
    assert resp2.status_code == 200
    data2 = resp2.json()

    # Same conversation ID.
    assert data2["conversation_id"] == data1["conversation_id"]
    # Status is "updated" (upsert hit the existing row).
    assert data2["status"] == "updated"
    # No new messages inserted (all skipped by dedup).
    assert data2["messages_inserted"] == 0
    assert data2["messages_skipped"] == len(payload["messages"])


async def test_ingest_accepts_muse(http_client, device_token):
    """The extension captures Muse; the server must know the provider."""
    payload = load_fixture("grok")
    payload["provider"] = "muse"
    payload["provider_conversation_id"] = "muse-conversation-1"
    resp = await http_client.post(
        "/api/v1/ingest/conversation",
        json=payload,
        headers={"Authorization": f"Bearer {device_token}"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["messages_inserted"] == len(payload["messages"])


@pytest.mark.parametrize("provider", ["claude", "chatgpt"])
async def test_ingest_append_messages(http_client, device_token, provider, services):
    """Sending a conversation with additional messages appends only the new ones."""
    payload = load_fixture(provider)
    # First send with original messages.
    resp1 = await http_client.post(
        "/api/v1/ingest/conversation",
        json=payload,
        headers={"Authorization": f"Bearer {device_token}"},
    )
    assert resp1.status_code == 200

    # Add a new message.
    payload["messages"].append(
        {
            "provider_message_id": f"{provider}-new-msg-001",
            "role": "assistant",
            "content": "This is a follow-up response that was added later.",
            "created_at": "2026-10-15T12:00:00Z",
            "model": payload.get("model"),
        }
    )

    resp2 = await http_client.post(
        "/api/v1/ingest/conversation",
        json=payload,
        headers={"Authorization": f"Bearer {device_token}"},
    )
    assert resp2.status_code == 200
    data = resp2.json()
    assert data["status"] == "updated"
    assert data["messages_inserted"] == 1  # Only the new message.
    assert data["messages_skipped"] == len(payload["messages"]) - 1
    # The appended message takes the next sequence slot: stored order has no gaps.
    sequences = await services.db.fetch(
        "SELECT sequence FROM messages WHERE conversation_id = $1 ORDER BY sequence",
        UUID(data["conversation_id"]),
    )
    assert [row["sequence"] for row in sequences] == list(range(len(payload["messages"])))


async def test_a_batch_stores_each_message_once_in_order(http_client, device_token, services):
    messages = [
        {"provider_message_id": "m1", "role": "user", "content": "first"},
        {"provider_message_id": "m2", "role": "assistant", "content": "second"},
        {"provider_message_id": "m1", "role": "user", "content": "first, repeated"},
        {"provider_message_id": "m3", "role": "assistant", "content": "   "},
        {"role": "user", "content": "no id"},
    ]
    resp = await http_client.post(
        "/api/v1/ingest/conversation",
        json={"provider": "claude", "provider_conversation_id": "batch", "messages": messages},
        headers={"Authorization": f"Bearer {device_token}"},
    )
    assert resp.status_code == 200
    assert resp.json()["messages_inserted"] == 3
    rows = await services.db.fetch(
        "SELECT provider_message_id, content, sequence FROM messages "
        "WHERE conversation_id = $1 ORDER BY sequence",
        UUID(resp.json()["conversation_id"]),
    )
    assert [(r["provider_message_id"], r["content"], r["sequence"]) for r in rows] == [
        ("m1", "first", 0),
        ("m2", "second", 1),
        (None, "no id", 2),
    ]


async def test_a_capture_is_screened_and_never_lowered(http_client, device_token, services):
    async def send(content: str) -> str:
        resp = await http_client.post(
            "/api/v1/ingest/conversation",
            json={
                "provider": "chatgpt",
                "provider_conversation_id": "screened",
                "messages": [
                    {"provider_message_id": content[:8], "role": "user", "content": content}
                ],
            },
            headers={"Authorization": f"Bearer {device_token}"},
        )
        assert resp.status_code == 200
        return await services.db.fetchval(
            "SELECT sensitivity::text FROM conversations WHERE id = $1",
            UUID(resp.json()["conversation_id"]),
        )

    assert await send("What should I cook tonight?") == "normal"
    assert await send("My SSN is 123-45-6789, fill in the form") == "highly_sensitive"
    # A later, harmless capture never makes it less private.
    assert await send("Thanks, that worked") == "highly_sensitive"


async def test_revoke_device(http_client, device_token, services):
    """Revoking a device token invalidates it."""
    # The fixture token is paired through the one-time-code endpoint.
    device_token_new = device_token
    device_id = await services.db.fetchval(
        "SELECT device_id FROM device_tokens WHERE token = $1", device_token
    )
    assert device_id is not None

    # Revoke it.
    resp = await http_client.delete(
        f"/api/v1/auth/devices/{device_id}",
        headers={"Authorization": f"Bearer {device_token_new}"},
    )
    assert resp.status_code == 200

    # Token should now be invalid.
    resp = await http_client.get(
        "/api/v1/handoff",
        headers={"Authorization": f"Bearer {device_token_new}"},
    )
    assert resp.status_code == 401


async def test_handoff_returns_data(http_client, device_token):
    """Handoff endpoint returns JSON even when empty."""
    resp = await http_client.get(
        "/api/v1/handoff",
        headers={"Authorization": f"Bearer {device_token}"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert "handoff" in data


async def test_handoff_contains_a_saved_checkpoint(http_client, device_token, services):
    await services.sessions.checkpoint(
        provider="claude",
        provider_conversation_id="handoff-test",
        principal=Principal(subject="tester@example.com", provider="claude"),
        title="Editor project handoff",
        summary="Next step: configure the editor language server.",
    )
    response = await http_client.get(
        "/api/v1/handoff", headers={"Authorization": f"Bearer {device_token}"}
    )
    assert response.status_code == 200
    assert "configure the editor language server" in response.json()["handoff"]


async def test_recapture_never_removes_history(http_client, device_token, services):
    """A later, thinner capture (fewer messages, blank title, fewer attachments)
    only ever adds: stored messages, title, model and attachments survive."""
    headers = {"Authorization": f"Bearer {device_token}"}
    full = load_fixture("claude")
    full["provider_conversation_id"] = "history-guard-1"
    full["title"] = "The real title"
    full["model"] = "claude-test-model"
    full["attachments"] = [
        {"provider_attachment_id": "att-1", "file_name": "a.pdf"},
        {"provider_attachment_id": "att-2", "file_name": "b.png"},
    ]
    first = await http_client.post("/api/v1/ingest/conversation", json=full, headers=headers)
    assert first.status_code == 200, first.text
    conv_id = UUID(first.json()["conversation_id"])
    stored = len(full["messages"])

    thin = {
        "provider": "claude",
        "provider_conversation_id": "history-guard-1",
        "title": "  ",
        "model": "",
        "messages": [
            full["messages"][-1],
            {"provider_message_id": "later-1", "role": "user", "content": "a new turn"},
        ],
        "attachments": [{"provider_attachment_id": "att-3", "file_name": "c.txt"}],
    }
    second = await http_client.post("/api/v1/ingest/conversation", json=thin, headers=headers)
    assert second.status_code == 200, second.text
    assert second.json()["messages_inserted"] == 1

    row = await services.db.fetchrow(
        "SELECT title, model, metadata FROM conversations WHERE id = $1", conv_id
    )
    assert row["title"] == "The real title"
    assert row["model"] == "claude-test-model"
    ids = [a["provider_attachment_id"] for a in row["metadata"]["_attachments"]]
    assert ids == ["att-1", "att-2", "att-3"]

    messages = await services.db.fetch(
        "SELECT provider_message_id FROM messages WHERE conversation_id = $1 ORDER BY sequence",
        conv_id,
    )
    assert len(messages) == stored + 1
    assert [m["provider_message_id"] for m in messages][:stored] == [
        m["provider_message_id"] for m in full["messages"]
    ]
    assert messages[-1]["provider_message_id"] == "later-1"


async def test_sync_state_reports_what_the_server_has(http_client, device_token):
    """The extension asks which conversations exist and how fresh they are,
    then fetches only newer ones. Provider update times only move forward."""
    headers = {"Authorization": f"Bearer {device_token}"}
    unauthorized = await http_client.get("/api/v1/ingest/sync-state?provider=claude")
    assert unauthorized.status_code == 401

    payload = load_fixture("claude")
    payload["provider_conversation_id"] = "sync-1"
    payload["updated_at"] = "2026-11-13T10:00:00Z"
    assert (
        await http_client.post("/api/v1/ingest/conversation", json=payload, headers=headers)
    ).status_code == 200
    # A stale capture (older update time) must not move the watermark back.
    payload["updated_at"] = "2026-11-01T00:00:00Z"
    assert (
        await http_client.post("/api/v1/ingest/conversation", json=payload, headers=headers)
    ).status_code == 200

    state = (
        await http_client.get("/api/v1/ingest/sync-state?provider=claude", headers=headers)
    ).json()
    assert state["count"] == 1
    assert state["conversations"]["sync-1"].startswith("2026-11-13T10:00:00")
    assert state["latest"] == state["conversations"]["sync-1"]

    empty = (
        await http_client.get("/api/v1/ingest/sync-state?provider=grok", headers=headers)
    ).json()
    assert empty == {"provider": "grok", "count": 0, "latest": None, "conversations": {}}

    # recent=N: only the most recently updated, which is all a sync needs.
    payload["provider_conversation_id"] = "sync-2"
    payload["updated_at"] = "2026-11-14T10:00:00Z"
    assert (
        await http_client.post("/api/v1/ingest/conversation", json=payload, headers=headers)
    ).status_code == 200
    newest = (
        await http_client.get("/api/v1/ingest/sync-state?provider=claude&recent=1", headers=headers)
    ).json()
    assert list(newest["conversations"]) == ["sync-2"]
    bad = await http_client.get(
        "/api/v1/ingest/sync-state?provider=claude&recent=x", headers=headers
    )
    assert bad.status_code == 400


async def test_sync_state_returns_everything_a_backfill_asks_for(
    services, http_client, device_token
):
    """A full backfill must be able to name every conversation the server has.

    The ceiling used to be 2000, so on a provider with more history than that the
    extension could not confirm the older conversations, refetched them and
    resent them, inserting nothing. Asking for more than the old ceiling must
    return more than the old ceiling.
    """
    wanted = 2500
    await services.db.execute(
        """
        INSERT INTO conversations (
            provider, provider_conversation_id, title, imported, provider_updated_at
        )
        SELECT 'claude',
               'bulk-' || n,
               'Bulk ' || n,
               true,
               timestamptz '2026-01-01 00:00:00+00' + (n || ' seconds')::interval
        FROM generate_series(1, $1) AS n
        """,
        wanted,
    )

    state = (
        await http_client.get(
            f"/api/v1/ingest/sync-state?provider=claude&recent={wanted}",
            headers={"Authorization": f"Bearer {device_token}"},
        )
    ).json()

    assert state["count"] == wanted
