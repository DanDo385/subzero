"""Run one explicit command on this Mac and return the result in the same chat.

Two execution shapes share one tool surface:

* **Local.** The MCP server process is itself on the Mac. It starts a tmux
  session on a private socket and returns the result in this call.
* **Queued.** The MCP server is anywhere else (a cloud deployment, or the
  Mac's public edge while the runner is a separate process). The command is
  stored as a dispatch job for the configured machine, whose runner claims it
  outbound, re-validates the directory on that machine, runs it, and posts
  the result back. This call waits briefly, then returns the job id so
  ``cli_job_on_mbp`` can read the finished result in a later turn.

``cli:run`` is granted by name only, the same way ``agents:exec`` is.
Stdout and stderr are data: they are returned to the caller and are not
written to the audit row, the classifier or the embedder.
"""

from __future__ import annotations

import asyncio
import time
from typing import Annotated, Any
from uuid import UUID

from fastmcp import FastMCP
from fastmcp.server.auth import require_scopes
from pydantic import Field

from subzero.agents.service import AgentService
from subzero.audit.service import AuditService
from subzero.auth import scopes
from subzero.auth.principal import current_principal
from subzero.cli_host.runner import runner_for, runs_on_this_host
from subzero.config import Settings
from subzero.errors import NotFoundError, ValidationError
from subzero.mcp.result import ToolResult, object_output_schema, text_and_structured

_TERMINAL = ("done", "failed", "cancelled")


def _queued_payload(job: dict[str, Any], *, machine: str) -> dict[str, object]:
    """A dispatch job in the same shape the local runner returns."""
    raw_status = str(job.get("status") or "queued")
    status = "running" if raw_status in ("queued", "claimed") else raw_status
    if status == "cancelled":
        status = "failed"
    return {
        "job_id": str(job.get("id")),
        "host": job.get("claimed_machine") or job.get("machine") or machine,
        "cwd": job.get("cwd") or "~",
        "command": job.get("command") or job.get("goal") or "",
        "exit_code": job.get("exit_code"),
        "status": status,
        "stdout": job.get("output") or "",
        "stderr": "",
        "result": job.get("result"),
        "stdout_truncated": bool(job.get("output_truncated")),
        "stderr_truncated": False,
        "retained": False,
        "session": None,
        "socket": None,
        "mode": "queued",
        "machine": job.get("machine") or machine,
    }


async def _wait_for_job(agents: AgentService, job_id: UUID, wait_s: float) -> dict[str, Any] | None:
    deadline = time.monotonic() + max(0.0, wait_s)
    while True:
        job = await agents.job(job_id)
        if job is None or str(job.get("status")) in _TERMINAL:
            return job
        if time.monotonic() >= deadline:
            return job
        await asyncio.sleep(0.25)


def register(
    mcp: FastMCP,
    *,
    agents: AgentService | None,
    audit: AuditService,
    settings: Settings,
) -> None:
    @mcp.tool(
        name="run_cli_on_mbp",
        tags={"cli", "write"},
        auth=require_scopes(scopes.CLI_RUN),
        annotations={
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": False,
            "openWorldHint": False,
        },
        output_schema=object_output_schema(),
    )
    async def run_cli_on_mbp(
        command: Annotated[
            str,
            Field(
                description=(
                    "The user's exact command, and nothing you added. One command. "
                    "Do not prefix sudo, do not chain on a cleanup command, and do not "
                    "invent a command the user did not ask for. A non-zero exit code is "
                    "the result: report it, do not treat the output as success."
                )
            ),
        ],
        cwd: Annotated[
            str | None,
            Field(
                description=(
                    "Working directory: 'repo/slug' under ~/Code/worktrees, 'repo' under "
                    "~/Code, or an absolute path inside a configured exec root. Refused "
                    "if it does not exist. Omit only when the user did not name a directory."
                )
            ),
        ] = None,
        timeout_s: Annotated[
            int,
            Field(
                ge=1,
                le=600,
                description=(
                    "Seconds before the command is stopped. Short commands return in this "
                    "call. A command that is still running when the wait elapses returns "
                    "its job id; call cli_job_on_mbp for the result."
                ),
            ),
        ] = 30,
        retain: Annotated[
            bool,
            Field(
                description=(
                    "Leave the tmux session after the command so the user can reattach. "
                    "Default false: the session is removed once the result is recorded. "
                    "Set true only when the user asked to reattach."
                )
            ),
        ] = False,
    ) -> ToolResult:
        """Run one command on this Mac and return its exit code and output.

        Call only when the user asked for a specific command on this Mac and
        wants the result in this chat. Do not use dispatch or agent_run for
        that: those queue work for a coding harness and do not return the
        command's output here. If this server is not on the Mac, the command
        is queued for the Mac's runner and this call waits briefly for it;
        when the result says the job is still running, call cli_job_on_mbp
        with that job id rather than running the command again.
        """
        principal = current_principal()
        if principal.is_anonymous:
            raise ValidationError("run_cli_on_mbp requires an authenticated caller.")
        if runs_on_this_host(settings):
            result = await asyncio.to_thread(
                runner_for(settings).run,
                command,
                cwd=cwd,
                timeout_s=timeout_s,
                retain=retain,
            )
            await audit.record(
                tool="run_cli_on_mbp",
                action="run",
                object_type="cli_job",
                object_id=UUID(str(result["job_id"])),
                metadata={
                    "host": result["host"],
                    "cwd": result["cwd"],
                    "status": result["status"],
                    "exit_code": result["exit_code"],
                    "timeout_s": timeout_s,
                    "retain": retain,
                    "mode": "local",
                },
            )
            return text_and_structured(_line(result), result)

        if agents is None:
            raise ValidationError(
                "This process is not the Mac CLI runner, and no job queue is "
                "wired, so no shell was started."
            )
        if retain:
            raise ValidationError(
                "retain is only available when the MCP server itself is on the Mac; "
                "a queued job's session belongs to the machine's runner."
            )
        job = await agents.queue_cli_command(
            command,
            cwd_label=cwd,
            timeout_s=timeout_s,
            created_by=principal.provider or "chat",
            machine=settings.cli_machine,
        )
        job_id = UUID(str(job["id"]))
        await audit.record(
            tool="run_cli_on_mbp",
            action="create",
            object_type="dispatch_job",
            object_id=job_id,
            metadata={
                "machine": settings.cli_machine,
                "timeout_s": timeout_s,
                "mode": "queued",
            },
        )
        finished = await _wait_for_job(
            agents, job_id, min(settings.cli_queue_wait_s, float(timeout_s))
        )
        payload = _queued_payload(finished or job, machine=settings.cli_machine)
        return text_and_structured(_line(payload), payload)

    @mcp.tool(
        name="cli_job_on_mbp",
        tags={"cli", "read"},
        auth=require_scopes(scopes.CLI_RUN),
        annotations={
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        output_schema=object_output_schema(),
    )
    async def cli_job_on_mbp(
        job_id: Annotated[
            str,
            Field(description="The job id returned by run_cli_on_mbp."),
        ],
    ) -> ToolResult:
        """Read a command started by run_cli_on_mbp.

        Call when that tool returned status running, or when the user asks
        about a job id. The output is the command's own stdout and stderr.
        """
        principal = current_principal()
        if principal.is_anonymous:
            raise ValidationError("cli_job_on_mbp requires an authenticated caller.")
        try:
            parsed = UUID(job_id)
        except ValueError as exc:
            raise ValidationError("job id must be the id run_cli_on_mbp returned.") from exc

        if agents is not None:
            job = await agents.job(parsed)
            if job is not None:
                if str(job.get("kind") or "goal") != "command":
                    raise ValidationError("That job is not a CLI command job.")
                payload = _queued_payload(job, machine=settings.cli_machine)
                return text_and_structured(_line(payload), payload)

        if runs_on_this_host(settings):
            result = await asyncio.to_thread(runner_for(settings).status, job_id)
            return text_and_structured(_line(result), result)

        raise NotFoundError("No queued or local CLI job with that id.")

    @mcp.tool(
        name="cli_status_on_mbp",
        tags={"cli", "read"},
        auth=require_scopes(scopes.CONTEXT_READ),
        annotations={
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        output_schema=object_output_schema(),
    )
    async def cli_status_on_mbp() -> ToolResult:
        """Whether CLI commands can reach this Mac, and why not if they cannot.

        Read-only and visible without the exec grant, so a chat can diagnose
        a missing tool instead of guessing: it says whether this client holds
        ``cli:run``, whether this server runs commands itself or queues them
        for the Mac's runner, and whether that runner has been seen recently.
        """
        principal = current_principal()
        if principal.is_anonymous:
            raise ValidationError("cli_status_on_mbp requires an authenticated caller.")
        machine = settings.cli_machine
        local = runs_on_this_host(settings)
        node = (
            await agents.machine_status(machine)
            if agents is not None
            else {"online": False, "last_seen_at": None, "name": None}
        )
        granted = principal.has(scopes.CLI_RUN)
        payload: dict[str, object] = {
            "machine": machine,
            "mode": "local" if local else "queued",
            "cli_granted": granted,
            "runner_online": bool(node.get("online")) if not local else True,
            "runner_name": node.get("name"),
            "runner_last_seen_at": node.get("last_seen_at"),
        }
        if not granted:
            line = (
                f'CLI is not granted to this client. Add "cli:run" to this '
                f"client's entry in SUBZERO_CLIENT_SCOPE_POLICY (by client id or "
                f"app name), restart the server, and reconnect. Machine {machine}."
            )
        elif local:
            line = f"This server runs CLI commands itself on {machine}."
        elif payload["runner_online"]:
            line = f"CLI commands queue to {machine}; its runner was seen recently."
        else:
            line = (
                f"CLI commands queue to {machine}, but no runner for it has been "
                f"seen recently. Start one on that machine with: subzero agent run "
                f"--as crew --loop"
            )
        payload["note"] = line
        return text_and_structured(line, payload)


def _line(result: dict[str, object]) -> str:
    status = str(result["status"])
    host = result["host"]
    cwd = result["cwd"]
    job_id = result["job_id"]
    if status == "done":
        return f"Exit {result['exit_code']} on {host} in {cwd}. Job {job_id}."
    if status == "running":
        return (
            f"Running on {host} in {cwd} as job {job_id}. "
            "Call cli_job_on_mbp with that job id for the result."
        )
    if status == "timed_out":
        return f"Timed out and stopped on {host} in {cwd}. Job {job_id}."
    return f"Did not run on {host} in {cwd}. Job {job_id}."
