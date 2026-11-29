"""Local harness histories parse to text-only conversations."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from subzero.importers.local_harness import (
    iter_local_sessions,
    parse_claude_code_file,
    parse_codex_file,
)


def _write(path: Path, records: list[dict]) -> Path:
    path.write_text("\n".join(json.dumps(r) for r in records), encoding="utf-8")
    return path


def test_claude_code_keeps_prose_drops_machinery(tmp_path: Path) -> None:
    path = _write(
        tmp_path / "s1.jsonl",
        [
            {
                "type": "user",
                "uuid": "u1",
                "timestamp": "2026-11-26T10:00:00Z",
                "message": {"role": "user", "content": "How do I run the tests?"},
            },
            {
                "type": "assistant",
                "uuid": "a1",
                "timestamp": "2026-11-26T10:01:00Z",
                "message": {
                    "role": "assistant",
                    "model": "opus",
                    "content": [
                        {"type": "thinking", "thinking": "check pyproject"},
                        {"type": "text", "text": "Run uv run pytest."},
                        {"type": "tool_use", "name": "Bash", "input": {}},
                    ],
                },
            },
            {
                "type": "user",
                "uuid": "u2",
                "timestamp": "2026-11-26T10:02:00Z",
                "isSidechain": True,
                "message": {"role": "user", "content": "subagent chatter"},
            },
        ],
    )
    conv = parse_claude_code_file(path)
    assert conv is not None
    assert conv.provider == "claude"
    assert [m.role for m in conv.messages] == ["user", "assistant"]
    assert conv.messages[0].content == "How do I run the tests?"
    assert conv.messages[1].content == "Run uv run pytest."
    assert conv.messages[1].provenance == "assistant_generated"
    assert conv.title.startswith("How do I run")
    assert conv.model == "opus"


def test_claude_code_empty_file_is_nothing(tmp_path: Path) -> None:
    path = tmp_path / "empty.jsonl"
    path.write_text('{"type": "user", "message": {"role": "user", "content": []}}\n')
    assert parse_claude_code_file(path) is None


def test_codex_keeps_user_and_assistant_text(tmp_path: Path) -> None:
    path = _write(
        tmp_path / "rollout.jsonl",
        [
            {
                "timestamp": "2026-11-26T10:00:00Z",
                "type": "session_meta",
                "payload": {"session_id": "abc123", "cwd": "/tmp/x"},
            },
            {
                "timestamp": "2026-11-26T10:00:01Z",
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "id": "m1",
                    "role": "developer",
                    "content": [{"type": "input_text", "text": "system prompt"}],
                },
            },
            {
                "timestamp": "2026-11-26T10:00:02Z",
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "id": "m2",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "Fix the bug."}],
                },
            },
            {
                "timestamp": "2026-11-26T10:00:03Z",
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "id": "m3",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "Fixed."}],
                },
            },
        ],
    )
    conv = parse_codex_file(path)
    assert conv is not None
    assert conv.provider == "codex"
    assert conv.provider_conversation_id == "codex-local:abc123"
    assert [m.role for m in conv.messages] == ["user", "assistant"]
    assert conv.messages[0].provider_message_id == "m2"


def test_since_filters_old_sessions(tmp_path: Path) -> None:
    old = tmp_path / "old.jsonl"
    old.write_text(
        '{"type": "user", "uuid": "u1", "timestamp": "2026-11-01T10:00:00Z", '
        '"message": {"role": "user", "content": "Old."}}\n'
    )
    new = tmp_path / "new.jsonl"
    new.write_text(
        '{"type": "user", "uuid": "u2", "timestamp": "2026-11-27T10:00:00Z", '
        '"message": {"role": "user", "content": "New."}}\n'
    )
    got = list(iter_local_sessions("claude", root=tmp_path, since=date(2026, 11, 25)))
    assert [c.messages[0].content for c in got] == ["New."]
