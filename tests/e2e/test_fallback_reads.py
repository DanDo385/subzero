"""Fallback reads are authoritative: one database, stamped, idempotent writes.

The retrieved plan assumed the fallback could not answer current reads because
the only database was on the Mac. That is not the deployed architecture (both
fronts are stateless over one Supabase Postgres, see
docs/diagnostics/STATE-2026-11-28.md §1 and §5), so a Vercel read is
authoritative and a Vercel write lands in the canonical store inline. What the
deployment genuinely lacked was a way to *say* that: an as-of stamp on the read
package, and exactly-once behaviour when a client retries a write through the
fallback. This file pins both.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime

from conftest import requires_db

pytestmark = requires_db


async def test_bootstrap_carries_an_as_of_stamp(mcp_client) -> None:
    """Reads are current because the DB is shared; say when they were read."""
    before = datetime.now(UTC)
    result = await mcp_client.call_tool("context_bootstrap", {"user_message": "freshness probe"})
    assert not result.is_error, result.content
    package = result.structured_content
    assert "generated_at" in package, sorted(package)
    stamped = datetime.fromisoformat(str(package["generated_at"]))
    assert stamped.tzinfo is not None, stamped
    assert stamped >= before, (stamped, before)


async def test_a_retried_fallback_write_lands_once(mcp_client, services) -> None:
    """Idempotency is the fallback's durability story, not a queue.

    A client that times out against the fallback retries the same call; the
    deterministic keys (provider, provider_conversation_id) and content hashes
    must collapse the retry into one row.
    """
    external = f"smoke-{int(time.time() * 1000)}"
    args = {
        "provider": "system",
        "provider_conversation_id": external,
        "title": "retry probe",
        "summary": "The same summary text goes in twice.",
        "decisions": [{"statement": "One decision, retried."}],
        "facts": [{"content": "One memory, retried."}],
    }
    first = await mcp_client.call_tool("session_checkpoint", args)
    assert not first.is_error, first.content
    second = await mcp_client.call_tool("session_checkpoint", args)
    assert not second.is_error, second.content

    assert (
        first.structured_content["conversation_id"] == second.structured_content["conversation_id"]
    )
    rows = await services.db.fetch(
        """
        SELECT id FROM conversations
        WHERE provider = 'system' AND provider_conversation_id = $1
        """,
        external,
    )
    assert len(rows) == 1, f"retry created {len(rows)} conversations"
    conversation_id = rows[0]["id"]

    memories = await services.db.fetch(
        """
        SELECT id FROM memories
        WHERE source_conversation_id = $1 AND content = 'One memory, retried.'
        """,
        conversation_id,
    )
    assert len(memories) == 1, f"retry duplicated memories: {len(memories)}"
    decisions = await services.db.fetch(
        """
        SELECT id FROM decisions
        WHERE source_conversation_id = $1 AND statement = 'One decision, retried.'
        """,
        conversation_id,
    )
    assert len(decisions) == 1, f"retry duplicated decisions: {len(decisions)}"


async def test_two_fronts_read_the_same_database(live_server, services) -> None:
    """No replica, no staleness window: both fronts dial the same DSN.

    Stands in for Vercel and the Mac: one app over the shared settings proves
    the shared-store claim without touching production.
    """
    row = await services.db.fetchrow("SELECT current_database() AS db")
    assert row["db"] == "subzero_test"
    from urllib.parse import urlsplit

    dsn = urlsplit(live_server.database_url.get_secret_value())
    assert dsn.path.lstrip("/") == row["db"]
