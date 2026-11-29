"""`GET /status`: which front answered, which database, how deep the queues are.

The deployment has two stateless MCP fronts over one Postgres, so `/healthz`
("ok") cannot answer the operator's real questions: is this Vercel or the Mac,
are they dialled into the same database, and is anything backed up. Before this
file existed the only depth numbers sat behind the `sync_status` MCP tool and
`subzero://status`, and the queue-depth service call had no consumer at all
(`SyncQueue.pending_count`, zero callers).
"""

from __future__ import annotations

import httpx

from conftest import requires_db
from support.app import MCP_AUTH_TOKEN

pytestmark = requires_db


async def test_status_reports_backend_and_depth(http_client: httpx.AsyncClient, services) -> None:
    """The health question an operator actually asks: which front, how backed up."""
    response = await http_client.get(
        "/status", headers={"Authorization": f"Bearer {MCP_AUTH_TOKEN}"}
    )
    assert response.status_code == 200, response.text
    body = response.json()

    assert body["served_by"], "which process answered"
    assert body["cli_runner"] in {"auto", "local", "off"}
    assert body["backend"]["database"] == "subzero_test", body["backend"]
    for key in ("vault_writes", "reclassification", "dispatch", "review"):
        assert key in body["queues"], key
    assert isinstance(body["counts"]["conversations"], int)


async def test_status_counts_the_real_queue_depth(http_client, services) -> None:
    await services.db.execute(
        """
        INSERT INTO sync_jobs (job_type, object_type, object_id, vault_path,
                               payload, expected_sha256, status)
        VALUES ('write_note', 'note', gen_random_uuid(), '00-Inbox/depth.md',
                '{}'::jsonb, 'deadbeef', 'queued')
        """
    )
    body = (
        await http_client.get("/status", headers={"Authorization": f"Bearer {MCP_AUTH_TOKEN}"})
    ).json()
    assert body["queues"]["vault_writes"]["queued"] >= 1


async def test_status_refuses_an_unauthenticated_caller(http_client: httpx.AsyncClient) -> None:
    response = await http_client.get("/status")
    assert response.status_code == 401


async def test_status_reports_the_worker_heartbeat(http_client, services) -> None:
    """The obsidian-sync freshness check the runbook used to do by hand."""
    response = await http_client.get(
        "/status", headers={"Authorization": f"Bearer {MCP_AUTH_TOKEN}"}
    )
    body = response.json()
    assert "worker" in body
    age = body["worker"]["last_event_age_seconds"]
    assert age is None or isinstance(age, (int, float)), age
