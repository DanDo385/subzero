"""The CLI tools' four hops: listing, per-caller honesty, host gate, job hand-back.

The 2026-11-28 report was a Claude client whose tools/list lacked run_cli_on_mbp
and cli_job_on_mbp while the server instructions told it to call them. Both halves
are tested here through real MCP: a policy that does not grant `cli:run` must hide
the tools *and* stop advertising them, and a server that is not the Mac must hide
them too rather than list a tool that can only refuse.
"""

from __future__ import annotations

import pytest
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.exceptions import ToolError

from conftest import requires_db
from subzero.auth import scopes
from subzero.config import Settings
from support.app import MCP_AUTH_TOKEN

pytestmark = requires_db

CLI_TOOLS = {"run_cli_on_mbp", "cli_job_on_mbp"}
CLI_ADVICE = "run_cli_on_mbp"


async def _tools(client: Client) -> set[str]:
    return {t.name for t in await client.list_tools()}


def _client(services) -> Client:
    return Client(
        StreamableHttpTransport(
            url=f"{services.settings.base_url}{services.settings.mcp_path}",
            auth=MCP_AUTH_TOKEN,
        )
    )


@pytest.fixture
def local_runner(services, tmp_path):
    """Point the in-server tmux runner at this test's dirs (what the Mac does).

    The loopback test server stands in for the Mac connector: `cli_runner=local`
    is the same path `auto` takes on Darwin, with state under the temp dir so no
    real job directory survives the test.
    """
    work = tmp_path / "work"
    work.mkdir()
    services.settings.cli_runner = "local"
    services.settings.exec_roots = [str(work)]
    services.settings.cli_runner_state_dir = str(tmp_path / "cli-runner-state")
    return work


@pytest.fixture
async def wildcard_policy_client(services, live_server: Settings):
    """A client under the deployed quickstart policy: {"*": ["*"]}.

    The `"*"` scope shorthand deliberately excludes the exec scopes
    (auth/scopes.py EXEC_SCOPES), which is the whole reason the reported
    Claude client never saw the CLI tools.
    """
    services.settings.client_scope_policy = {"*": ["*"]}
    async with _client(services) as client:
        yield client


async def test_wildcard_policy_hides_the_cli_tools(wildcard_policy_client) -> None:
    tools = await _tools(wildcard_policy_client)
    assert "context_bootstrap" in tools, "sanity: the read surface is listed"
    assert "dispatch" in tools, "sanity: agents:write comes with the wildcard"
    assert not (tools & CLI_TOOLS), f"cli:run is not granted by '*', so listing leaked: {tools}"


async def test_instructions_never_advertise_a_hidden_tool(wildcard_policy_client) -> None:
    """The reported defect: instructions named tools the caller was not given."""
    instructions = wildcard_policy_client.instructions or ""
    assert instructions, "the server must still send its base instructions"
    assert CLI_ADVICE not in instructions
    assert "cli_job_on_mbp" not in instructions


async def test_hidden_tool_cannot_be_called_even_by_name(services, live_server) -> None:
    """FastMCP hides scope-denied tools, so a direct call is an unknown tool."""
    services.settings.client_scope_policy = {"*": ["*"]}
    async with _client(services) as client:
        with pytest.raises((ToolError, Exception)) as refused:
            await client.call_tool("run_cli_on_mbp", {"command": "true"})
    assert "run_cli_on_mbp" in str(refused.value)


async def test_granted_policy_lists_the_tools_and_keeps_the_advice(
    services, live_server, local_runner
) -> None:
    services.settings.client_scope_policy = {"*": ["*", scopes.CLI_RUN]}
    async with _client(services) as client:
        tools = await _tools(client)
        instructions = client.instructions or ""

    assert tools >= CLI_TOOLS, tools
    assert CLI_ADVICE in instructions


async def test_run_and_long_job_hand_back(services, live_server, local_runner) -> None:
    """Hops 3 and 4 over the real transport: exit code, host, cwd, then job id."""
    services.settings.client_scope_policy = {"*": ["*", scopes.CLI_RUN]}
    async with _client(services) as client:
        # Default wait: the echo must finish inside the same call.
        quick = await client.call_tool("run_cli_on_mbp", {"command": "echo smoke && pwd"})
        assert not quick.is_error, quick.content
        done = quick.structured_content
        assert done["status"] == "done"
        assert done["exit_code"] == 0
        assert "smoke" in str(done["stdout"])
        assert done["host"]
        assert done["cwd"] == str(local_runner.resolve())

        # Now shorten the hand-back wait so a 3-second sleep must return a job id.
        services.settings.cli_runner_sync_wait_s = 0.5
        slow = await client.call_tool(
            "run_cli_on_mbp", {"command": "sleep 3 && echo late", "timeout_s": 10}
        )
        assert not slow.is_error, slow.content
        running = slow.structured_content
        assert running["status"] == "running", running
        job_id = str(running["job_id"])

        import asyncio

        result: dict[str, object] = running
        for _ in range(40):
            read = await client.call_tool("cli_job_on_mbp", {"job_id": job_id})
            assert not read.is_error, read.content
            result = read.structured_content
            if result["status"] != "running":
                break
            await asyncio.sleep(0.5)

    assert result["status"] == "done", result
    assert result["exit_code"] == 0
    assert "late" in str(result["stdout"])


async def test_a_non_mac_server_hides_tools_it_cannot_run(services, live_server) -> None:
    """`cli_runner=off` is what the Vercel/Linux process effectively is.

    Listing a tool whose every call raises "This process is not the Mac CLI
    runner" costs the model a failed call; the surface should say what this
    process can actually do.
    """
    services.settings.cli_runner = "off"
    services.settings.client_scope_policy = {"*": ["*", scopes.CLI_RUN]}
    async with _client(services) as client:
        tools = await _tools(client)
        instructions = client.instructions or ""

    assert not (tools & CLI_TOOLS), tools
    assert CLI_ADVICE not in instructions


async def test_exec_scopes_are_named_not_wildcarded() -> None:
    """Guard the rule the whole design rests on, so a policy edit cannot drift."""
    assert scopes.CLI_RUN in scopes.EXEC_SCOPES
    assert scopes.CLI_RUN not in scopes.WILDCARD_SCOPES
    granted = scopes.resolve_client_scopes({"*": ["*"]}, client_id=None, app="claude")
    assert scopes.CLI_RUN not in granted
    named = scopes.resolve_client_scopes(
        {"mbp-connector": ["*", scopes.CLI_RUN]}, client_id="mbp-connector", app=None
    )
    assert scopes.CLI_RUN in named
