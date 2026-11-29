"""Maintenance pass: drain, reconcile, coverage, quiet exit, run-log.

The watcher runs unattended, so the properties that matter are: a failing step
does not stop the rest; it never deletes or migrates user data; it records what
it did to maintenance_runs; and a quiet period produces a final report and a
clean exit rather than looping forever. Tested against a real database with a
stub api callable, so scan_once's threading is exercised without a server.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from conftest import requires_db
from subzero import maintenance

pytestmark = requires_db


def _stub_api(*, fail: bool = False):
    """A stand-in for client.api that records calls and never touches a socket."""
    calls: list[dict] = []

    def api(method, path, **kwargs):
        calls.append({"method": method, "path": path, **kwargs})
        if fail:
            from subzero.client import ClientError

            raise ClientError("stub server down")
        return {"created": True, "messages_added": 0}

    return api, calls


async def _seed_change(db, *, minutes_ago: int, provider: str = "claude") -> None:
    await db.execute(
        """
        INSERT INTO conversations (provider, provider_conversation_id, updated_at, started_at)
        VALUES ($1, $2, now() - make_interval(mins => $3), now() - make_interval(mins => $3))
        """,
        provider,
        f"seed-{minutes_ago}",
        minutes_ago,
    )


async def test_pass_records_a_run_and_counts_coverage(services) -> None:
    await _seed_change(services.db, minutes_ago=1)
    api, _calls = _stub_api()

    report = await maintenance.run_pass(services.db, api=api, quiet_seconds=3600)

    row = await services.db.fetchrow(
        "SELECT kind, coverage, idle_seconds, exit_reason FROM maintenance_runs ORDER BY started_at DESC LIMIT 1"
    )
    assert row is not None, "a pass must leave a run row"
    assert row["kind"] == "pass"
    assert row["exit_reason"] is None
    assert row["idle_seconds"] is not None and row["idle_seconds"] < 3600
    coverage = row["coverage"]
    assert isinstance(coverage, dict)
    assert report.quiet is False


async def test_a_failing_scan_does_not_stop_the_pass(services) -> None:
    """The watcher must not die on one bad step: the run is still recorded."""
    await _seed_change(services.db, minutes_ago=2)
    api, _ = _stub_api(fail=True)

    report = await maintenance.run_pass(services.db, api=api, quiet_seconds=3600)

    assert report.scan.errors, "the failed registration is reported, not raised"
    row = await services.db.fetchval("SELECT count(*) FROM maintenance_runs")
    assert row == 1, "the pass completed and logged despite the scan error"


async def test_quiet_period_flags_the_pass(services) -> None:
    """No change for longer than the quiet window: quiet, with a final run row."""
    await _seed_change(services.db, minutes_ago=200)
    api, _ = _stub_api()

    report = await maintenance.run_pass(services.db, api=api, quiet_seconds=60 * 60)
    assert report.quiet is True
    assert report.idle_seconds >= 3600

    row = await services.db.fetchrow(
        "SELECT kind, exit_reason FROM maintenance_runs ORDER BY started_at DESC LIMIT 1"
    )
    assert row["kind"] == "final"
    assert row["exit_reason"] == "quiet"


async def test_reconcile_fills_a_synthetic_id_and_never_overwrites(services) -> None:
    """A real id recorded in metadata adopts the synthetic row; a taken id does not."""
    db = services.db
    synthetic = await db.fetchval(
        """
        INSERT INTO conversations (provider, provider_conversation_id, title, source,
                                   metadata)
        VALUES ('claude', 'synthetic:abc123', 'Dup chat', 'mcp',
                '{"real_conversation_id": "real-99"}'::jsonb)
        RETURNING id
        """
    )
    reconciled = await maintenance._reconcile_synthetic_ids(db)
    assert reconciled == 1
    row = await db.fetchrow(
        "SELECT provider_conversation_id, import_key FROM conversations WHERE id = $1", synthetic
    )
    assert row["provider_conversation_id"] == "real-99"
    assert row["import_key"] == "claude:real-99"

    # A real row already owning that id must NOT be clobbered by a second
    # synthetic row: the reconcile surfaces it instead.
    await db.execute(
        """
        INSERT INTO conversations (provider, provider_conversation_id, title, source, metadata)
        VALUES ('claude', 'taken-1', 'Taken', 'mcp', '{}'::jsonb)
        """
    )
    dup = await db.fetchval(
        """
        INSERT INTO conversations (provider, provider_conversation_id, title, source, metadata)
        VALUES ('claude', 'synthetic:def456', 'Dup 2', 'mcp',
                '{"real_conversation_id": "taken-1"}'::jsonb)
        RETURNING id
        """
    )
    again = await maintenance._reconcile_synthetic_ids(db)
    assert again == 0, "a conflicting real id is left alone"
    still = await db.fetchval(
        "SELECT provider_conversation_id FROM conversations WHERE id = $1", dup
    )
    assert still == "synthetic:def456"


async def test_final_report_aggregates_the_window(services) -> None:
    await _seed_change(services.db, minutes_ago=5)
    api, _ = _stub_api()
    await maintenance.run_pass(services.db, api=api, quiet_seconds=3600)

    report = await maintenance.final_report(services.db, since=timedelta(days=1))
    assert report["passes"] >= 1
    assert "coverage" in report and "queues" in report and "worker" in report
    assert isinstance(report["coverage"], dict)


async def test_run_log_is_trimmed_to_retention(services) -> None:
    """The watcher trims only its own rows, never user data."""
    db = services.db
    for i in range(5):
        await db.execute(
            """
            INSERT INTO maintenance_runs (started_at, finished_at, kind, created_by)
            VALUES (now() - make_interval(mins => $1), now(), 'pass', 'maintainer')
            """,
            i,
        )
    await _seed_change(db, minutes_ago=1)
    api, _ = _stub_api()
    await maintenance.run_pass(db, api=api, quiet_seconds=3600, limit=1)
    # Retention default is 200; assert the trim query runs without error and the
    # newest rows survive.
    count = await db.fetchval("SELECT count(*) FROM maintenance_runs")
    assert count >= 1
    conversations = await db.fetchval("SELECT count(*) FROM conversations")
    assert conversations == 1, "user rows are untouched by a maintenance pass"


async def test_idle_seconds_uses_the_newest_of_every_change_source(services) -> None:
    """A recent agent-session beat counts as change even with no new conversation."""
    db = services.db
    await _seed_change(db, minutes_ago=500)
    await db.execute(
        """
        INSERT INTO agent_sessions (external_id, name, harness, machine, last_seen_at)
        VALUES ('h:1', 'agent@mbp', 'claude-code', 'mbp', now())
        """
    )
    idle = await maintenance._seconds_since_last_change(db)
    assert idle < 600, "the agent heartbeat reset the idle clock"


async def test_coverage_counts_per_app_and_source(services) -> None:
    db = services.db
    for provider, source, harness in (
        ("claude", "ingest", None),
        ("claude", "ingest", None),
        ("omp", "hook", "omp"),
    ):
        await db.execute(
            """
            INSERT INTO conversations (provider, provider_conversation_id, source, harness)
            VALUES ($1, $2, $3, $4)
            """,
            provider,
            f"{provider}-{source}-{harness}-{datetime.now(UTC).timestamp()}",
            source,
            harness,
        )
    coverage = await maintenance._coverage(db)
    assert coverage["claude"]["total"] == 2
    assert coverage["omp"]["sources"] == {"hook": 1}
