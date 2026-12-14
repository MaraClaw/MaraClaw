"""Folder-only agent template catalog."""

from uuid import UUID, uuid4

import pytest

from app.db.connection import DbConnection
from app.db.errors import DbError
from app.services import storage, template_seeder
from catalog_seed_fixtures import (
    CatalogDb,
    add_agent,
    boot_twice_at_once,
    catalog_db,
    recorded_statements,
    row_versions,
)

__all__ = ["catalog_db"]

_RETIRED_PYTHON_NAMES = frozenset(
    {
        "Project Manager",
        "Designer",
        "Product Intern",
        "Market Researcher",
    }
)
ROLE = "Chief of Staff"


def test_seeder_loads_only_folder_templates() -> None:
    templates = template_seeder._load_folder_templates()
    names = {template["name"] for template in templates}

    assert not hasattr(template_seeder, "DEFAULT_TEMPLATES")
    assert len(templates) == 22
    assert names.isdisjoint(_RETIRED_PYTHON_NAMES)
    assert ROLE in names
    assert all(template["soul_template"] for template in templates)


async def builtin_names(db: DbConnection) -> list[str]:
    rows = await db.fetchall("SELECT name FROM agent_templates WHERE is_builtin ORDER BY name")
    return [str(row["name"]) for row in rows]


async def template_of(db: DbConnection, agent_id: UUID) -> object:
    return await db.fetchval("SELECT template_id FROM agents WHERE id = %(id)s", {"id": agent_id})


async def test_an_unchanged_boot_reads_the_builtins_once_and_writes_nothing(catalog_db: CatalogDb) -> None:
    # Given: a catalog an earlier boot seeded.
    await template_seeder.seed_agent_templates()
    before = await row_versions(catalog_db.db)
    # When: the next boot reconciles it.
    with recorded_statements() as log:
        await template_seeder.seed_agent_templates()
    # Then: one read, no write, and every row keeps its version.
    assert len(log.statements) == 1
    assert log.writes == []
    assert await row_versions(catalog_db.db) == before


async def test_a_changed_builtin_is_the_only_row_written(catalog_db: CatalogDb) -> None:
    # Given: a seeded catalog where one built-in role differs from its folder.
    db = catalog_db.db
    await template_seeder.seed_agent_templates()
    await db.execute("UPDATE agent_templates SET description = 'stale' WHERE name = %(name)s", {"name": ROLE})
    before = await row_versions(db)
    # When
    with recorded_statements() as log:
        await template_seeder.seed_agent_templates()
    # Then: that one row is updated from the folder and no other row is rewritten.
    after = await row_versions(db)
    assert log.write_targets == ["UPDATE agent_templates"]
    assert len(log.statements) <= 4
    assert len(before["agent_templates"] - after["agent_templates"]) == 1
    assert {table: rows for table, rows in after.items() if table != "agent_templates"} == {
        table: rows for table, rows in before.items() if table != "agent_templates"
    }
    seeded = next(t for t in template_seeder._load_folder_templates() if t["name"] == ROLE)
    stored = await db.fetchval("SELECT description FROM agent_templates WHERE name = %(name)s", {"name": ROLE})
    assert stored == seeded["description"]


async def test_renamed_and_retired_builtins_detach_agents_and_leave_custom_templates(
    catalog_db: CatalogDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given: a built-in under a name its folder no longer uses (a rename) and a retired built-in, each with an agent,
    # and a custom template that shares the current role name, with its own agent.
    db = catalog_db.db
    await template_seeder.seed_agent_templates()
    renamed_id = await db.fetchval(
        "UPDATE agent_templates SET name = 'Chief of Staff (old)' WHERE name = %(name)s RETURNING id", {"name": ROLE}
    )
    assert isinstance(renamed_id, UUID)
    retired_id, custom_id = uuid4(), uuid4()
    for template_id, name, builtin in ((retired_id, "Project Manager", True), (custom_id, ROLE, False)):
        await db.execute(
            "INSERT INTO agent_templates (id, name, description, icon, category, soul_template, default_skills, "
            "default_mcp_servers, capability_bullets, is_builtin) VALUES (%(id)s, %(name)s, 'ours', 'x', 'office', "
            "'# ours', '[]', '[]', '[]', %(builtin)s)",
            {"id": template_id, "name": name, "builtin": builtin},
        )
    renamed_agent = await add_agent(db, template_id=renamed_id)
    retired_agent = await add_agent(db, template_id=retired_id)
    custom_agent = await add_agent(db, template_id=custom_id)
    custom_version = await db.fetchval("SELECT xmin::text FROM agent_templates WHERE id = %(id)s", {"id": custom_id})

    def no_workspace() -> object:
        raise AssertionError("the template seeder must not touch workspace storage")

    monkeypatch.setattr(storage, "get_storage_backend", no_workspace)
    # When
    with recorded_statements() as log:
        await template_seeder.seed_agent_templates()
    # Then: the stale built-ins are gone with their agents detached, the role is a built-in again under its current
    # name, and the custom template and its agent are untouched; nothing else is written.
    assert await builtin_names(db) == sorted(t["name"] for t in template_seeder._load_folder_templates())
    assert await template_of(db, renamed_agent) is None
    assert await template_of(db, retired_agent) is None
    assert await template_of(db, custom_agent) == custom_id
    custom = await db.fetchone(
        "SELECT xmin::text AS version, is_builtin, description FROM agent_templates WHERE id = %(id)s",
        {"id": custom_id},
    )
    assert custom == {"version": custom_version, "is_builtin": False, "description": "ours"}
    assert log.write_targets == [
        "DELETE FROM agent_templates",
        "DELETE FROM agent_templates",
        "INSERT INTO agent_templates",
        "UPDATE agents",
        "UPDATE agents",
    ]


async def test_two_first_boots_at_once_create_each_role_once(catalog_db: CatalogDb) -> None:
    # When: two replicas seed an empty catalog together.
    await boot_twice_at_once(catalog_db, ("agent_templates",), template_seeder.seed_agent_templates)
    # Then: both succeed and every role exists once.
    assert await builtin_names(catalog_db.db) == sorted(t["name"] for t in template_seeder._load_folder_templates())


async def test_a_failed_reconciliation_leaves_the_previous_catalog(
    catalog_db: CatalogDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given: a seeded catalog with one stale role, and a folder set whose new role PostgreSQL rejects.
    db = catalog_db.db
    await template_seeder.seed_agent_templates()
    await db.execute("UPDATE agent_templates SET description = 'stale' WHERE name = %(name)s", {"name": ROLE})
    before = await row_versions(db)
    templates = template_seeder._load_folder_templates()
    monkeypatch.setattr(
        template_seeder, "_load_folder_templates", lambda: [*templates, {**templates[0], "name": "x" * 101}]
    )
    # When
    with pytest.raises(DbError):
        await template_seeder.seed_agent_templates()
    # Then: the stale row was not half-updated: the catalog is exactly as before.
    assert await row_versions(db) == before
