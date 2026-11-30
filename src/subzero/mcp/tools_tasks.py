"""Tasks: project next steps and standalone todos, readable and writable.

A task app other than Obsidian talks to these tools directly. The table is the
same one checkpoints and projects use, so a todo added here shows up in
``project_get`` and a checkpoint task shows up in ``task_list``.
"""

from __future__ import annotations

from datetime import date
from typing import Annotated
from uuid import UUID

from fastmcp import FastMCP
from fastmcp.server.auth import require_scopes
from pydantic import Field

from subzero.audit.service import AuditService
from subzero.auth import scopes
from subzero.auth.principal import current_principal
from subzero.homes import Home
from subzero.projects.service import ProjectService
from subzero.tasks import TaskService


def register(
    mcp: FastMCP, *, audit: AuditService, projects: ProjectService, tasks: TaskService
) -> None:
    @mcp.tool(
        name="task_list",
        tags={"tasks", "read"},
        auth=require_scopes(scopes.TASKS_READ),
        annotations={
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    )
    async def task_list(
        status: Annotated[
            str | None,
            Field(description="open, blocked, done, dropped, all, or null for every status."),
        ] = "open",
        project: Annotated[
            str | None, Field(description="Only this project (slug or name).")
        ] = None,
        home: Annotated[Home | None, Field(description="Only tasks filed under this home.")] = None,
        limit: Annotated[int, Field(ge=1, le=200, description="Maximum tasks to return.")] = 50,
    ) -> list[dict]:
        """The task list: what is unfinished, open first.

        Use for a todo app, a daily review, or "what is left on this project".
        A task with no project is a standalone todo. Order is open, blocked,
        then finished; higher priority and earlier due date first.
        """
        return await tasks.list(
            status=status,
            project_id=await projects.resolve(project),
            home=home,
            limit=limit,
        )

    @mcp.tool(
        name="task_add",
        tags={"tasks", "write"},
        auth=require_scopes(scopes.TASKS_WRITE),
        annotations={
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    )
    async def task_add(
        text: Annotated[str, Field(description="The next step, as the user would say it.")],
        project: Annotated[
            str | None, Field(description="Project slug or name; omit for a standalone todo.")
        ] = None,
        home: Annotated[
            Home | None, Field(description="Where it belongs when it is not a project.")
        ] = None,
        priority: Annotated[
            int, Field(ge=0, le=10, description="Higher is more urgent. Usually 0.")
        ] = 0,
        due_date: Annotated[date | None, Field(description="When it should be done.")] = None,
        notes: Annotated[str | None, Field(description="Optional detail beyond the text.")] = None,
    ) -> dict:
        """Add one task. Same text in the same project is not duplicated.

        A standalone todo has no project and no cross-conversation dedup:
        adding it twice creates two tasks. Call task_list first when you are
        not sure it already exists.
        """
        principal = current_principal()
        task, created = await tasks.add(
            text=text,
            project_id=await projects.resolve(project),
            home=home,
            priority=priority,
            due_date=due_date,
            notes=notes,
            source_provider=principal.provider if principal.provider != "unknown" else None,
        )
        await audit.record(
            tool="task_add",
            action="create" if created else "update",
            object_type="task",
            object_id=UUID(task["id"]),
            principal=principal,
        )
        return {"task": task, "created": created}

    @mcp.tool(
        name="task_update",
        tags={"tasks", "write"},
        auth=require_scopes(scopes.TASKS_WRITE),
        annotations={
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    )
    async def task_update(
        task_id: Annotated[UUID, Field(description="The task's id, from task_list or task_add.")],
        text: Annotated[str | None, Field(description="Replacement text.")] = None,
        status: Annotated[str | None, Field(description="open, blocked, done or dropped.")] = None,
        priority: Annotated[int | None, Field(ge=0, le=10, description="New priority.")] = None,
        due_date: Annotated[date | None, Field(description="New due date.")] = None,
        notes: Annotated[str | None, Field(description="Replacement notes.")] = None,
        home: Annotated[Home | None, Field(description="Move it to this home.")] = None,
        project: Annotated[str | None, Field(description="Move it to this project.")] = None,
    ) -> dict:
        """Change one task: complete it, reopen it, retitle it, move it.

        Omitted fields keep their value. ``status="done"`` stamps the
        completion time; any other status clears it. ``status="dropped"``
        retires the task without deleting the row, so history stays readable.
        """
        task = await tasks.update(
            task_id,
            text=text,
            status=status,
            priority=priority,
            due_date=due_date,
            notes=notes,
            home=home,
            project_id=await projects.resolve(project),
        )
        await audit.record(
            tool="task_update",
            action="update",
            object_type="task",
            object_id=task_id,
            principal=current_principal(),
        )
        return {"task": task}
