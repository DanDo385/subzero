"""Tool usage: every call is counted, and the report names the unused tools."""

from __future__ import annotations

from subzero.usage import collect


async def test_tool_calls_are_counted_and_unused_tools_listed(mcp_client, services) -> None:
    await mcp_client.call_tool("context_bootstrap", {})
    await mcp_client.call_tool("project_list", {})
    bad = await mcp_client.call_tool(
        "project_get", {"project": "no-such-project"}, raise_on_error=False
    )
    assert bad.is_error

    report = await collect(
        services.db,
        days=1,
        registered=["context_bootstrap", "project_list", "retired_tool"],
    )
    stats = {stat.tool: stat for stat in report.stats}
    assert stats["context_bootstrap"].calls >= 1
    assert stats["context_bootstrap"].errors == 0
    assert stats["project_list"].calls >= 1
    assert stats["project_get"].errors >= 1
    assert report.unused == ["retired_tool"]
