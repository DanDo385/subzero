"""`subzero history`: sync harness session stores into Subzero.

The hook path needs a hook installed in that harness; this one needs neither a
hook nor a model. It reads what each harness already wrote (history.py), and
registers it over the machine's device token, so a session that started before
anything was installed still shows up.

Scan is bounded and idempotent: registration is keyed on the harness's own
session id, so a repeated run updates instead of duplicating. `watch` loops on a
timer and keeps a cursor, and is meant to run under launchd/systemd (deploy/).
"""

from __future__ import annotations

import asyncio
import json

import click

from subzero import client, history, history_sync
from subzero.cli.app import main

HARNESS_CHOICES = sorted(history.READERS)


@main.group(name="history")
def history_group() -> None:
    """Register sessions from the harness histories on this machine."""


@history_group.command(name="scan")
@click.option(
    "--harness",
    "harnesses",
    multiple=True,
    type=click.Choice(HARNESS_CHOICES),
    help=f"Limit to one harness. Default: every one present ({', '.join(HARNESS_CHOICES)}).",
)
@click.option(
    "--days",
    type=float,
    default=history_sync.DEFAULT_SINCE_DAYS,
    show_default=True,
    help="How far back to look. Registration is idempotent, so a wide scan is safe but slow.",
)
@click.option("--limit", default=200, show_default=True, help="Sessions per pass.")
@click.option("--dry-run", is_flag=True, help="List what would be registered; send nothing.")
@click.option("--json", "as_json", is_flag=True, help="Print the report as JSON.")
def history_scan(
    harnesses: tuple[str, ...], days: float, limit: int, dry_run: bool, as_json: bool
) -> None:
    """One pass: register sessions this machine's harnesses wrote."""
    config: client.ClientConfig | None = None
    if not dry_run:
        try:
            config = client.load_config()
        except client.ClientError as exc:
            raise click.ClickException(str(exc)) from exc
    from datetime import UTC, datetime, timedelta

    since = datetime.now(UTC) - timedelta(days=days) if days else None
    report = history_sync.scan_once(
        api=(
            (lambda *a, **k: None)
            if config is None
            else (lambda *a, **k: client.api(*a, config=config, **k))
        ),
        harnesses=list(harnesses) or None,
        since=since,
        limit=limit,
        dry_run=dry_run,
        machine=config.machine if config else None,
    )
    if as_json:
        click.echo(json.dumps(report.as_dict(), indent=2))
        return
    click.echo(
        f"Seen {report.sessions_seen}, registered {report.registered} "
        f"({report.created} new), {report.messages_added} messages added."
    )
    for error in report.errors[:10]:
        click.secho(f"  failed: {error}", fg="yellow")
    if report.sessions_seen == 0:
        click.echo(
            "Nothing found. The harnesses this watcher knows are: "
            + ", ".join(HARNESS_CHOICES)
            + ". Point one at a different directory with "
            "SUBZERO_HISTORY_<HARNESS>=<path>."
        )


@history_group.command(name="watch")
@click.option(
    "--harness",
    "harnesses",
    multiple=True,
    type=click.Choice(HARNESS_CHOICES),
    help="Limit to one harness; default every one present.",
)
@click.option("--interval", default=900, show_default=True, help="Seconds between passes.")
@click.option("--limit", default=200, show_default=True, help="Sessions per pass.")
@click.option(
    "--passes", default=None, type=int, help="Stop after N passes (default: run forever)."
)
def history_watch(
    harnesses: tuple[str, ...], interval: int, limit: int, passes: int | None
) -> None:
    """Scan on a timer. This is what launchd/systemd runs (deploy/history-sync.*)."""
    try:
        config = client.load_config()
    except client.ClientError as exc:
        raise click.ClickException(str(exc)) from exc
    try:
        total = asyncio.run(
            history_sync.watch_forever(
                config,
                harnesses=list(harnesses) or None,
                interval_seconds=interval,
                limit=limit,
                max_passes=passes,
            )
        )
    except KeyboardInterrupt:
        raise click.exceptions.Exit(0) from None
    click.echo(
        f"Stopped after {passes or 'all'} pass(es): {total.registered} registered, "
        f"{total.created} new."
    )


@history_group.command(name="list")
@click.option("--harness", "harnesses", multiple=True, type=click.Choice(HARNESS_CHOICES))
@click.option("--limit", default=25, show_default=True)
def history_list(harnesses: tuple[str, ...], limit: int) -> None:
    """What this machine's harness histories contain right now. No network."""
    found = list(history.discover(list(harnesses) or None))
    found.sort(key=lambda item: item.updated_at.timestamp() if item.updated_at else 0, reverse=True)
    if not found:
        click.echo("No harness sessions found in the default locations.")
        return
    for item in found[:limit]:
        stamp = item.updated_at.isoformat(timespec="seconds") if item.updated_at else "-"
        parent = f" <- {item.parent_session_id}" if item.parent_session_id else ""
        click.echo(
            f"{stamp}  {item.harness:<12} {item.session_id[:36]:<36} "
            f"{item.message_count:>4} msgs{parent}"
        )
    if len(found) > limit:
        click.echo(f"({len(found) - limit} more; raise --limit)")
