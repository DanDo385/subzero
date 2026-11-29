"""`subzero maintain`: run the periodic maintenance pass, exit when quiet.

This is the command launchd/systemd supervises (deploy/maintenance.plist,
deploy/maintenance.service). It is deliberately not a long-lived process by
default: one pass per invocation, so the supervisor owns the schedule and a crash
is restarted by it rather than leaving a half-broken loop.

`--loop` runs passes on an interval in one process and exits cleanly once the
quiet period passes with no meaningful change, which is the behaviour the task
asked for: write a final report, checkpoint it, exit. The supervisor restarts it
on the next new session (a registration endpoint hit wakes nothing by itself, so
`KeepAlive`/the timer is what brings it back).

A pass never runs a destructive migration or a delete over user data: it adds
registrations, fills NULL synthetic ids, and trims only its own run log.
"""

from __future__ import annotations

import asyncio
import json
import socket
from datetime import datetime

import click

from subzero import client, history, maintenance
from subzero.cli.app import _configure_cli_logging, _with_services, main
from subzero.config import get_settings

HARNESS_CHOICES = sorted(history.READERS)


@main.command(name="maintain")
@click.option(
    "--harness",
    "harnesses",
    multiple=True,
    type=click.Choice(HARNESS_CHOICES),
    help="Limit to one harness; default every one this machine has.",
)
@click.option(
    "--loop",
    is_flag=True,
    help="Run passes on an interval until the quiet period passes, then exit.",
)
@click.option("--interval", default=900, show_default=True, help="Seconds between passes (--loop).")
@click.option(
    "--quiet-hours",
    default=maintenance.DEFAULT_QUIET_SECONDS / 3600,
    show_default=True,
    help="Hours with no meaningful change before a final report and a clean exit.",
)
@click.option("--limit", default=200, show_default=True, help="Sessions per pass.")
@click.option("--dry-run", is_flag=True, help="Report what a pass would do; write nothing.")
def maintain(
    harnesses: tuple[str, ...],
    loop: bool,
    interval: int,
    quiet_hours: float,
    limit: int,
    dry_run: bool,
) -> None:
    """Drain harness histories, reconcile ids, count coverage. Exit when quiet."""
    settings = get_settings()
    _configure_cli_logging(settings)

    if dry_run:
        _dry_run(list(harnesses) or None, limit)
        return

    try:
        config = client.load_config()
    except client.ClientError as exc:
        raise click.ClickException(str(exc)) from exc
    machine = config.machine or socket.gethostname().split(".")[0]
    quiet_seconds = int(quiet_hours * 3600)

    async def run() -> int:
        db = None
        try:
            services = await _with_services(settings)
            db = services.db
            api = lambda *a, **k: client.api(*a, config=config, **k)  # noqa: E731
            while True:
                report = await maintenance.run_pass(
                    db,
                    api=api,
                    harnesses=list(harnesses) or None,
                    machine=machine,
                    quiet_seconds=quiet_seconds,
                    limit=limit,
                )
                _print_report(report)
                if not loop or not report.quiet:
                    if not loop:
                        return 0
                    await asyncio.sleep(max(1, interval))
                    continue
                final = await maintenance.final_report(db)
                click.secho("Quiet period passed. Final report:", fg="green")
                click.echo(json.dumps(final, indent=2, default=str))
                await _checkpoint_final(db, final)
                return 0
        finally:
            if db is not None:
                await db.close()

    raise SystemExit(asyncio.run(run()))


def _print_report(report: maintenance.PassReport) -> None:
    click.echo(
        f"[{report.started_at:%H:%M:%S}] seen {report.scan.sessions_seen}, "
        f"registered {report.scan.registered} ({report.scan.created} new), "
        f"{report.scan.messages_added} messages, reconciled {report.reconciled}"
    )
    if report.idle_seconds is not None:
        hours = report.idle_seconds / 3600
        click.echo(f"  idle {hours:.1f} h since the last change")
    for error in report.scan.errors[:5]:
        click.secho(f"  error: {error}", fg="yellow")


async def _checkpoint_final(db, final: dict) -> None:
    """Record the final report as its own row, so a quiet exit leaves a trail.

    Awaited, not `asyncio.run`: this runs inside the command's own loop, and a
    nested run would raise.
    """
    await db.execute(
        """
        INSERT INTO maintenance_runs
            (started_at, finished_at, kind, coverage, exit_reason, created_by)
        VALUES (now(), now(), 'final', $1::jsonb, $2, 'maintainer')
        """,
        json.dumps(final.get("coverage") or {}),
        f"quiet exit at {datetime.now():%Y-%m-%dT%H:%M:%S}; "
        f"{final.get('registered', 0)} registered over {final.get('window_days', 0)}d",
    )


def _dry_run(harnesses: list[str] | None, limit: int) -> None:
    """What a pass would find, with no network and no writes."""
    found = list(history.discover(harnesses))[:limit]
    click.echo(f"{len(found)} session(s) would be registered:")
    for item in found:
        stamp = item.updated_at.isoformat(timespec="seconds") if item.updated_at else "-"
        click.echo(
            f"  {stamp}  {item.harness:<12} {item.session_id[:36]:<36} "
            f"{item.message_count:>4} msgs"
            + (f" <- {item.parent_session_id}" if item.parent_session_id else "")
        )
    if not found:
        click.echo("  (nothing; point a harness elsewhere with SUBZERO_HISTORY_<HARNESS>=<path>)")
