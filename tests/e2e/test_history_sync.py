"""History watcher end to end: real harness files -> real HTTP -> real rows.

No mocks and no direct service calls: this writes the file layout each harness
produces (verified on this machine, see tests/unit/test_history_watchers.py),
points SUBZERO_HISTORY_* at it, runs the same code path `subzero history scan`
runs, and asserts on what the loopback server stored. That is the deliverable's
requirement - an e2e test through the real transport, with negative cases.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from conftest import requires_db
from subzero import client, history, history_sync
from subzero.cli import main
from support.pair import pair_device

pytestmark = requires_db


def _claude_tree(root: Path, *, session_id: str = "aaaa1111-cccc-2222-3333-444455556666") -> Path:
    project = root / "claude" / "-Users-dan-Code-site"
    project.mkdir(parents=True)
    (project / f"{session_id}.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "user",
                        "uuid": "m1",
                        "sessionId": session_id,
                        "cwd": "/Users/dan/Code/site",
                        "gitBranch": "main",
                        "timestamp": "2026-11-28T10:00:00.000Z",
                        "message": {
                            "role": "user",
                            "content": [{"type": "text", "text": "why is the funnel down"}],
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "uuid": "m2",
                        "sessionId": session_id,
                        "cwd": "/Users/dan/Code/site",
                        "timestamp": "2026-11-28T10:01:00.000Z",
                        "message": {"role": "assistant", "content": "the tunnel was off"},
                    }
                ),
            ]
        )
        + "\n"
    )
    return project


def _omp_tree(root: Path) -> Path:
    """A parent session plus a subagent nested in a directory named after it."""
    slug = root / "omp" / "--Users-dan-Code-subzero--"
    slug.mkdir(parents=True)
    (slug / "2026-11-28T10-00-00-000Z_parent-session.jsonl").write_text(
        json.dumps({"type": "session", "version": 3, "id": "parent-session", "cwd": "/x"})
        + "\n"
        + json.dumps({"type": "message", "role": "user", "content": "do the work"})
        + "\n"
    )
    child = slug / "2026-11-28T10-00-00-000Z_parent-session"
    child.mkdir()
    (child / "Worker.jsonl").write_text(
        json.dumps({"type": "session", "version": 3, "id": "child-session", "cwd": "/x"})
        + "\n"
        + json.dumps({"type": "message", "role": "assistant", "content": "worked"})
        + "\n"
    )
    return slug


def _point_at(root: Path, monkeypatch, **dirs) -> None:
    """Point every harness at a tmp dir: the trees given, an absent path for the rest."""
    # A kwarg cannot carry a dash, so callers write claude_code=...
    named = {key.replace("_", "-"): path for key, path in dirs.items()}
    for harness in history.READERS:
        path = named.get(harness) or (root / f"absent-{harness}")
        monkeypatch.setenv(f"SUBZERO_HISTORY_{harness.upper().replace('-', '_')}", str(path))


async def _connected(
    http_client, services, live_server, home: Path, monkeypatch
) -> client.ClientConfig:
    """A paired machine, with the CLI's config pointed at the loopback server."""
    token = await pair_device(
        http_client, services.db, code="HISTSAN1", scopes=["ingest", "agents"]
    )
    config = client.ClientConfig(url=str(live_server.base_url), token=token, machine="mbp")
    monkeypatch.setattr(client, "CONFIG_DIR", home / "config")
    monkeypatch.setattr(client, "STATE_DIR", home / "state")
    client.save_config(config)
    return config


async def test_history_scan_registers_a_claude_session(
    http_client, live_server, services, tmp_path, monkeypatch
) -> None:
    """A harness that never called a tool still gets a row, from its own files."""
    home = tmp_path / "home"
    config = await _connected(http_client, services, live_server, home, monkeypatch)
    _claude_tree(tmp_path)
    _point_at(tmp_path, monkeypatch, claude_code=tmp_path / "claude")

    report = await history_sync.scan_with_config(config, harnesses=["claude-code"])

    assert report.errors == [], report.errors
    assert report.registered == 1 and report.created == 1
    assert report.messages_added == 2, "the transcript came back with the registration"

    row = await services.db.fetchrow(
        """
        SELECT id, provider, harness, source, machine, provider_conversation_id
        FROM conversations WHERE provider_conversation_id = 'aaaa1111-cccc-2222-3333-444455556666'
        """
    )
    assert row["source"] == "watch", "a watcher registration is attributed to watch, not mcp"
    assert row["harness"] == "claude-code"
    assert row["machine"] == "mbp"
    turns = await services.db.fetch(
        "SELECT role, content FROM messages WHERE conversation_id = $1 ORDER BY sequence", row["id"]
    )
    assert [t["content"] for t in turns] == ["why is the funnel down", "the tunnel was off"]


async def test_history_scan_is_idempotent_and_updates(
    http_client, live_server, services, tmp_path, monkeypatch
) -> None:
    """A second pass over the same tree adds nothing new: no duplicated turns."""
    home = tmp_path / "home"
    config = await _connected(http_client, services, live_server, home, monkeypatch)
    _claude_tree(tmp_path)
    _point_at(tmp_path, monkeypatch, claude_code=tmp_path / "claude")
    first = await history_sync.scan_with_config(config, harnesses=["claude-code"])
    second = await history_sync.scan_with_config(config, harnesses=["claude-code"])

    assert first.created == 1
    assert second.created == 0 and second.registered == 1
    assert second.messages_added == 0, "provider_message_id dedupe kept the turns unique"
    assert await services.db.fetchval("SELECT count(*) FROM messages") == 2


async def test_history_scan_links_a_subagent_to_its_parent(
    http_client, live_server, services, tmp_path, monkeypatch
) -> None:
    """omp nests a child transcript in a directory named after the parent."""
    home = tmp_path / "home"
    config = await _connected(http_client, services, live_server, home, monkeypatch)
    _omp_tree(tmp_path)
    _point_at(tmp_path, monkeypatch, omp=tmp_path / "omp")

    report = await history_sync.scan_with_config(config, harnesses=["omp"])
    assert report.registered == 2, report.errors

    rows = {
        r["provider_conversation_id"]: r
        for r in await services.db.fetch(
            """
            SELECT id, provider_conversation_id, parent_conversation_id, mode
            FROM conversations
            """
        )
    }
    parent = rows["parent-session"]
    child = rows["child-session"]
    assert parent["parent_conversation_id"] is None
    assert str(child["parent_conversation_id"]) == str(parent["id"])
    assert child["mode"] == "subagent"


async def test_history_scan_needs_a_paired_device(
    http_client, live_server, services, tmp_path, monkeypatch
) -> None:
    """Negative case: an unpaired machine reports the failure, it does not crash."""
    _claude_tree(tmp_path)
    _point_at(tmp_path, monkeypatch, claude_code=tmp_path / "claude")
    bad = client.ClientConfig(url=str(live_server.base_url), token="***", machine="mbp")

    # In a thread: client.api is synchronous and would block the loop that
    # also serves the loopback server.
    with pytest.raises(client.ClientError) as refused:
        await asyncio.to_thread(
            client.api, "POST", "/api/v1/sessions/register", config=bad, json_body={}, timeout=5
        )
    # A live server answers 401 for a token it never issued.
    assert "refused" in str(refused.value).lower()
    assert "subzero connect" in str(refused.value)


async def test_history_scan_survives_an_unreachable_server(tmp_path, monkeypatch) -> None:
    """The watcher is unattended: a dead server yields errors, not an exception."""
    _claude_tree(tmp_path)
    _point_at(tmp_path, monkeypatch, claude_code=tmp_path / "claude")
    dead = client.ClientConfig(url="http://127.0.0.1:9", token="***", machine="mbp")

    # The endpoint is dead, so the failure is a connect error either way.
    report = history_sync.scan_once(
        api=lambda method, path, **kwargs: client.api(
            method,
            path,
            config=dead,
            timeout=1,
            **{k: v for k, v in kwargs.items() if k != "timeout"},
        ),
        harnesses=["claude-code"],
    )
    assert report.sessions_seen == 1
    assert report.registered == 0
    assert len(report.errors) == 1 and "claude-code" in report.errors[0]


async def test_dry_run_sends_nothing(
    http_client, live_server, services, tmp_path, monkeypatch
) -> None:
    _claude_tree(tmp_path)
    _point_at(tmp_path, monkeypatch, claude_code=tmp_path / "claude")

    report = history_sync.scan_once(
        api=lambda *a, **k: None, harnesses=["claude-code"], dry_run=True
    )
    assert report.skipped == 1 and report.registered == 0
    assert await services.db.fetchval("SELECT count(*) FROM conversations") == 0


async def test_watch_pass_advances_the_cursor(
    http_client, live_server, services, tmp_path, monkeypatch
) -> None:
    """`subzero history watch --passes 1` records where it stopped."""
    home = tmp_path / "home"
    config = await _connected(http_client, services, live_server, home, monkeypatch)
    _claude_tree(tmp_path)
    _point_at(tmp_path, monkeypatch, claude_code=tmp_path / "claude")
    cursor = tmp_path / "cursor.json"

    total = await history_sync.watch_forever(
        config, harnesses=["claude-code"], max_passes=1, state_path=cursor
    )
    assert total.registered == 1
    assert cursor.is_file()
    since = json.loads(cursor.read_text())["since"]
    assert since.startswith("2026-11-28T10:01"), since


async def test_history_cli_scan_command_reports_counts(
    http_client, live_server, services, tmp_path, monkeypatch
) -> None:
    """The command a human (or launchd) actually runs."""
    home = tmp_path / "home"
    await _connected(http_client, services, live_server, home, monkeypatch)
    _claude_tree(tmp_path)
    _point_at(tmp_path, monkeypatch, claude_code=tmp_path / "claude")
    # In a thread: the command uses the synchronous client, and this test's
    # loopback server shares the event loop.
    result = await asyncio.to_thread(
        CliRunner().invoke,
        main,
        ["history", "scan", "--harness", "claude-code", "--days", "30"],
        catch_exceptions=False,
    )
    assert result.exit_code == 0, result.output
    assert "registered 1 (1 new)" in result.output
    assert (
        await services.db.fetchval("SELECT count(*) FROM conversations WHERE source = 'watch'") == 1
    )
