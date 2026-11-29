"""Local harness histories: Claude Code sessions and Codex rollouts on this machine.

Provider exports cover chats in the apps. Coding sessions never had an
export button: their transcripts live as JSONL under ~/.claude/projects and
~/.codex/sessions. This parses those files into NormalizedConversation rows
so the normal import pipeline (sensitivity screening, summaries,
classification, dedup by provider id) treats them like any other source.

Deliberately text-only: user and assistant prose travel; tool calls and
their outputs, thinking blocks, subagent sidechains and system/developer
prompts do not. Those carry secrets and bulk, and the checkpoint summaries
already record what the session concluded.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import date, datetime
from pathlib import Path

from subzero.importers.base import (
    NormalizedConversation,
    NormalizedMessage,
    parse_timestamp,
    provenance_for,
)
from subzero.logging_setup import get_logger
from subzero.util import truncate_for_budget

logger = get_logger(__name__)

#: Roles that are prompts or harness chatter, not the conversation.
_SKIP_ROLES = frozenset({"system", "developer"})

_TEXT_BUDGET = 8000


def _text_blocks(content: object) -> str:
    """Plain prose out of a content-blocks list. Tool JSON stays out."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if not isinstance(block, dict) or not isinstance(block.get("text"), str):
            continue
        if block.get("type") in ("text", "input_text", "output_text"):
            parts.append(block["text"])
    return "\n\n".join(p for p in parts if p.strip())


def _first_user_text(messages: list[NormalizedMessage]) -> str:
    for message in messages:
        if message.role == "user" and message.content.strip():
            return message.content.strip()
    return ""


def _title_for(messages: list[NormalizedMessage], fallback: str) -> str:
    first = _first_user_text(messages)
    if first:
        one_line = " ".join(first.split())
        return truncate_for_budget(one_line, 80)
    return fallback


def parse_claude_code_file(path: Path) -> NormalizedConversation | None:
    """One ~/.claude/projects session file. None when it holds no prose."""
    session_id = path.stem
    messages: list[NormalizedMessage] = []
    model: str | None = None
    started_at: datetime | None = None
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict) or record.get("isSidechain"):
            continue
        kind = record.get("type")
        message = record.get("message")
        if kind not in ("user", "assistant") or not isinstance(message, dict):
            continue
        role = "assistant" if kind == "assistant" else "user"
        text = _text_blocks(message.get("content")).strip()
        if not text:
            continue
        created = parse_timestamp(record.get("timestamp"))
        if started_at is None:
            started_at = created
        model = model or (message.get("model") if isinstance(message.get("model"), str) else None)
        message_id = record.get("uuid")
        messages.append(
            NormalizedMessage(
                role=role,
                content=text[:_TEXT_BUDGET],
                provenance=provenance_for(role),
                created_at=created,
                provider_message_id=str(message_id) if message_id else None,
            )
        )
    if not messages:
        return None
    return NormalizedConversation(
        provider="claude",
        provider_conversation_id=f"claude-code:{session_id}",
        title=_title_for(messages, f"coding session {session_id[:8]}"),
        created_at=started_at,
        updated_at=None,
        model=model,
        messages=messages,
        metadata={"source": "claude-code-local"},
    )


def parse_codex_file(path: Path) -> NormalizedConversation | None:
    """One ~/.codex/sessions rollout file. None when it holds no prose."""
    session_id: str | None = None
    cwd: str | None = None
    messages: list[NormalizedMessage] = []
    model: str | None = None
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        if record.get("type") == "session_meta" and isinstance(record.get("payload"), dict):
            payload = record["payload"]
            session_id = session_id or payload.get("session_id") or payload.get("id")
            cwd = cwd or (payload.get("cwd") if isinstance(payload.get("cwd"), str) else None)
            continue
        if record.get("type") != "response_item" or not isinstance(record.get("payload"), dict):
            continue
        payload = record["payload"]
        if payload.get("type") != "message":
            continue
        role = str(payload.get("role") or "").lower()
        if role in _SKIP_ROLES:
            continue
        role = "assistant" if role != "user" else "user"
        text = _text_blocks(payload.get("content")).strip()
        if not text:
            continue
        message_id = payload.get("id")
        messages.append(
            NormalizedMessage(
                role=role,
                content=text[:_TEXT_BUDGET],
                provenance=provenance_for(role),
                created_at=parse_timestamp(record.get("timestamp")),
                provider_message_id=str(message_id) if message_id else None,
            )
        )
    if not messages:
        return None
    if session_id is None:
        session_id = path.stem
    return NormalizedConversation(
        provider="codex",
        provider_conversation_id=f"codex-local:{session_id}",
        title=_title_for(messages, f"coding session {str(session_id)[:8]}"),
        created_at=messages[0].created_at,
        updated_at=None,
        model=model,
        messages=messages,
        metadata={"source": "codex-local", **({"cwd": cwd} if cwd else {})},
    )


_PARSERS = {"claude": parse_claude_code_file, "codex": parse_codex_file}

_DEFAULT_ROOTS = {
    "claude": Path.home() / ".claude" / "projects",
    "codex": Path.home() / ".codex" / "sessions",
}


def limitations(provider: str) -> list[str]:
    return [
        "Local harness histories carry prose only: user and assistant text. "
        "Tool calls and their outputs, thinking blocks, subagent sidechains "
        "and system prompts are skipped, so commands that ran and files they "
        "read are not in the transcript. Checkpoint summaries still record "
        "what each session concluded.",
        f"provider_conversation_id is prefixed ({provider}-local:) so a local "
        "session can never collide with a platform export of the same chat.",
    ]


def iter_local_sessions(
    provider: str,
    *,
    root: Path | None = None,
    since: date | None = None,
) -> Iterator[NormalizedConversation]:
    """Yield parsed sessions, oldest first. Skips files with no prose and,
    when ``since`` is given, sessions that started before it."""
    parser = _PARSERS[provider]
    base = root or _DEFAULT_ROOTS[provider]
    files = sorted(base.rglob("*.jsonl"), key=lambda p: p.stat().st_mtime)
    for path in files:
        try:
            conversation = parser(path)
        except Exception:
            logger.warning("local-history: unreadable file skipped", extra={"path": str(path)})
            continue
        if conversation is None:
            continue
        if (
            since is not None
            and conversation.created_at is not None
            and conversation.created_at.date() < since
        ):
            continue
        yield conversation
