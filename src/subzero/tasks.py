"""Writes to the tasks table.

A task is a concrete next step for a project or an area, or a standalone
personal todo when it has no project. Shopping lists and errands are not
tasks; they live in the user's own apps through those apps' connectors.

Idempotency matches what list items did before the cutover: the same
normalized text is one task per project, or one per source conversation for a
task with no project. Re-adding existing text merges notes, priority and due
date into the stored row instead of creating a second one, and never reopens a
finished task.
"""

from __future__ import annotations

from datetime import date
from uuid import UUID

import asyncpg

from subzero.db.pool import Database
from subzero.errors import ConflictError, NotFoundError, ValidationError
from subzero.util import normalized_sha256

_COLUMNS = """
    project_id, text, content_sha256, notes, priority, due_date, home,
    source_provider, source_conversation_id, provenance, sensitivity
"""

_VALUES = "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10::sz_provenance,$11::sz_sensitivity)"

#: On a repeat, enrich the stored row the way list items used to be merged.
_MERGE = """
    SET notes = coalesce(EXCLUDED.notes, tasks.notes),
        priority = greatest(tasks.priority, EXCLUDED.priority),
        due_date = coalesce(EXCLUDED.due_date, tasks.due_date),
        updated_at = now()
"""

_INSERT_FOR_PROJECT = f"""
    INSERT INTO tasks ({_COLUMNS})
    {_VALUES}
    ON CONFLICT (project_id, content_sha256) WHERE project_id IS NOT NULL
    DO UPDATE {_MERGE}
    RETURNING id, (xmax = 0) AS created
"""

_INSERT_FOR_CONVERSATION = f"""
    INSERT INTO tasks ({_COLUMNS})
    {_VALUES}
    ON CONFLICT (source_conversation_id, content_sha256)
        WHERE project_id IS NULL AND source_conversation_id IS NOT NULL
    DO UPDATE {_MERGE}
    RETURNING id, (xmax = 0) AS created
"""

_INSERT_PLAIN = f"""
    INSERT INTO tasks ({_COLUMNS})
    {_VALUES}
    RETURNING id, (xmax = 0) AS created
"""


async def upsert_task(
    executor: asyncpg.Connection | Database,
    *,
    text: str,
    project_id: UUID | None = None,
    source_conversation_id: UUID | None = None,
    source_provider: str | None = None,
    provenance: str = "user_statement",
    sensitivity: str = "normal",
    notes: str | None = None,
    priority: int = 0,
    due_date: date | None = None,
    home: str | None = None,
) -> tuple[UUID, bool]:
    """Store one task. Returns (id, created); an existing twin is not duplicated.

    Pass the connection of the surrounding transaction so the task is part of
    the same all-or-nothing write as everything around it.
    """
    text = text.strip()
    if not text:
        raise ValidationError("Task text is empty.")
    if project_id is not None:
        sql = _INSERT_FOR_PROJECT
    elif source_conversation_id is not None:
        sql = _INSERT_FOR_CONVERSATION
    else:
        sql = _INSERT_PLAIN
    row = await executor.fetchrow(
        sql,
        project_id,
        text,
        normalized_sha256(text),
        notes,
        priority,
        due_date,
        home,
        source_provider,
        source_conversation_id,
        provenance,
        sensitivity,
    )
    if row is None:  # pragma: no cover - the upsert always returns a row
        raise RuntimeError("task upsert returned no row")
    return row["id"], bool(row["created"])


#: Task statuses, in the order a list should show them.
STATUSES: tuple[str, ...] = ("open", "blocked", "done", "dropped")

_SELECT = """
    SELECT t.id::text AS id, t.text, t.status, t.priority, t.due_date, t.notes,
           t.home, t.created_at, t.updated_at, t.completed_at,
           t.project_id::text AS project_id, p.slug AS project
    FROM tasks t
    LEFT JOIN projects p ON p.id = t.project_id
"""


class TaskService:
    """Read and write tasks directly: project next steps and standalone todos.

    The ``task_*`` MCP tools are the surface for an app other than Obsidian.
    Shopping lists and errands are not tasks and stay in their own apps.
    """

    def __init__(self, db: Database) -> None:
        self._db = db

    async def list(
        self,
        *,
        status: str | None = "open",
        project_id: UUID | None = None,
        home: str | None = None,
        limit: int = 50,
    ) -> list[dict]:
        if status is not None and status not in (*STATUSES, "all"):
            raise ValidationError(f"status must be one of {', '.join(STATUSES)}, all, or null.")
        rows = await self._db.fetch(
            _SELECT
            + """
            WHERE ($1::text IS NULL OR t.status = $1)
              AND ($2::uuid IS NULL OR t.project_id = $2)
              AND ($3::text IS NULL OR t.home = $3)
            ORDER BY CASE t.status WHEN 'open' THEN 0 WHEN 'blocked' THEN 1 ELSE 2 END,
                     t.priority DESC, t.due_date NULLS LAST, t.created_at DESC
            LIMIT $4
            """,
            None if status in (None, "all") else status,
            project_id,
            home,
            limit,
        )
        return [dict(row) for row in rows]

    async def get(self, task_id: UUID) -> dict:
        row = await self._db.fetchrow(_SELECT + " WHERE t.id = $1", task_id)
        if row is None:
            raise NotFoundError("No task with that id.")
        return dict(row)

    async def add(
        self,
        *,
        text: str,
        project_id: UUID | None = None,
        home: str | None = None,
        status: str = "open",
        priority: int = 0,
        due_date: date | None = None,
        notes: str | None = None,
        provenance: str = "user_statement",
        source_provider: str | None = None,
    ) -> tuple[dict, bool]:
        if status not in STATUSES:
            raise ValidationError(f"status must be one of {', '.join(STATUSES)}.")
        task_id, created = await upsert_task(
            self._db,
            text=text,
            project_id=project_id,
            home=home,
            priority=priority,
            due_date=due_date,
            notes=notes,
            provenance=provenance,
            source_provider=source_provider,
        )
        if status != "open":
            await self._db.execute(
                """
                UPDATE tasks SET status = $2,
                    completed_at = CASE WHEN $2 = 'done' THEN now() ELSE NULL END
                WHERE id = $1
                """,
                task_id,
                status,
            )
        return await self.get(task_id), created

    async def update(
        self,
        task_id: UUID,
        *,
        text: str | None = None,
        status: str | None = None,
        priority: int | None = None,
        due_date: date | None = None,
        notes: str | None = None,
        home: str | None = None,
        project_id: UUID | None = None,
    ) -> dict:
        if status is not None and status not in STATUSES:
            raise ValidationError(f"status must be one of {', '.join(STATUSES)}.")
        clean = text.strip() if text is not None else None
        if clean is not None and not clean:
            raise ValidationError("Task text is empty.")
        try:
            row = await self._db.fetchrow(
                """
                UPDATE tasks SET
                    text = coalesce($2, text),
                    content_sha256 = coalesce($3, content_sha256),
                    status = coalesce($4, status),
                    priority = coalesce($5, priority),
                    due_date = coalesce($6, due_date),
                    notes = coalesce($7, notes),
                    home = coalesce($8, home),
                    project_id = coalesce($9, project_id),
                    completed_at = CASE
                        WHEN $4 = 'done' THEN coalesce(completed_at, now())
                        WHEN $4 IS NULL THEN completed_at
                        ELSE NULL
                    END
                WHERE id = $1
                RETURNING id
                """,
                task_id,
                clean,
                normalized_sha256(clean) if clean is not None else None,
                status,
                priority,
                due_date,
                notes,
                home,
                project_id,
            )
        except asyncpg.UniqueViolationError as exc:
            raise ConflictError(
                "Another task in that project already has this text. "
                "Edit or drop that one instead of duplicating it."
            ) from exc
        if row is None:
            raise NotFoundError("No task with that id.")
        return await self.get(task_id)
