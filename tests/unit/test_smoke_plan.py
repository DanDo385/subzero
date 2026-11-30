"""The smoke plan is only useful if it tracks the real tool surface.

A new tool with no step would make the smoke test look green while the tool
was never called. These two checks run without a database: every registered
tool is covered, and every step's arguments satisfy the schema the server
advertises.
"""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

from fastmcp import FastMCP
from fastmcp.server.providers.base import Provider
from jsonschema import Draft202012Validator

from subzero.mcp import register_all
from subzero.smoke import State, plan

#: Values the dependent steps expect from earlier steps. UUIDs are only
#: strings here: schema validation does not need rows to exist.
DUMMY_VALUES = {
    "memory": "00000000-0000-4000-8000-000000000001",
    "session": "00000000-0000-4000-8000-000000000002",
    "project": "smoke-project",
    "task": "00000000-0000-4000-8000-00000000000b",
    "artifact": "00000000-0000-4000-8000-000000000003",
    "note_reclassify": "00000000-0000-4000-8000-000000000004",
    "review_approve": "00000000-0000-4000-8000-000000000005",
    "review_dismiss": "00000000-0000-4000-8000-000000000006",
    "review_reclassify": "00000000-0000-4000-8000-000000000007",
    "draft": "00000000-0000-4000-8000-000000000008",
    "cli_job": "00000000-0000-4000-8000-000000000009",
    "upload_artifact_id": "00000000-0000-4000-8000-00000000000a",
    "upload_relative_path": "upload.txt",
    "upload_sha256": "0" * 64,
}


def _tools() -> list:
    """The raw registered surface: services stubbed, and no auth to filter on."""
    mcp = FastMCP(name="smoke-plan")
    register_all(mcp, MagicMock())  # type: ignore[arg-type]
    return asyncio.run(Provider.list_tools(mcp))


def test_plan_covers_every_registered_tool() -> None:
    offered = {tool.name for tool in _tools()}
    planned = {step.tool for step in plan("smoke-test")}
    assert offered == planned, (
        f"no smoke step for: {sorted(offered - planned)}; "
        f"step for an unregistered tool: {sorted(planned - offered)}"
    )


def test_plan_has_no_accidental_duplicate_steps() -> None:
    names = [step.name for step in plan("smoke-test")]
    assert len(names) == len(set(names)), (
        "each tool may have several steps only when every one has its own label"
    )


def test_plan_arguments_validate_against_the_advertised_schemas() -> None:
    state = State(marker="smoke-test", values=dict(DUMMY_VALUES))
    tools = {tool.name: tool for tool in _tools()}
    problems: list[str] = []
    for step in plan("smoke-test"):
        args = step.args(state) if callable(step.args) else step.args
        try:
            Draft202012Validator(tools[step.tool].parameters).validate(args)
        except Exception as exc:  # jsonschema's ValidationError, named per step
            problems.append(f"{step.name}: {exc}")
    assert problems == [], "\n".join(problems)
