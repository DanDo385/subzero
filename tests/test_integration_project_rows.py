"""Project rows are cached briefly and invalidated on membership change."""

from __future__ import annotations

from conftest import requires_db
from subzero.db.pool import total_statements

pytestmark = requires_db


async def test_second_list_comes_from_cache(services) -> None:
    await services.projects.create(name="Cache Me")
    await services.projects.list_rows()
    before = total_statements()
    first = await services.projects.list_rows()
    assert total_statements() == before  # no statement ran
    assert [r["slug"] for r in first] == ["cache-me"]


async def test_create_invalidates(services) -> None:
    await services.projects.create(name="Cache Me")
    assert [r["slug"] for r in await services.projects.list_rows()] == ["cache-me"]
    await services.projects.create(name="Another")
    assert {r["slug"] for r in await services.projects.list_rows()} == {"cache-me", "another"}


async def test_update_invalidates(services) -> None:
    await services.projects.create(name="Cache Me")
    await services.projects.list_rows()
    await services.projects.update("cache-me", status="paused")
    by_slug = {r["slug"]: r["status"] for r in await services.projects.list_rows()}
    assert by_slug["cache-me"] == "paused"
