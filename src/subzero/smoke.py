"""Call every MCP tool against a running server, the way a chat app would.

``subzero probe`` checks the handshake and two read-only calls. This is the
next step: a live, end-to-end sweep of the whole tool surface, in dependency
order, so a broken tool or a client-visible contract change is named in one
run instead of in a chat three days later.

Three tiers, because the calls differ in what they leave behind:

* ``read``  - no writes; safe on every deployment.
* ``write`` - creates rows and files whose names start with one marker, and
  drives the tools that need those rows (note_patch, review_*, artifacts).
  They are deliberately left behind: there is no delete tool, and a smoke
  test must not invent one.
* ``exec``  - queues jobs for a runner and runs a shell on the Mac. Opt-in,
  never implied by the other tiers. Nothing is ever sent: the email tool only
  drafts with ``dry_run``.

Expectations are checked against the returned objects, not just "no error":
a tool that answers with the wrong shape is a failure. A call refused for a
missing capability scope is reported as skipped, since a read-only chat-app
token should still show a useful report.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
import time
import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import httpx
from fastmcp import Client

Tier = str

READ = "read"
WRITE = "write"
EXEC = "exec"

#: The tiers a plain run covers. ``exec`` always needs an explicit opt-in.
DEFAULT_TIERS: tuple[Tier, ...] = (READ, WRITE)

#: A refusal for a scope this client was not granted, not a broken tool.
_SCOPE_REFUSAL = re.compile(
    r"insufficient|forbidden|not authori[sz]ed|missing scope|requires scope|unauthorized",
    re.IGNORECASE,
)

#: The smoke's own burst can hit the server's limiter. Wait it out, do not fail.
_RATE_LIMITED = re.compile(r"rate limit", re.IGNORECASE)


class SmokeFailure(Exception):
    """A tool answered, but not with what the contract says it returns."""


@dataclass
class State:
    """Values one step returns to a later step."""

    marker: str
    values: dict[str, Any] = field(default_factory=dict)


@dataclass
class Step:
    tool: str
    tier: Tier
    check: Callable[[Any], str]
    args: dict[str, Any] | Callable[[State], dict[str, Any]] = field(default_factory=dict)
    requires: tuple[str, ...] = ()
    capture: Callable[[State, Any], None] | None = None
    label: str | None = None

    @property
    def name(self) -> str:
        return self.label or self.tool


@dataclass
class Outcome:
    step: Step
    status: str  # passed | failed | skipped
    detail: str = ""
    seconds: float = 0.0


@dataclass
class SmokeReport:
    marker: str
    offered: list[str] = field(default_factory=list)
    outcomes: list[Outcome] = field(default_factory=list)
    uncovered: list[str] = field(default_factory=list)
    connection_error: str | None = None

    @property
    def failures(self) -> int:
        return sum(1 for outcome in self.outcomes if outcome.status == "failed")

    @property
    def passed(self) -> int:
        return sum(1 for outcome in self.outcomes if outcome.status == "passed")

    @property
    def skipped(self) -> int:
        return sum(1 for outcome in self.outcomes if outcome.status == "skipped")

    @property
    def ok(self) -> bool:
        return self.connection_error is None and not self.failures and not self.uncovered


# ---------------------------------------------------------------- assertions


def _expect(condition: bool, message: str) -> None:
    if not condition:
        raise SmokeFailure(message)


def _object(*keys: str) -> Callable[[Any], str]:
    def check(payload: Any) -> str:
        _expect(isinstance(payload, dict), f"expected an object, got {type(payload).__name__}")
        missing = [key for key in keys if key not in payload]
        _expect(not missing, f"missing {', '.join(missing)}")
        return ", ".join(keys)

    return check


def _list(payload: Any) -> str:
    _expect(isinstance(payload, list), f"expected a list, got {type(payload).__name__}")
    return f"{len(payload)} item(s)"


def _flag(name: str, expected: object) -> Callable[[Any], str]:
    def check(payload: Any) -> str:
        _expect(isinstance(payload, dict), f"expected an object, got {type(payload).__name__}")
        _expect(
            payload.get(name) == expected,
            f"{name} is {payload.get(name)!r}, expected {expected!r}",
        )
        return f"{name}={expected}"

    return check


def _artifact_captured(payload: Any) -> str:
    _expect(isinstance(payload, dict), "expected an object")
    _expect(payload.get("capture_status") == "captured", "capture_status is not 'captured'")
    artifact = payload.get("artifact")
    _expect(bool(isinstance(artifact, dict) and artifact.get("id")), "no artifact id")
    _expect(
        artifact.get("storage_status") == "captured",
        f"storage_status is {artifact.get('storage_status')!r}",
    )
    return f"artifact {artifact['id']} captured"


def _artifact_reference(payload: Any) -> str:
    _expect(isinstance(payload, dict), "expected an object")
    _expect(
        payload.get("capture_status") == "pending_import",
        "a reference must stay pending_import",
    )
    artifact = payload.get("artifact")
    _expect(bool(isinstance(artifact, dict) and artifact.get("id")), "no artifact id")
    return f"artifact {artifact['id']} pending_import"


def _signed_download(payload: Any) -> str:
    _expect(isinstance(payload, dict), "expected an object")
    files = payload.get("files")
    _expect(isinstance(files, list) and bool(files), "no signed URL returned")
    return f"{len(files)} signed URL(s)"


def _capture_artifact(state: State, payload: Any) -> None:
    if isinstance(payload, dict):
        artifact = payload.get("artifact")
        if isinstance(artifact, dict) and artifact.get("id"):
            state.values["artifact"] = artifact["id"]


def _task_status(expected: str) -> Callable[[Any], str]:
    def check(payload: Any) -> str:
        _expect(isinstance(payload, dict), "expected an object")
        task = payload.get("task")
        _expect(isinstance(task, dict), "no task in the result")
        _expect(task.get("status") == expected, f"status is {task.get('status')!r}")
        return f"task {task.get('id')} {expected}"

    return check


def _capture_project(state: State, payload: Any) -> None:
    if isinstance(payload, dict) and payload.get("slug"):
        state.values["project"] = payload["slug"]


def _capture_task(state: State, payload: Any) -> None:
    if isinstance(payload, dict):
        task = payload.get("task")
        if isinstance(task, dict) and task.get("id"):
            state.values["task"] = task["id"]


def _capture_memory(state: State, payload: Any) -> None:
    if isinstance(payload, dict) and payload.get("id"):
        state.values["memory"] = payload["id"]


def _capture_session(state: State, payload: Any) -> None:
    if isinstance(payload, dict) and payload.get("session_id"):
        state.values["session"] = payload["session_id"]


def _capture_upload(state: State, payload: Any) -> None:
    if isinstance(payload, dict):
        for key in ("artifact_id", "upload_url", "relative_path", "headers"):
            state.values[f"upload_{key}"] = payload.get(key)


# ---------------------------------------------------------------------- plan


def plan(marker: str) -> list[Step]:
    """Every advertised tool, once, in an order its dependencies allow.

    ``smoke.plan`` is also the thing the unit test holds against the registered
    surface: a new tool is not done until it has a step here.
    """
    return [
        # ---------------------------------------------------------- context
        Step("context_bootstrap", READ, _object("estimated_tokens")),
        Step("context_read_guidance", READ, _object()),
        Step("context_search", READ, _list, {"query": "subzero"}),
        Step("context_recent", READ, _list, {"limit": 1}),
        Step("context_for_topic", READ, _object("token_budget"), {"topic": "subzero"}),
        Step(
            "memory_deep_search",
            READ,
            _object("arms", "conversations"),
            {"query": "subzero", "limit": 1},
        ),
        # ----------------------------------------------------------- memory
        Step(
            "memory_save",
            WRITE,
            _object("id", "outcome"),
            {
                "content": f"Smoke test fact written by subzero smoke ({marker}).",
                "kind": "fact",
                "subject": marker,
            },
            capture=_capture_memory,
        ),
        Step(
            "memory_search",
            READ,
            _list,
            {"query": "smoke test", "limit": 5},
        ),
        Step(
            "memory_history",
            WRITE,
            _object("memory", "revisions"),
            lambda state: {"memory_id": state.values["memory"]},
            requires=("memory",),
        ),
        # --------------------------------------------------------- sessions
        Step(
            "session_open",
            WRITE,
            _object("session_id", "created"),
            lambda state: {
                "provider": "claude",
                "client_session_id": state.marker,
                "title": state.marker,
            },
            capture=_capture_session,
        ),
        Step(
            "session_update",
            WRITE,
            _object("inserted"),
            lambda state: {
                "session_id": state.values["session"],
                "messages": [
                    {
                        "role": "user",
                        "content": f"{state.marker} smoke message",
                        "message_id": f"{state.marker}-1",
                    }
                ],
            },
            requires=("session",),
        ),
        Step(
            "session_checkpoint",
            WRITE,
            _object("conversation_id", "created"),
            lambda state: {
                "provider": "claude",
                "session_id": state.values["session"],
                "title": state.marker,
                "summary": f"Smoke test checkpoint {state.marker}.",
                "facts": [{"content": f"Smoke test fact {state.marker}."}],
                "open_questions": [f"Does {state.marker} clean up after itself?"],
            },
            requires=("session",),
        ),
        Step("session_list", READ, _list, {"limit": 5}),
        Step("session_recent", READ, _list, {"limit": 5}),
        Step(
            "session_close",
            WRITE,
            _flag("closed", True),
            lambda state: {"session_id": state.values["session"], "reason": "smoke test"},
            requires=("session",),
        ),
        # --------------------------------------------------------- projects
        Step(
            "project_create",
            WRITE,
            _object("id", "slug"),
            lambda state: {
                "name": state.marker,
                "description": "Created by subzero smoke; safe to delete later.",
                "goals": "Prove the project tools answer.",
            },
            capture=_capture_project,
        ),
        Step("project_list", READ, _list, {"limit": 5}),
        Step("project_search", READ, _list, {"query": marker, "limit": 5}),
        Step(
            "project_get",
            WRITE,
            _object("project", "open_tasks"),
            lambda state: {"project": state.values["project"]},
            requires=("project",),
        ),
        Step(
            "project_event_add",
            WRITE,
            _flag("added", True),
            lambda state: {
                "project": state.values["project"],
                "summary": f"Smoke event {state.marker}",
                "event_type": "update",
            },
            requires=("project",),
        ),
        Step(
            "project_update",
            WRITE,
            _flag("status", "paused"),
            lambda state: {"project": state.values["project"], "status": "paused"},
            requires=("project",),
        ),
        # ------------------------------------------------------------ tasks
        Step(
            "task_add",
            WRITE,
            _object("task", "created"),
            lambda state: {
                "text": f"{state.marker} todo",
                "priority": 1,
                "notes": "Created by subzero smoke.",
            },
            capture=_capture_task,
        ),
        Step("task_list", READ, _list, {"limit": 5}),
        Step(
            "task_update",
            WRITE,
            _task_status("done"),
            lambda state: {"task_id": state.values["task"], "status": "done"},
            requires=("task",),
        ),
        # ---------------------------------------------------- inbox and notes
        # Three items, because the three ways out of the review queue each
        # need an open question of their own.
        Step(
            "inbox_add",
            WRITE,
            _object("note_id", "review_id"),
            lambda state: {
                "title": f"{state.marker} approve",
                "content": f"Smoke test inbox item for review_approve ({state.marker}).",
                "why_uncertain": "Smoke test.",
            },
            capture=lambda state, payload: state.values.update(
                review_approve=payload["review_id"], note_approve=payload["note_id"]
            ),
            label="inbox_add (approve item)",
        ),
        # ---------------------------------------------------- inbox and notes
        Step(
            "inbox_add",
            WRITE,
            _object("note_id", "review_id"),
            lambda state: {
                "title": f"{state.marker} dismiss",
                "content": f"Smoke test inbox item for review_dismiss ({state.marker}).",
                "why_uncertain": "Smoke test.",
            },
            capture=lambda state, payload: state.values.update(review_dismiss=payload["review_id"]),
            label="inbox_add (dismiss item)",
        ),
        # ---------------------------------------------------- inbox and notes
        Step(
            "inbox_add",
            WRITE,
            _object("note_id", "review_id"),
            lambda state: {
                "title": f"{state.marker} reclassify",
                "content": f"Smoke test inbox item for review_reclassify ({state.marker}).",
                "why_uncertain": "Smoke test.",
            },
            capture=lambda state, payload: state.values.update(
                review_reclassify=payload["review_id"], note_reclassify=payload["note_id"]
            ),
            label="inbox_add (reclassify item)",
        ),
        Step(
            "note_patch",
            WRITE,
            lambda payload: _flag("applied", False)(payload),
            lambda state: {
                "note": state.values["note_reclassify"],
                "key": "smoke",
                "operation": "replace",
                "text": "true",
                "dry_run": True,
            },
            requires=("note_reclassify",),
        ),
        Step("review_list", READ, _object("counts", "items"), {"limit": 5}),
        Step(
            "review_get",
            WRITE,
            _object("id", "object_type"),
            lambda state: {"review_id": state.values["review_approve"]},
            requires=("review_approve",),
        ),
        Step(
            "review_approve",
            WRITE,
            _flag("status", "approved"),
            lambda state: {"review_id": state.values["review_approve"], "note": "Smoke test."},
            requires=("review_approve",),
        ),
        Step(
            "review_dismiss",
            WRITE,
            _flag("status", "dismissed"),
            lambda state: {"review_id": state.values["review_dismiss"], "note": "Smoke test."},
            requires=("review_dismiss",),
        ),
        Step(
            "review_reclassify",
            WRITE,
            _flag("status", "reclassified"),
            lambda state: {
                "review_id": state.values["review_reclassify"],
                "project": state.values["project"],
                "destination": "area",
                "note": "Smoke test.",
            },
            requires=("review_reclassify", "project"),
        ),
        Step("sync_status", READ, _object()),
        # -------------------------------------------------------- artifacts
        Step(
            "artifact_save_text",
            WRITE,
            _artifact_captured,
            lambda state: {
                "filename": "smoke.txt",
                "content": f"Smoke test artifact {state.marker}.",
                "title": f"{state.marker} text",
            },
            capture=_capture_artifact,
        ),
        Step(
            "artifact_save_bundle",
            WRITE,
            _artifact_captured,
            lambda state: {
                "title": f"{state.marker} bundle",
                "files": {
                    "index.html": f"<h1>{state.marker}</h1>",
                    "src/main.js": "console.log('smoke');",
                },
            },
        ),
        Step(
            "artifact_save_binary",
            WRITE,
            _artifact_captured,
            {
                "filename": "smoke.bin",
                "content_base64": base64.b64encode(b"subzero smoke").decode(),
                "title": "smoke binary",
            },
        ),
        Step(
            "artifact_register_reference",
            WRITE,
            _artifact_reference,
            lambda state: {
                "title": f"{state.marker} reference",
                "description": "Smoke test placeholder; no bytes captured.",
                "artifact_type": "image",
            },
        ),
        Step(
            "artifact_search",
            READ,
            _list,
            {"query": "smoke", "limit": 5},
        ),
        Step(
            "artifact_get",
            WRITE,
            _object("id", "storage_status"),
            lambda state: {"artifact": state.values["artifact"]},
            requires=("artifact",),
        ),
        Step(
            "artifact_manifest",
            WRITE,
            _object("files"),
            lambda state: {"artifact": state.values["artifact"]},
            requires=("artifact",),
        ),
        Step(
            "artifact_signed_download",
            WRITE,
            _signed_download,
            lambda state: {"artifact": state.values["artifact"]},
            requires=("artifact",),
        ),
        Step(
            "artifact_classify",
            WRITE,
            _object(),
            lambda state: {"artifact": state.values["artifact"]},
            requires=("artifact",),
        ),
        Step(
            "artifact_attach_to_project",
            WRITE,
            _flag("attached", True),
            lambda state: {
                "artifact": state.values["artifact"],
                "project": state.values["project"],
            },
            requires=("artifact", "project"),
        ),
        Step(
            "artifact_create_revision",
            WRITE,
            _object("artifact", "capture_status"),
            lambda state: {
                "artifact": state.values["artifact"],
                "files": {"smoke.txt": f"Smoke test revision {state.marker}."},
            },
            requires=("artifact",),
        ),
        Step(
            "artifact_queue_for_vault",
            WRITE,
            _object("queued"),
            lambda state: {"artifact": state.values["artifact"]},
            requires=("artifact",),
        ),
        # A signed upload is two calls: the ticket, then the completed hash.
        Step(
            "artifact_begin_upload",
            WRITE,
            _object("artifact_id", "upload_url", "relative_path"),
            {"title": "smoke upload", "filename": "upload.txt", "byte_size": 9},
            capture=_capture_upload,
        ),
        Step(
            "artifact_complete_upload",
            WRITE,
            _flag("captured", True),
            lambda state: {
                "artifact_id": state.values["upload_artifact_id"],
                "relative_path": state.values["upload_relative_path"],
                "sha256": state.values["upload_sha256"],
            },
            requires=("upload_artifact_id", "upload_relative_path", "upload_sha256"),
        ),
        # ------------------------------------------------------------- email
        Step(
            "email",
            WRITE,
            _object("draft_id"),
            lambda state: {
                "action": "draft",
                "idempotency_key": state.marker,
                "to": ["smoke@example.invalid"],
                "subject": f"{state.marker} smoke",
                "text": "A dry-run draft from subzero smoke.",
                "dry_run": True,
            },
            capture=lambda state, payload: state.values.update(draft=payload.get("draft_id")),
            label="email (draft, dry run)",
        ),
        Step(
            "email",
            WRITE,
            _object("draft_id"),
            lambda state: {"action": "status", "draft_id": state.values["draft"]},
            requires=("draft",),
            label="email (status)",
        ),
        # ------------------------------------------------------------ agents
        Step("agents_status", READ, _object("sessions", "jobs")),
        Step("cli_status_on_mbp", READ, _object("machine", "mode", "cli_granted")),
        Step(
            "dispatch",
            EXEC,
            _object("id", "status", "target"),
            lambda state: {"goal": f"Smoke test job {state.marker}", "mode": "scout"},
        ),
        Step(
            "agent_run",
            EXEC,
            _object("id", "status"),
            {"command": "pwd", "timeout_s": 30},
        ),
        Step(
            "agent_open",
            EXEC,
            _object("id", "status"),
            lambda state: {"first_command": f"# smoke test {state.marker}"},
        ),
        Step(
            "agent_message",
            EXEC,
            lambda payload: "sent",
            lambda state: {"to": "me", "body": f"Smoke test message {state.marker}"},
        ),
        Step(
            "run_cli_on_mbp",
            EXEC,
            _object("job_id", "status"),
            {"command": "pwd", "timeout_s": 30},
            capture=lambda state, payload: state.values.update(cli_job=payload.get("job_id")),
        ),
        Step(
            "cli_job_on_mbp",
            EXEC,
            _object("job_id", "status"),
            lambda state: {"job_id": state.values["cli_job"]},
            requires=("cli_job",),
        ),
    ]


# -------------------------------------------------------------------- runner


def _payload(result: Any) -> Any:
    """The structured object a tool returned, whichever field FastMCP used."""
    structured = getattr(result, "structured_content", None)
    if structured is not None:
        # A model or list result is wrapped by FastMCP; unwrap the single key.
        if isinstance(structured, dict) and set(structured) == {"result"}:
            return structured["result"]
        return structured
    data = getattr(result, "data", None)
    # A generated output model arrives as Root; its value is the payload.
    return getattr(data, "root", data)


def _text(result: Any) -> str:
    blocks = getattr(result, "content", None) or []
    parts = [getattr(block, "text", "") for block in blocks]
    return " ".join(part for part in parts if part).strip()


def _upload_artifact_id(payload: dict[str, Any]) -> str:
    artifact_id = payload.get("artifact_id")
    if not artifact_id:
        raise SmokeFailure("artifact_begin_upload returned no artifact_id")
    return str(artifact_id)


async def _complete_upload(
    state: State, payload: dict[str, Any], client: httpx.AsyncClient
) -> None:
    """PUT the bytes the ticket asked for, then record their hash."""
    url = payload["upload_url"]
    headers = payload.get("headers") or {}
    body = b"smoke bin"
    response = await client.put(url, content=body, headers=headers)
    if response.status_code >= 400:
        raise SmokeFailure(f"PUT {urlsplit(url).path} returned {response.status_code}")
    state.values["upload_sha256"] = hashlib.sha256(body).hexdigest()


async def run_smoke(
    url: str,
    *,
    token: str | None,
    tiers: Sequence[Tier] = DEFAULT_TIERS,
    timeout_s: float = 60.0,
    oauth: bool = False,
    delay: float = 0.0,
    marker: str | None = None,
    echo: Callable[[str], None] = print,
) -> SmokeReport:
    """Call the plan against a live MCP endpoint. Never raises for a tool failure."""
    marker = marker or f"smoke-{datetime.now(UTC):%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:6]}"
    state = State(marker=marker)
    steps = plan(marker)
    report = SmokeReport(marker=marker)
    enabled = set(tiers)

    echo(f"Subzero smoke test against {url}")
    echo(f"Marker {marker}; write steps leave rows named with it.")
    echo(f"Tiers: {', '.join(t for t in (READ, WRITE, EXEC) if t in enabled)}")
    echo("")

    try:
        # The same browser sign-in the apps use, with FastMCP handling PKCE
        # and the localhost callback. A bearer token is used when given.
        async with Client(url, auth="oauth" if oauth else token, timeout=timeout_s) as client:
            report.offered = [tool.name for tool in await client.list_tools()]
            planned = {step.tool for step in steps}
            report.uncovered = sorted(set(report.offered) - planned)
            async with httpx.AsyncClient(timeout=timeout_s, follow_redirects=False) as http:
                for index, step in enumerate(steps):
                    if index and delay:
                        await asyncio.sleep(delay)
                    outcome = await _run_step(
                        step, state, client, http, enabled, set(report.offered)
                    )
                    report.outcomes.append(outcome)
                    _echo_outcome(outcome, echo)
    except Exception as exc:  # connection, auth or protocol failure: one line, no traceback
        report.connection_error = f"{type(exc).__name__}: {exc}"

    echo("")
    if report.connection_error:
        echo(f"FAIL  could not complete the run: {report.connection_error}")
    for name in report.uncovered:
        echo(f"FAIL  {name}  no smoke step covers this tool")
    if report.failures or report.uncovered or report.connection_error:
        echo(
            f"{report.passed} passed, {report.failures + len(report.uncovered)} failed, "
            f"{report.skipped} skipped."
        )
    else:
        echo(f"All {report.passed} calls passed, {report.skipped} skipped.")
    return report


async def _run_step(
    step: Step,
    state: State,
    client: Client,
    http: httpx.AsyncClient,
    enabled: set[Tier],
    offered: set[str],
) -> Outcome:
    if step.tier not in enabled:
        return Outcome(step, "skipped", f"{step.tier} tier not enabled")
    if step.tool not in offered:
        return Outcome(step, "skipped", "not offered to this client (scope or version)")
    missing = [key for key in step.requires if key not in state.values]
    if missing:
        return Outcome(step, "skipped", f"needs {', '.join(missing)} from an earlier step")

    started = time.perf_counter()
    try:
        args = step.args(state) if callable(step.args) else step.args
        for attempt in range(3):
            result = await client.call_tool(step.tool, args, raise_on_error=False)
            if not getattr(result, "is_error", False):
                break
            detail = _text(result) or "no detail"
            if _RATE_LIMITED.search(detail) and attempt < 2:
                await asyncio.sleep(3.0)
                continue
            break
        seconds = time.perf_counter() - started
        if getattr(result, "is_error", False):
            if _SCOPE_REFUSAL.search(detail):
                return Outcome(step, "skipped", f"scope not granted: {detail}", seconds)
            if _RATE_LIMITED.search(detail):
                return Outcome(step, "skipped", f"rate limited by the server: {detail}", seconds)
            return Outcome(step, "failed", detail, seconds)
        payload = _payload(result)
        if payload is None:
            return Outcome(
                step, "failed", f"no structured result ({_text(result) or 'empty'})", seconds
            )
        detail = step.check(payload)
        if step.tool == "artifact_begin_upload":
            await _complete_upload(state, payload, http)
            state.values["upload_artifact_id"] = _upload_artifact_id(payload)
            detail += "; uploaded bytes"
        if step.capture is not None:
            step.capture(state, payload)
        return Outcome(step, "passed", detail, seconds)
    except SmokeFailure as exc:
        return Outcome(step, "failed", str(exc), time.perf_counter() - started)
    except Exception as exc:  # a tool error arrives as a result, not here; this is a bug
        return Outcome(
            step, "failed", f"{type(exc).__name__}: {exc}", time.perf_counter() - started
        )


def _echo_outcome(outcome: Outcome, echo: Callable[[str], None]) -> None:
    label = f"{outcome.status.upper():5} {outcome.step.name:38}"
    timing = f"{outcome.seconds * 1000:7.0f} ms  " if outcome.seconds else " " * 12
    echo(f"{label} {timing}{outcome.detail}")


def run(
    url: str,
    *,
    token: str | None,
    tiers: Iterable[Tier] = DEFAULT_TIERS,
    timeout: float = 60.0,
    oauth: bool = False,
    delay: float = 0.0,
    echo: Callable[[str], None] = print,
) -> SmokeReport:
    """Synchronous entry point for the CLI and scripts."""
    return asyncio.run(
        run_smoke(
            url,
            token=token,
            tiers=tuple(tiers),
            timeout_s=timeout,
            oauth=oauth,
            delay=delay,
            echo=echo,
        )
    )


def summary_json(report: SmokeReport) -> str:
    """A machine-readable summary, for CI or a second pair of eyes."""
    return json.dumps(
        {
            "marker": report.marker,
            "passed": report.passed,
            "failed": report.failures,
            "skipped": report.skipped,
            "uncovered": report.uncovered,
            "connection_error": report.connection_error,
            "calls": [
                {
                    "tool": outcome.step.tool,
                    "step": outcome.step.name,
                    "status": outcome.status,
                    "detail": outcome.detail,
                    "ms": round(outcome.seconds * 1000),
                }
                for outcome in report.outcomes
            ],
        },
        indent=2,
    )
