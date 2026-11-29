"""Harness history watchers: register and backfill sessions with no model.

A hook only fires on a machine where it was installed, and only from the moment
it was installed. The history directories each harness already writes are the
durable record: every harness on this machine stores sessions as files or SQLite
rows with its own id, cwd, title and timestamp. Watching those directories turns
"the app created a session" into a Subzero row even when no hook ran, and it
backfills the transcript the hook could not carry.

Formats were read off this machine, not guessed (see the coverage matrix in
docs/diagnostics):

  claude      ~/.claude/projects/<cwd-slug>/<session>.jsonl        rows carry sessionId, cwd
  codex       ~/.codex/sessions/YYYY/MM/DD/rollout-*-<uuid>.jsonl  line 1 session_meta
  grok        ~/.grok/sessions/<url-encoded-cwd>/<uuid>/summary.json + chat_history.jsonl
  pi / omp    ~/.{pi/omp}/agent/sessions/<cwd-slug>/<ts>_<uuid>.jsonl  header line, parentSession
  cursor      ~/.cursor/projects/<slug>/agent-transcripts/<uuid>/<uuid>.jsonl (+ subagents/)
  opencode    ~/.local/share/opencode/opencode.db  table session (parent_id) + message parts
  muse        ~/.local/share/muse/session-index.db  table sessions (msp_parent_session_id)

Each reader yields `Discovered`; nothing here writes to Subzero, so the format
logic is testable without a server, and the CLI/worker decides what to send.
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote

#: How many messages one watch run sends per session. A long chat is backfilled
#: in order across runs rather than in one request that can time out.
MESSAGES_PER_PASS = 200


@dataclass
class Discovered:
    """One session a harness wrote, with everything a registration needs."""

    harness: str
    session_id: str
    path: str
    cwd: str | None = None
    title: str | None = None
    model: str | None = None
    updated_at: datetime | None = None
    parent_session_id: str | None = None
    is_subagent: bool = False
    messages: list[dict[str, Any]] = field(default_factory=list)
    message_count: int = 0

    def payload(self, *, source: str = "watch") -> dict[str, Any]:
        """The body for POST /api/v1/sessions/register (+ a messages batch)."""
        body: dict[str, Any] = {
            "provider": self.harness,
            "harness": self.harness,
            "provider_conversation_id": self.session_id,
            "mode": "subagent" if self.is_subagent else None,
            "source": source,
            "title": self.title,
            "model": self.model,
            "cwd": self.cwd,
        }
        if self.parent_session_id:
            body["parent_ref"] = self.parent_session_id
        if self.messages:
            body["messages"] = self.messages
        return {k: v for k, v in body.items() if v not in (None, "", [])}


def _home(value: str) -> Path:
    return Path(value).expanduser()


def _ts(value: Any) -> datetime | None:
    """Parse whatever timestamp shape a harness writes."""
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, (int, float)):
        seconds = value / 1000 if value > 1e11 else value
        try:
            return datetime.fromtimestamp(seconds, UTC)
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _obj(value: Any) -> dict[str, Any]:
    """A dict to read from, whatever a vendor wrote in its place."""
    return value if isinstance(value, dict) else {}


def _message(
    role: str, content: Any, *, created: Any = None, mid: Any = None
) -> dict[str, Any] | None:
    """A message in ingest shape, or None when there is nothing to store."""
    if isinstance(content, list):
        # Block lists: claude/cursor use {"type":"text"}, codex uses
        # {"type":"input_text"|"output_text"}. Join the text-bearing ones.
        parts = [
            str(b.get("text", ""))
            for b in content
            if isinstance(b, dict)
            and b.get("type") in ("text", "input_text", "output_text", None)
            and b.get("text")
        ]
        content = "\n".join(parts)
    text = str(content or "").replace("\x00", "").strip()
    if not text or role not in ("user", "assistant", "system", "tool"):
        return None
    stamp = _ts(created)
    return {
        "role": role,
        "content": text[:20000],
        "created_at": stamp.isoformat() if stamp else None,
        "provider_message_id": str(mid) if mid else None,
    }


def _rows(path: Path, limit: int = 4000) -> Iterator[dict[str, Any]]:
    try:
        with path.open(encoding="utf-8", errors="replace") as handle:
            for index, line in enumerate(handle):
                if index >= limit:
                    return
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict):
                    yield row
    except OSError:
        return


# --------------------------------------------------------------------- claude


def read_claude(root: Path) -> Iterator[Discovered]:
    """~/.claude/projects/<cwd-slug>/<session>.jsonl (plus subagents/)."""
    if not root.is_dir():
        return
    for path in sorted(root.glob("*/*.jsonl")):
        session_id = path.stem
        header: dict[str, Any] = {}
        messages: list[dict[str, Any]] = []
        title: str | None = None
        updated: datetime | None = None
        for row in _rows(path):
            updated = _ts(row.get("timestamp")) or updated
            if row.get("type") == "ai-title" and isinstance(row.get("title"), str):
                title = row["title"]
            if not header.get("cwd") and row.get("cwd"):
                header = {
                    "cwd": row.get("cwd"),
                    "gitBranch": row.get("gitBranch"),
                    "version": row.get("version"),
                }
            if row.get("isSidechain"):
                continue
            entry = row.get("message")
            if isinstance(entry, dict):
                item = _message(
                    str(entry.get("role") or ""),
                    entry.get("content"),
                    created=row.get("timestamp"),
                    mid=row.get("uuid"),
                )
                if item:
                    messages.append(item)
        if not messages and not title:
            continue
        yield Discovered(
            harness="claude-code",
            session_id=session_id,
            path=str(path),
            cwd=str(header.get("cwd") or ""),
            title=title,
            model=str(header.get("model") or "") or None,
            updated_at=updated or _mtime(path),
            messages=messages[-MESSAGES_PER_PASS:],
            message_count=len(messages),
        )


# ---------------------------------------------------------------------- codex


def read_codex(root: Path) -> Iterator[Discovered]:
    """~/.codex/sessions/YYYY/MM/DD/rollout-<iso>-<uuid>.jsonl."""
    if not root.is_dir():
        return
    for path in sorted(root.glob("*/*/*/rollout-*.jsonl")):
        meta: dict[str, Any] = {}
        messages: list[dict[str, Any]] = []
        updated: datetime | None = None
        session_id = ""
        for row in _rows(path):
            payload = _obj(row.get("payload")) or row
            if row.get("type") == "session_meta":
                meta = payload
                session_id = str(payload.get("session_id") or payload.get("id") or "")
            updated = _ts(row.get("timestamp") or payload.get("timestamp")) or updated
            # A turn is payload.type=="message" with a role; `response_item`/
            # `event_msg` on the envelope is only the transport framing.
            if payload.get("type") != "message":
                continue
            role = payload.get("role")
            if role in ("user", "assistant"):
                item = _message(
                    role,
                    payload.get("content"),
                    created=row.get("timestamp"),
                    mid=payload.get("id"),
                )
                if item:
                    messages.append(item)
        session_id = session_id or path.stem.rsplit("-", 1)[-1]
        if not messages:
            continue
        yield Discovered(
            harness="codex-cli",
            session_id=session_id,
            path=str(path),
            cwd=str(meta.get("cwd") or ""),
            title=None,
            model=str(meta.get("model_provider") or "") or None,
            updated_at=updated or _mtime(path),
            messages=messages[-MESSAGES_PER_PASS:],
            message_count=len(messages),
        )


# ----------------------------------------------------------------------- grok


def read_grok(root: Path) -> Iterator[Discovered]:
    """~/.grok/sessions/<url-encoded-cwd>/<uuid>/summary.json + chat_history.jsonl."""
    if not root.is_dir():
        return
    for summary in sorted(root.glob("*/*/summary.json")):
        try:
            data = json.loads(summary.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            continue
        info = data.get("info") if isinstance(data.get("info"), dict) else {}
        session_id = str(info.get("id") or data.get("id") or summary.parent.name)
        messages: list[dict[str, Any]] = []
        chat_history = summary.parent / "chat_history.jsonl"
        for row in _rows(chat_history):
            # grok puts the role in `type` (system/user/assistant) and the text
            # in `content`, which is a block list for user turns.
            role = row.get("role") or row.get("type")
            if role in ("user", "assistant"):
                item = _message(
                    str(role), row.get("content"), created=row.get("created_at"), mid=row.get("id")
                )
                if item:
                    messages.append(item)
        yield Discovered(
            harness="grok",
            session_id=session_id,
            path=str(summary.parent),
            cwd=unquote(str(summary.parent.parent.name)) or None,
            title=str(data.get("generated_title") or "") or None,
            model=str(data.get("current_model_id") or "") or None,
            updated_at=_ts(data.get("updated_at")) or _mtime(summary),
            parent_session_id=str(info.get("parent_session_id") or "") or None,
            messages=messages[-MESSAGES_PER_PASS:],
            message_count=len(messages),
        )


# --------------------------------------------------------------- pi and omp
# Both persist the same header-plus-entries JSONL tree (omp is pi's successor:
# `~/.omp/agent/sessions`, `~/.pi/agent/sessions`).


def read_pilike(root: Path, harness: str) -> Iterator[Discovered]:
    """<cwd-slug>/<timestamp>_<session>.jsonl, plus nested child sessions.

    omp writes a subagent's transcript inside a directory named after the parent
    session (`<slug>/<ts>_<parent>/<Name>.jsonl`), which is where the lineage
    comes from; a `parentSession` header field (fork/clone) is the second source.
    """
    if not root.is_dir():
        return
    paths = sorted(root.glob("*/*.jsonl"))
    paths += sorted(root.glob("*/*/*.jsonl"))
    for path in paths:
        # omp nests a subagent transcript in a directory named after the parent
        # session file (<root>/<slug>/<ts>_<parent>/<Name>.jsonl), so the parent
        # id is the last "_"-separated token of that directory name, exactly as
        # for a primary session's own filename. Two path parts is a primary.
        nested_parent = (
            path.parent.name.split("_")[-1] if len(path.relative_to(root).parts) == 3 else None
        )
        header: dict[str, Any] = {}
        messages: list[dict[str, Any]] = []
        updated: datetime | None = None
        for row in _rows(path):
            updated = _ts(row.get("timestamp")) or updated
            if row.get("type") == "session":
                header = row
                continue
            if row.get("type") in ("message", "chat"):
                role = row.get("role") or (row.get("message") or {}).get("role")
                item = _message(
                    str(role or ""),
                    row.get("content") or (row.get("message") or {}).get("content"),
                    created=row.get("timestamp"),
                    mid=row.get("id") or row.get("uuid"),
                )
                if item:
                    messages.append(item)
        session_id = str(header.get("id") or path.stem.split("_")[-1])
        if not session_id:
            continue
        parent = header.get("parentSession")
        yield Discovered(
            harness=harness,
            session_id=session_id,
            path=str(path),
            cwd=str(header.get("cwd") or ""),
            title=None,
            model=None,
            updated_at=updated or _mtime(path),
            # parentSession is a path; the id is its file stem after the '_'.
            parent_session_id=(
                str(parent).removesuffix(".jsonl").split("_")[-1] if parent else None
            )
            or nested_parent,
            is_subagent=bool(nested_parent and not parent),
            messages=messages[-MESSAGES_PER_PASS:],
            message_count=len(messages),
        )


# ------------------------------------------------------------------- cursor


def read_cursor(root: Path) -> Iterator[Discovered]:
    """~/.cursor/projects/<slug>/agent-transcripts/<id>/<id>.jsonl.

    A child session is nested one directory deeper
    (agent-transcripts/<parent>/subagents/<child>.jsonl), so the lineage and the
    "this is a subagent" fact both come from the path: Cursor writes no session
    id inside the rows at all.
    """
    if not root.is_dir():
        return
    paths = sorted(root.glob("*/agent-transcripts/*/*.jsonl"))
    paths += sorted(root.glob("*/agent-transcripts/*/subagents/*.jsonl"))
    for path in paths:
        is_subagent = path.parent.name == "subagents"
        # A child lives at agent-transcripts/<parent>/subagents/<child>.jsonl, so
        # the name that identifies the session is one level deeper than usual.
        conversation = path.stem if is_subagent else path.parent.name
        messages: list[dict[str, Any]] = []
        for row in _rows(path):
            item = _message(str(row.get("role") or ""), (row.get("message") or {}).get("content"))
            if item:
                messages.append(item)
        meta = path.parent / "meta.json"
        title = None
        if meta.is_file():
            try:
                title = json.loads(meta.read_text()).get("title")
            except (OSError, ValueError):
                title = None
        yield Discovered(
            harness="cursor",
            session_id=conversation,
            path=str(path),
            title=str(title) if title else None,
            updated_at=_mtime(path),
            parent_session_id=path.parent.parent.name if is_subagent else None,
            is_subagent=is_subagent,
            messages=messages[-MESSAGES_PER_PASS:],
            message_count=len(messages),
        )


# ------------------------------------------------ opencode and muse (SQLite)


def _rows_from(conn: sqlite3.Connection, sql: str) -> list[dict[str, Any]]:
    """Rows as dicts. These databases are written by other vendors, so callers
    read with `.get()`: a column that a newer or older version dropped simply
    comes back absent instead of raising. Values are bound parameters."""
    cursor = conn.execute(sql)
    names = [d[0] for d in cursor.description or []]
    return [dict(zip(names, row, strict=True)) for row in cursor]


def _count_messages(conn: sqlite3.Connection, session_id: str) -> int:
    """Messages for one session; 0 when this version has no such table."""
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "message" not in tables:
        return 0
    row = conn.execute(
        "SELECT count(*) FROM message WHERE session_id = ?", (session_id,)
    ).fetchone()
    return int(row[0]) if row else 0


def read_opencode(db_path: Path) -> Iterator[Discovered]:
    """~/.local/share/opencode/opencode.db: session(id, parent_id, title, time_*).

    OpenCode stores sessions in SQLite with a real `parent_id` column, the
    cleanest parent/child story of the CLI group.
    """
    if not db_path.is_file():
        return
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
    except sqlite3.Error:
        return
    try:
        rows = _rows_from(conn, "SELECT * FROM session ORDER BY rowid DESC LIMIT 2000")
        rows.sort(key=lambda r: r.get("time_updated") or r.get("time_created") or 0, reverse=True)
        for row in rows[:200]:
            parent = row.get("parent_id")
            yield Discovered(
                harness="opencode",
                session_id=str(row.get("id")),
                path=str(db_path),
                cwd=row.get("directory"),
                title=row.get("title"),
                updated_at=_ts(row.get("time_updated")) or _ts(row.get("time_created")),
                parent_session_id=str(parent) if parent else None,
                is_subagent=bool(parent),
                # Turns are read on the ingest pass; a registration without them
                # still closes the coverage gap the plan asked for.
                message_count=_count_messages(conn, str(row.get("id"))),
            )
    except sqlite3.Error:
        return
    finally:
        conn.close()


def read_muse(root: Path) -> Iterator[Discovered]:
    """~/.local/share/muse/session-index.db: sessions with lineage columns.

    Muse is the one harness in this group whose own index already carries
    parentage (`msp_parent_session_id`) plus workspace, title and model, so
    registration needs no transcript parse at all.
    """
    db = root / "session-index.db"
    if not db.is_file():
        return
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
    except sqlite3.Error:
        return
    try:
        rows = _rows_from(conn, "SELECT * FROM sessions ORDER BY rowid DESC LIMIT 2000")
        rows.sort(key=lambda r: r.get("updated_at_us") or 0, reverse=True)
        for row in rows[:200]:
            microseconds = row.get("updated_at_us")
            parent = row.get("msp_parent_session_id")
            yield Discovered(
                harness="muse",
                session_id=str(row.get("session_id")),
                path=str(db),
                cwd=row.get("workspace_root"),
                title=row.get("title"),
                model=row.get("model_id"),
                updated_at=_ts(microseconds / 1_000_000) if microseconds else None,
                parent_session_id=str(parent) if parent else None,
                is_subagent=bool(parent),
            )
    except sqlite3.Error:
        return
    finally:
        conn.close()


def _mtime(path: Path) -> datetime | None:
    """File modification time as the last resort for "when was this session used"."""
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, UTC)
    except OSError:
        return None


#: harness -> (default directory, reader). Every path is overridable so a test
#: or a machine with a different home layout still works.
READERS: dict[str, tuple[str, Any]] = {
    "claude-code": ("~/.claude/projects", read_claude),
    "codex-cli": ("~/.codex/sessions", read_codex),
    "grok": ("~/.grok/sessions", read_grok),
    "pi": ("~/.pi/agent/sessions", lambda p: read_pilike(p, "pi")),
    "omp": ("~/.omp/agent/sessions", lambda p: read_pilike(p, "omp")),
    "cursor": ("~/.cursor/projects", read_cursor),
    "opencode": ("~/.local/share/opencode/opencode.db", read_opencode),
    "muse": ("~/.local/share/muse", read_muse),
}


def default_root(harness: str) -> Path:
    raw = os.environ.get(f"SUBZERO_HISTORY_{harness.upper().replace('-', '_')}", "").strip()
    if raw:
        return _home(raw)
    return _home(READERS[harness][0])


def discover(
    harnesses: list[str] | None = None, *, since: datetime | None = None
) -> Iterator[Discovered]:
    """New-or-changed sessions across the harnesses this machine has."""
    for harness in harnesses or list(READERS):
        if harness not in READERS:
            continue
        _default, reader = READERS[harness]
        root = default_root(harness)
        if not root.exists():
            continue
        for item in reader(root):
            if since and item.updated_at and item.updated_at <= since:
                continue
            yield item
