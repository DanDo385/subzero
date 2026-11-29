"""History watchers: turn each harness's own session store into registrations.

Fixtures are written in the shapes verified on this machine (see the module
docstring in subzero/history.py and the coverage matrix), so a reader breakage is
a test failure rather than a silent coverage loss. Nothing here reads the real
home directory: a watcher test must be deterministic and must never send somebody
else's chats anywhere.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from subzero.history import (
    discover,
    read_claude,
    read_codex,
    read_cursor,
    read_grok,
    read_muse,
    read_opencode,
    read_pilike,
)


def test_claude_project_tree_yields_id_cwd_and_turns(tmp_path: Path) -> None:
    project = tmp_path / "-Users-dan-Code-site"
    project.mkdir()
    session = project / "11111111-2222-3333-4444-555555555555.jsonl"
    rows = [
        {
            "type": "user",
            "sessionId": session.stem,
            "uuid": "m1",
            "timestamp": "2026-11-28T10:00:00.000Z",
            "cwd": "/Users/dan/Code/site",
            "gitBranch": "main",
            "version": "2.1.332",
            "message": {"role": "user", "content": [{"type": "text", "text": "fix the nav"}]},
        },
        {
            "type": "assistant",
            "sessionId": session.stem,
            "uuid": "m2",
            "timestamp": "2026-11-28T10:01:00.000Z",
            "cwd": "/Users/dan/Code/site",
            "message": {"role": "assistant", "content": "done"},
        },
        # A sidechain row belongs to a subagent, not this transcript.
        {
            "type": "assistant",
            "isSidechain": True,
            "message": {"role": "assistant", "content": "subagent noise"},
        },
    ]
    session.write_text("\n".join(json.dumps(r) for r in rows) + "\n")

    found = list(read_claude(tmp_path))

    assert len(found) == 1
    item = found[0]
    assert item.harness == "claude-code"
    assert item.session_id == session.stem
    assert item.cwd == "/Users/dan/Code/site"
    assert [m["content"] for m in item.messages] == ["fix the nav", "done"]
    assert item.updated_at == datetime(2026, 11, 28, 10, 1, tzinfo=UTC)


def test_codex_session_meta_names_the_session(tmp_path: Path) -> None:
    day = tmp_path / "2026" / "11" / "28"
    day.mkdir(parents=True)
    path = day / "rollout-2026-11-28T15-13-06-01a223ca.jsonl"
    rows = [
        {
            "type": "session_meta",
            "timestamp": "2026-11-28T15:13:06Z",
            "payload": {
                "session_id": "01a223ca-3da3-7153-af2b-3f4427f4ffe3",
                "cwd": "/Users/dan/Code/subzero",
                "model_provider": "openai",
                "cli_version": "0.159.0",
            },
        },
        # A turn is payload.type=="message"; content is a block list.
        {
            "type": "response_item",
            "timestamp": "2026-11-28T15:14:00Z",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "why is the funnel down"}],
                "id": "u1",
            },
        },
        {
            "type": "response_item",
            "timestamp": "2026-11-28T15:15:00Z",
            "payload": {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "the tunnel was off"}],
                "id": "a1",
            },
        },
    ]
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")

    found = list(read_codex(tmp_path))

    assert len(found) == 1
    assert found[0].session_id == "01a223ca-3da3-7153-af2b-3f4427f4ffe3"
    assert found[0].cwd == "/Users/dan/Code/subzero"
    assert [m["role"] for m in found[0].messages] == ["user", "assistant"]


def test_grok_summary_json_carries_title_and_cwd(tmp_path: Path) -> None:
    encoded = "%2FUsers%2Fdan%2FCode%2Fphone-demo"
    session = tmp_path / encoded / "01a10ddc-23cd-7761-8f04-d6455d6baa7f"
    session.mkdir(parents=True)
    (session / "summary.json").write_text(
        json.dumps(
            {
                "info": {"id": session.name, "cwd": "/Users/dan/Code/phone-demo"},
                "generated_title": "Repro the capture bug",
                "current_model_id": "grok-4",
                "updated_at": "2026-11-28T09:00:00Z",
            }
        )
    )
    # grok puts the role in `type` and the text in a content block list.
    (session / "chat_history.jsonl").write_text(
        json.dumps(
            {
                "type": "user",
                "content": [{"type": "text", "text": "the popup shows nothing"}],
                "id": "c1",
            }
        )
        + "\n"
    )

    found = list(read_grok(tmp_path))

    assert len(found) == 1
    item = found[0]
    assert item.session_id == session.name
    assert item.title == "Repro the capture bug"
    assert item.model == "grok-4"
    # The URL-encoded directory name is the cwd, decoded.
    assert item.cwd == "/Users/dan/Code/phone-demo"
    assert item.messages[0]["content"] == "the popup shows nothing"


def test_pi_and_omp_nested_child_sessions_keep_their_parent(tmp_path: Path) -> None:
    slug = tmp_path / "--Users-dan-Code-subzero--"
    slug.mkdir()
    parent = slug / "2026-11-28T10-00-00-000Z_parent-session-id.jsonl"
    parent.write_text(
        json.dumps({"type": "session", "version": 3, "id": "parent-session-id", "cwd": "/x"})
        + "\n"
        + json.dumps({"type": "message", "role": "user", "content": "start"})
        + "\n"
    )
    # omp writes a subagent transcript inside a directory named after the parent.
    child_dir = slug / parent.stem
    child_dir.mkdir()
    (child_dir / "Worker.jsonl").write_text(
        json.dumps({"type": "session", "version": 3, "id": "child-session-id", "cwd": "/x"})
        + "\n"
        + json.dumps({"type": "message", "role": "assistant", "content": "worked"})
        + "\n"
    )
    # A fork records parentSession as a path.
    fork = slug / "2026-11-28T11-00-00-000Z_forked-id.jsonl"
    fork.write_text(
        json.dumps(
            {
                "type": "session",
                "version": 3,
                "id": "forked-id",
                "cwd": "/x",
                "parentSession": str(parent),
            }
        )
        + "\n"
    )

    found = {item.session_id: item for item in read_pilike(tmp_path, "omp")}

    assert {"parent-session-id", "child-session-id", "forked-id"} <= set(found)
    assert found["child-session-id"].parent_session_id == "parent-session-id"
    assert found["child-session-id"].is_subagent is True
    assert found["forked-id"].parent_session_id == "parent-session-id"
    assert found["forked-id"].is_subagent is False


def test_cursor_subagent_nesting_is_the_only_id_source(tmp_path: Path) -> None:
    transcripts = tmp_path / "Users-dan-Code-subzero" / "agent-transcripts"
    parent = transcripts / "4237a4cd"
    child = parent / "subagents"
    child.mkdir(parents=True)
    (parent / "4237a4cd.jsonl").write_text(
        json.dumps({"role": "user", "message": {"content": [{"type": "text", "text": "go"}]}})
        + "\n"
    )
    (child / "9f8e7d6c.jsonl").write_text(
        json.dumps({"role": "assistant", "message": {"content": [{"type": "text", "text": "did"}]}})
        + "\n"
    )

    found = {item.session_id: item for item in read_cursor(tmp_path)}

    assert set(found) == {"4237a4cd", "9f8e7d6c"}
    assert found["4237a4cd"].is_subagent is False
    # The child's id comes from the file stem, its parent from the grandparent dir.
    assert found["9f8e7d6c"].is_subagent is True
    assert found["9f8e7d6c"].parent_session_id == "4237a4cd"
    assert found["4237a4cd"].messages[0]["content"] == "go"


def test_opencode_database_parent_id(tmp_path: Path) -> None:
    db = tmp_path / "opencode.db"
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE session (id TEXT PRIMARY KEY, parent_id TEXT, title TEXT,
                              directory TEXT, time_created INTEGER, time_updated INTEGER);
        CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT, role TEXT, content TEXT);
        """
    )
    conn.execute(
        "INSERT INTO session VALUES ('s1', NULL, 'Primary', '/x', 1, 2000),"
        "('s2', 's1', 'Subagent', '/x', 2, 3000)"
    )
    conn.execute("INSERT INTO message VALUES ('m1', 's2', 'user', 'work')")
    conn.commit()
    conn.close()

    found = {item.session_id: item for item in read_opencode(db)}

    assert found["s2"].parent_session_id == "s1" and found["s2"].is_subagent
    assert found["s1"].parent_session_id is None
    assert found["s2"].message_count == 1
    assert found["s2"].updated_at is not None


def test_muse_index_carries_lineage(tmp_path: Path) -> None:
    db = tmp_path / "session-index.db"
    conn = sqlite3.connect(db)
    conn.execute(
        """
        CREATE TABLE sessions (session_id TEXT PRIMARY KEY, workspace_root TEXT,
                               title TEXT, model_id TEXT, updated_at_us INTEGER,
                               msp_parent_session_id TEXT, msp_kind TEXT)
        """
    )
    conn.execute(
        "INSERT INTO sessions VALUES ('root1', '/x', 'Muse root', 'muse-spark-1.3', "
        "1795900000000000, NULL, 'root')"
    )
    conn.execute(
        "INSERT INTO sessions VALUES ('child1', '/x', 'Memory child', 'muse-spark-1.3', "
        "1795900100000000, 'root1', 'memory')"
    )
    conn.commit()
    conn.close()

    found = {item.session_id: item for item in read_muse(tmp_path)}

    assert found["child1"].parent_session_id == "root1" and found["child1"].is_subagent
    assert found["root1"].title == "Muse root"
    assert found["root1"].updated_at is not None, "microseconds convert to real timestamps"
    assert found["child1"].updated_at > found["root1"].updated_at, "later us is later time"


def test_missing_directories_yield_nothing(tmp_path: Path) -> None:
    """A machine without a harness installed must not fail the watcher."""
    assert list(read_claude(tmp_path / "absent")) == []
    assert list(read_codex(tmp_path / "absent")) == []
    assert list(read_grok(tmp_path / "absent")) == []
    assert list(read_cursor(tmp_path / "absent")) == []
    assert list(read_pilike(tmp_path / "absent", "pi")) == []
    assert list(read_opencode(tmp_path / "absent.db")) == []
    assert list(read_muse(tmp_path / "absent")) == []


def test_broken_files_are_skipped_not_fatal(tmp_path: Path) -> None:
    project = tmp_path / "-x"
    project.mkdir()
    (project / "bad.jsonl").write_text("{not json\n\n[]\n")
    (project / "good.jsonl").write_text(
        json.dumps(
            {
                "type": "user",
                "uuid": "u1",
                "cwd": "/x",
                "timestamp": "2026-11-28T10:00:00Z",
                "message": {"role": "user", "content": "real"},
            }
        )
        + "\n"
    )

    found = list(read_claude(tmp_path))

    assert [item.session_id for item in found] == ["good"]


def test_discovery_uses_an_env_override_and_a_since_cutoff(tmp_path: Path, monkeypatch) -> None:
    """`discover` finds only harnesses present, and only sessions touched since."""
    root = tmp_path / "claude" / "-x"
    root.mkdir(parents=True)
    old = root / "old-session.jsonl"
    new = root / "new-session.jsonl"
    for path, stamp in ((old, "2020-01-01T00:00:00Z"), (new, "2026-11-28T10:00:00Z")):
        path.write_text(
            json.dumps(
                {
                    "type": "user",
                    "uuid": path.stem,
                    "cwd": "/x",
                    "timestamp": stamp,
                    "message": {"role": "user", "content": f"turn in {path.stem}"},
                }
            )
            + "\n"
        )
    monkeypatch.setenv("SUBZERO_HISTORY_CLAUDE_CODE", str(tmp_path / "claude"))

    everything = list(discover(["claude-code"]))
    assert {item.session_id for item in everything} == {"old-session", "new-session"}

    cutoff = datetime(2026, 1, 1, tzinfo=UTC)
    recent = list(discover(["claude-code"], since=cutoff))
    assert [item.session_id for item in recent] == ["new-session"]

    # A harness directory that does not exist yields nothing, on a machine that
    # may or may not have it installed.
    monkeypatch.setenv("SUBZERO_HISTORY_MUSE", str(tmp_path / "no-muse-here"))
    assert list(discover(["muse"])) == []


def test_payload_shape_is_what_the_register_route_accepts(tmp_path: Path) -> None:
    """A watcher's payload must satisfy the hook endpoint, not a private format."""
    root = tmp_path / "-x"
    root.mkdir()
    (root / "sess-1.jsonl").write_text(
        json.dumps(
            {
                "type": "user",
                "uuid": "m1",
                "cwd": "/Users/dan/Code/site",
                "timestamp": "2026-11-28T10:00:00Z",
                "message": {"role": "user", "content": "hello"},
            }
        )
        + "\n"
    )

    payload = next(read_claude(tmp_path)).payload()

    assert payload["provider"] == "claude-code"
    assert payload["provider_conversation_id"] == "sess-1"
    assert payload["source"] == "watch"
    assert payload["messages"][0] == {
        "role": "user",
        "content": "hello",
        "created_at": "2026-11-28T10:00:00+00:00",
        "provider_message_id": "m1",
    }
    assert payload["cwd"] == "/Users/dan/Code/site"
    assert "mode" not in payload, "empty keys are dropped, not sent as null"
