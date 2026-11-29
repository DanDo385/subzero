"""Local history import end to end: parse, store, and re-running adds nothing."""

from __future__ import annotations

import json
from pathlib import Path

from conftest import requires_db
from subzero.importers.local_harness import iter_local_sessions, limitations

pytestmark = requires_db


def _session_file(root: Path) -> Path:
    path = root / "abc123.jsonl"
    path.write_text(
        "\n".join(
            json.dumps(r)
            for r in [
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
                        "content": [{"type": "text", "text": "Run uv run pytest."}],
                    },
                },
            ]
        ),
        encoding="utf-8",
    )
    return path


async def test_local_import_stores_transcript_and_dedupes(services, tmp_path: Path) -> None:
    root = tmp_path / "projects"
    root.mkdir()
    _session_file(root)
    for _ in range(2):
        report = await services.importer.run_conversations(
            iter_local_sessions("claude", root=root),
            provider="claude",
            source_label="test",
            limitations=limitations("claude"),
        )
        assert not report.errors, report.errors
    assert report.conversations_seen == 1
    row = await services.db.fetchrow(
        "SELECT id FROM conversations WHERE provider_conversation_id = 'claude-code:abc123'"
    )
    assert row is not None
    count = await services.db.fetchval(
        "SELECT count(*) FROM messages WHERE conversation_id = $1", row["id"]
    )
    assert count == 2
