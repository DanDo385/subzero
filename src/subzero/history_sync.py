"""Sync harness history into Subzero: the watcher that needs no hook and no model.

`discover()` (history.py) reads each harness's own session store; this module
turns what it finds into registrations through POST /api/v1/sessions/register,
with the machine's device token, so a chat that started while nothing was
installed still becomes a row.

Two invariants, both because a watcher runs unattended:

* Parents register before children. A child's `parent_ref` is the harness's own
  session id, and the server resolves it to our conversation row, so registering
  in the other order would silently drop the link (registration._resolve_parent).
* One pass is bounded. A transcript is sent with its registration (the server
  dedupes on provider_message_id), capped at history.MESSAGES_PER_PASS, and a
  run that cannot reach the server reports rather than retries forever.

`scan_once` takes the api callable so tests can point it at a loopback server
instead of the deployment.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from subzero import client, history
from subzero.logging_setup import get_logger

logger = get_logger(__name__)

#: How far back the first run looks. Harness histories are large and a watcher
#: is not a full import: the importers (`subzero import <provider>`) are.
DEFAULT_SINCE_DAYS = 7


@dataclass
class ScanReport:
    """One pass: what was found, registered, and what failed."""

    sessions_seen: int = 0
    registered: int = 0
    created: int = 0
    messages_added: int = 0
    skipped: int = 0
    errors: list[str] = field(default_factory=list)
    #: Newest session time this pass saw; becomes the next pass's cursor.
    newest: datetime | None = None

    def as_dict(self) -> dict[str, Any]:
        """The report, ready to print or log.

        `rows_created` rather than `created`: a logging extra named `created`
        collides with LogRecord.created and raises.
        """
        return {
            "sessions_seen": self.sessions_seen,
            "registered": self.registered,
            "rows_created": self.created,
            "messages_added": self.messages_added,
            "skipped": self.skipped,
            "errors": self.errors[:20],
            "newest": self.newest.isoformat() if self.newest else None,
        }

    def absorb(self, other: ScanReport) -> None:
        """Accumulate a pass into a running total (the watcher's own record)."""
        self.sessions_seen += other.sessions_seen
        self.registered += other.registered
        self.created += other.created
        self.messages_added += other.messages_added
        self.skipped += other.skipped
        self.errors.extend(other.errors)
        if other.newest and (self.newest is None or other.newest > self.newest):
            self.newest = other.newest


def _order(items: list[history.Discovered]) -> list[history.Discovered]:
    """Parents before children, so a parent_ref resolves in the same pass.

    Nesting can be several levels deep (omp writes a subagent transcript inside
    a directory named after its parent), so sorting on `is_subagent` is not
    enough: this walks the parent chain and registers an ancestor first. A cycle,
    or a parent outside this batch, leaves the child where it is - the server
    drops an unresolvable parent_ref instead of failing the registration, and a
    later pass links it once the parent exists.
    """
    by_id = {item.session_id: item for item in items}
    ordered: list[history.Discovered] = []
    placed: set[str] = set()

    def visit(item: history.Discovered, ancestors: set[str]) -> None:
        if item.session_id in placed or item.session_id in ancestors:
            return
        ancestors = ancestors | {item.session_id}
        parent = by_id.get(item.parent_session_id or "")
        if parent is not None:
            visit(parent, ancestors)
        ordered.append(item)
        placed.add(item.session_id)

    for item in sorted(
        items, key=lambda i: (i.is_subagent, i.updated_at or datetime.min.replace(tzinfo=UTC))
    ):
        visit(item, set())
    return ordered


def scan_once(
    *,
    api: Callable[..., Any],
    harnesses: list[str] | None = None,
    since: datetime | None = None,
    limit: int = 200,
    dry_run: bool = False,
    machine: str | None = None,
) -> ScanReport:
    """Register everything the harness stores that Subzero does not have yet."""
    report = ScanReport()
    found = _order(list(history.discover(harnesses, since=since)))[:limit]
    for item in found:
        report.sessions_seen += 1
        if item.updated_at and (report.newest is None or item.updated_at > report.newest):
            report.newest = item.updated_at
        payload = item.payload(source="watch")
        if machine:
            payload["machine"] = machine
        if dry_run:
            report.skipped += 1
            continue
        try:
            result = api("POST", "/api/v1/sessions/register", json_body=payload, timeout=15)
        except client.ClientError as exc:
            report.errors.append(f"{item.harness}:{item.session_id}: {exc}")
            continue
        report.registered += 1
        if result.get("created"):
            report.created += 1
        report.messages_added += int(result.get("messages_added") or 0)
    return report


async def scan_with_config(
    config: client.ClientConfig,
    *,
    harnesses: list[str] | None = None,
    since: datetime | None = None,
    limit: int = 200,
    dry_run: bool = False,
) -> ScanReport:
    """`scan_once` over the paired server, using this machine's device token.

    `client.api` is synchronous (the CLI calls it from a thread of its own), so
    a pass runs in a worker thread: calling it directly from an event loop would
    block that loop, including a server running in the same one.
    """
    return await asyncio.to_thread(
        scan_once,
        api=lambda *args, **kwargs: client.api(*args, config=config, **kwargs),
        harnesses=harnesses,
        since=since,
        limit=limit,
        dry_run=dry_run,
        machine=config.machine,
    )


async def watch_forever(
    config: client.ClientConfig,
    *,
    harnesses: list[str] | None = None,
    interval_seconds: int = 900,
    limit: int = 200,
    max_passes: int | None = None,
    state_path: Path | None = None,
) -> ScanReport:
    """Scan on a timer, remembering where it left off between runs.

    The cursor is the newest session time seen, so a restart re-checks a small
    overlap rather than replaying the whole tree. Registration is idempotent, so
    the cursor is an optimisation, not a correctness requirement. `max_passes`
    bounds the loop for tests and for `history watch --passes N`.
    """
    state_path = state_path or (client.STATE_DIR / "history-watch.json")
    total = ScanReport()
    passes = 0
    while True:
        report = await scan_with_config(
            config, harnesses=harnesses, since=_read_cursor(state_path), limit=limit
        )
        if report.newest is not None:
            _write_cursor(state_path, report.newest)
        total.absorb(report)
        logger.info("history pass", extra=report.as_dict())
        passes += 1
        if max_passes is not None and passes >= max_passes:
            return total
        await asyncio.sleep(max(1, interval_seconds))


def _read_cursor(path: Path) -> datetime | None:
    try:
        raw = path.read_text()
    except OSError:
        return None
    try:
        value = json.loads(raw).get("since")
    except ValueError:
        return None
    try:
        stamp = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC)


def _write_cursor(path: Path, newest: datetime) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"since": newest.astimezone(UTC).isoformat()}) + "\n")


def default_since() -> datetime:
    """Where the very first pass starts looking back."""
    return datetime.now(UTC) - timedelta(days=DEFAULT_SINCE_DAYS)
