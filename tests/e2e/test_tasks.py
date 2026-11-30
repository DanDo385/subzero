"""Task tools: the direct surface a todo app uses instead of Obsidian."""

from __future__ import annotations


async def test_task_lifecycle(mcp_client) -> None:
    added = await mcp_client.call_tool("task_add", {"text": "Ship the task tools"})
    task = added.data["task"]
    assert added.data["created"] is True
    assert task["status"] == "open"
    assert task["project"] is None

    done = await mcp_client.call_tool(
        "task_update", {"task_id": task["id"], "status": "done"}
    )
    assert done.data["task"]["status"] == "done"

    open_tasks = await mcp_client.call_tool("task_list", {"status": "open"})
    assert task["id"] not in {row["id"] for row in open_tasks.data}
    finished = await mcp_client.call_tool("task_list", {"status": "done"})
    assert task["id"] in {row["id"] for row in finished.data}


async def test_task_on_a_project_is_filtered_by_project(mcp_client) -> None:
    created = await mcp_client.call_tool(
        "project_create", {"name": "Task tools"}
    )
    slug = created.data.slug
    await mcp_client.call_tool(
        "task_add", {"text": "Wire the board", "project": slug, "priority": 3}
    )
    listed = await mcp_client.call_tool("task_list", {"project": slug})
    assert [row["text"] for row in listed.data] == ["Wire the board"]
    assert listed.data[0]["project"] == slug


async def test_unknown_status_is_refused(mcp_client) -> None:
    result = await mcp_client.call_tool(
        "task_list", {"status": "someday"}, raise_on_error=False
    )
    assert result.is_error
    assert "status must be one of" in result.content[0].text
