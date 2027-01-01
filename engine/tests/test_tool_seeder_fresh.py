"""Executable startup contracts against an in-memory catalog/assignment store, then against real PostgreSQL."""

import importlib
import json
import sys
from collections.abc import AsyncGenerator, Mapping, Sequence
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import asdict
from uuid import UUID, uuid4

import httpx
import pytest

from app.api import tools
from app.config import get_settings
from app.core.domain.users import UserRole
from app.core.json_types import JsonObject
from app.core.security import decrypt_data, encrypt_data
from app.dao.tool_dao import ManagedMCPCatalog, tool_dao
from app.db.connection import DbConnection
from app.db.errors import DbError
from app.records.tool import ToolRecord
from app.records.user import UserRecord
from app.services import mcp_client, resource_discovery, tool_seeder
from app.services.agent_tool_exec import mcp_tools
from catalog_seed_fixtures import (
    CatalogDb,
    add_agent,
    boot_twice_at_once,
    catalog_db,
    recorded_statements,
    row_versions,
)
from test_mcp_recovery import TOOL_RESULT, FakeMCPServer, rovo_listing

__all__ = ["catalog_db"]


class SeedStore:
    def __init__(self) -> None:
        self.tools: dict[str, ToolRecord] = {}
        self.agents = [uuid4(), uuid4()]
        self.assignments: set[tuple[UUID, UUID]] = set()
        self.updated: list[str] = []

    async def list_by_names(self, names: Sequence[str]) -> list[ToolRecord]:
        assert "send_web_message" not in names, "fresh startup must not inspect old names"
        return [self.tools[name] for name in names if name in self.tools]

    async def lock_builtin_seed(self, names: Sequence[str]) -> list[ToolRecord]:
        return await self.list_by_names(names)

    async def get(self, tool_id: UUID) -> ToolRecord | None:
        return next((row for row in self.tools.values() if row.id == tool_id), None)

    async def get_by_name(self, name: str) -> ToolRecord | None:
        return self.tools.get(name)

    async def lock_by_name(self, name: str) -> None:
        assert name in self.tools

    async def list_managed_mcp(self, catalog: ManagedMCPCatalog) -> list[ToolRecord]:
        return [row for row in self.tools.values() if row.name.startswith(catalog.name_prefix)]

    async def create(self, *, obj_in: Mapping[str, object]) -> ToolRecord:
        row = ToolRecord.from_row(
            {
                "id": uuid4(),
                "mcp_server_url": None,
                "mcp_server_name": None,
                "mcp_tool_name": None,
                **deepcopy(dict(obj_in)),
            }
        )
        assert row.name not in self.tools
        self.tools[row.name] = row
        return row

    async def update(self, *, db_obj: ToolRecord, obj_in: Mapping[str, object]) -> ToolRecord:
        assert "name" not in obj_in, "startup must not rename persisted tools"
        self.updated.append(db_obj.name)
        for key, value in obj_in.items():
            setattr(db_obj, key, deepcopy(value))
        return db_obj

    async def assign_to_every_agent(self, tool_ids: Sequence[UUID]) -> int:
        missing = {(agent, tool) for agent in self.agents for tool in tool_ids} - self.assignments
        self.assignments |= missing
        return len(missing)


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> SeedStore:
    state = SeedStore()

    @asynccontextmanager
    async def connection() -> AsyncGenerator[None]:
        yield

    monkeypatch.setattr(tool_seeder, "connection_ctx", connection)
    monkeypatch.setattr(tool_seeder, "tool_dao", state)
    monkeypatch.setattr(tool_seeder, "agent_tool_dao", state)
    return state


def canonical_tools() -> dict[str, tool_seeder.BuiltinToolDefinition]:
    tools: dict[str, tool_seeder.BuiltinToolDefinition] = {}
    for definition in tool_seeder.BUILTIN_TOOLS:
        assert tool_seeder._is_builtin_tool_definition(definition)
        tools[definition["name"]] = definition
    return tools


async def test_fresh_seed_creates_canonical_tools_and_assigns_defaults(store: SeedStore) -> None:
    # Given: an empty catalog and two existing agents.
    expected = canonical_tools()
    # When: the real startup seeder executes.
    await tool_seeder.seed_builtin_tools()
    # Then: current metadata/config is created without tenant-owned credentials.
    assert set(store.tools) == set(expected)
    assert "send_platform_message" in store.tools
    assert "send_web_message" not in store.tools
    for name, definition in expected.items():
        row = store.tools[name]
        assert row.source == row.type == "builtin"
        assert row.tenant_id is None
        for key in ("display_name", "category", "description", "icon", "parameters_schema", "config_schema", "config"):
            assert getattr(row, key) == definition[key]
    initial_defaults: dict[str, bool] = {}
    for definition in tool_seeder.BUILTIN_TOOLS:
        assert tool_seeder._is_builtin_tool_definition(definition)
        initial_defaults.setdefault(definition["name"], definition["is_default"])
    assert {name: row.is_default for name, row in store.tools.items()} == initial_defaults
    default_ids = {row.id for row in store.tools.values() if row.is_default}
    assert store.assignments == {(agent, tool) for agent in store.agents for tool in default_ids}


async def test_current_seed_rerun_preserves_ids_configs_and_assignments(store: SeedStore) -> None:
    # Given: a fresh seed already applied.
    await tool_seeder.seed_builtin_tools()
    before = {name: asdict(row) for name, row in store.tools.items()}
    assignments = store.assignments.copy()
    store.updated.clear()
    # When: startup runs again.
    await tool_seeder.seed_builtin_tools()
    # Then: no duplicate tools/grants, changed defaults or rewritten rows.
    assert {name: asdict(row) for name, row in store.tools.items()} == before
    assert store.assignments == assignments
    assert store.updated == []


async def test_seed_updates_current_metadata_and_fills_missing_config_defaults(store: SeedStore) -> None:
    # Given: an existing current tool with explicit operational config.
    await tool_seeder.seed_builtin_tools()
    row = store.tools["search_x"]
    row.description = "stale metadata"
    row.config_schema = {}
    row.parameters_schema = {}
    row.is_default = False
    row.config = {"model": "operator-selected-model"}
    store.assignments = {(agent, tool) for agent, tool in store.assignments if tool != row.id}
    # When: the current catalog is reconciled.
    await tool_seeder.seed_builtin_tools()
    # Then: metadata/default assignment is current; explicit values win.
    expected = canonical_tools()["search_x"]
    assert row.description == expected["description"]
    assert row.config_schema == expected["config_schema"]
    assert row.parameters_schema == expected["parameters_schema"]
    assert row.is_default
    assert row.config == {**expected["config"], "model": "operator-selected-model"}
    assert all((agent, row.id) in store.assignments for agent in store.agents)


@pytest.mark.parametrize(
    ("name", "model"),
    [
        ("generate_image_siliconflow", "black-forest-labs/FLUX.1-schnell"),
        ("generate_image_openai", "dall-e-3"),
        ("generate_image_google", "gemini-2.5-flash-image"),
    ],
)
async def test_seed_preserves_explicit_image_model(store: SeedStore, name: str, model: str) -> None:
    # Given: an explicitly configured current provider tool.
    await tool_seeder.seed_builtin_tools()
    config: JsonObject = {"model": model, "api_key": "", "base_url": ""}
    store.tools[name].config = config.copy()
    # When: startup reconciles the catalog.
    await tool_seeder.seed_builtin_tools()
    # Then: model preferences are not treated as an upgrade marker.
    assert store.tools[name].config == config


ROVO = "atlassian_rovo"
# A key saved while the engine had another SECRET_KEY: it does not decrypt any more.
FOREIGN_KEY = encrypt_data("db-key", "another-secret")
ADMIN = UserRecord(id=uuid4(), role=UserRole.PLATFORM_ADMIN)


@pytest.fixture
def rovo(store: SeedStore, monkeypatch: pytest.MonkeyPatch) -> FakeMCPServer:
    """A fake Rovo server, with ``store`` behind the refresh, the admin tool routes and the tool runner too."""
    monkeypatch.delenv("ATLASSIAN_API_KEY", raising=False)
    server = FakeMCPServer()
    monkeypatch.setattr(mcp_client, "public_http_client", server.factory)
    monkeypatch.setattr(resource_discovery, "connection_ctx", tool_seeder.connection_ctx)
    for method in ("get", "get_by_name", "lock_by_name", "list_by_names", "list_managed_mcp", "create", "update"):
        monkeypatch.setattr(tool_dao, method, getattr(store, method))
    return server


async def save_rovo_key(store: SeedStore, key: str) -> None:
    """Save the platform key as an admin does."""
    _ = await tools.update_tool(store.tools[ROVO].id, tools.ToolUpdate(config={"api_key": key}), ADMIN)


def encrypted_key(row: ToolRecord) -> str:
    """The key ``row`` holds encrypted; a key in plain text fails here."""
    stored = row.config["api_key"]
    assert isinstance(stored, str)
    return decrypt_data(stored, get_settings().SECRET_KEY)


@pytest.mark.parametrize(
    "before",
    [
        None,
        {"region": "eu"},
        {"api_key": "", "region": "eu"},
        {"api_key": "env-key", "region": "eu"},
        {"api_key": "env-\nkey", "region": "eu"},
    ],
    ids=["no-row", "no-key", "empty-key", "same-key-in-plain-text", "same-key-in-plain-text-with-a-line-break"],
)
async def test_the_env_rovo_key_is_stored_encrypted_once(
    store: SeedStore, rovo: FakeMCPServer, monkeypatch: pytest.MonkeyPatch, before: JsonObject | None
) -> None:
    # Given: a key in the environment, and a config row without it or with it in plain text.
    if before is not None:
        await tool_seeder.seed_atlassian_rovo_config()
        store.tools[ROVO].config = dict(before)
    monkeypatch.setenv("ATLASSIAN_API_KEY", " env-\nkey\n")
    # When: startup seeds the row.
    await tool_seeder.seed_atlassian_rovo_config()
    # Then: the row holds the key encrypted and keeps its other values, and readers get the key itself.
    row = store.tools[ROVO]
    assert encrypted_key(row) == "env-key"
    assert row.config == {**(before or {}), "api_key": row.config["api_key"]}
    assert await tool_seeder.get_atlassian_api_key() == "env-key"
    # And: the next start writes nothing.
    store.updated.clear()
    await tool_seeder.seed_atlassian_rovo_config()
    assert store.updated == []


@pytest.mark.parametrize(
    ("stored", "read"),
    [
        (encrypt_data(" db-key\n", get_settings().SECRET_KEY), "db-key"),
        ("db-key", "db-key"),
        (FOREIGN_KEY, FOREIGN_KEY),
    ],
    ids=["encrypted", "plain-text", "encrypted-under-another-secret"],
)
async def test_a_stored_rovo_key_wins_over_the_env_key_and_is_never_read_as_missing(
    store: SeedStore, rovo: FakeMCPServer, monkeypatch: pytest.MonkeyPatch, stored: str, read: str
) -> None:
    # Given: a stored platform key and another one in the environment.
    await tool_seeder.seed_atlassian_rovo_config()
    store.tools[ROVO].config = {"api_key": stored}
    monkeypatch.setenv("ATLASSIAN_API_KEY", "env-key")
    # When: startup seeds the row.
    await tool_seeder.seed_atlassian_rovo_config()
    # Then: the row is untouched, and its key is read decrypted, or as stored when it does not decrypt.
    assert store.tools[ROVO].config == {"api_key": stored}
    assert await tool_seeder.get_atlassian_api_key() == read


async def test_a_rovo_key_an_admin_saves_lists_and_runs_the_platform_tools_and_is_shown_masked(
    store: SeedStore, rovo: FakeMCPServer
) -> None:
    # Given: the platform key an admin saved.
    await tool_seeder.seed_atlassian_rovo_config()
    await save_rovo_key(store, "key-one")
    sent: list[str | None] = []
    rovo.queue("tools/list", rovo_listing("getJiraIssue", keys=sent))

    async def run(request: httpx.Request) -> httpx.Response:
        sent.append(request.headers.get("authorization"))
        return rovo.default(request)

    rovo.queue("tools/call", run)
    # When: a refresh publishes the inventory and one of its tools runs.
    await resource_discovery.refresh_atlassian_rovo_tools()
    answer = await mcp_tools._execute_mcp_tool("atlassian_rovo_getJiraIssue", {})
    # Then: both requests carried the key itself, and the published row holds it encrypted.
    assert answer == TOOL_RESULT
    assert sent == ["Bearer key-one", "Bearer key-one"]
    assert encrypted_key(store.tools["atlassian_rovo_getJiraIssue"]) == "key-one"
    # And: the admin tool list shows only its last characters.
    listed = await tools._catalog_responses(ADMIN, None, list(store.tools.values()))
    assert {tool["name"]: tool["config"] for tool in listed} == {
        ROVO: {"api_key": "****-one"},
        "atlassian_rovo_getJiraIssue": {"api_key": "****-one"},
    }


@pytest.mark.parametrize("stored", ["plain-key", FOREIGN_KEY], ids=["plain-text", "encrypted-under-another-secret"])
async def test_the_admin_list_shows_a_key_it_cannot_decrypt_masked_beside_the_other_tools(
    store: SeedStore, rovo: FakeMCPServer, stored: str
) -> None:
    # Given: a tool whose stored key does not decrypt, and one whose key does.
    await tool_seeder.seed_atlassian_rovo_config()
    await save_rovo_key(store, "key-one")
    rovo.queue("tools/list", rovo_listing("getJiraIssue"))
    await resource_discovery.refresh_atlassian_rovo_tools()
    store.tools["atlassian_rovo_getJiraIssue"].config = {"api_key": stored}
    # When: an admin lists the tools.
    listed = await tools._catalog_responses(ADMIN, None, list(store.tools.values()))
    # Then: both are there, and neither shows its key.
    assert {tool["name"]: tool["config"] for tool in listed} == {
        ROVO: {"api_key": "****-one"},
        "atlassian_rovo_getJiraIssue": {"api_key": f"****{stored[-4:]}"},
    }


async def test_a_rovo_refresh_rewrites_only_rows_that_do_not_hold_the_current_key_encrypted(
    store: SeedStore, rovo: FakeMCPServer
) -> None:
    async def refresh(description: str = "") -> list[str]:
        """The rows a refresh of the same two tools rewrites."""
        store.updated.clear()
        rovo.queue("tools/list", rovo_listing("getPage", "getJiraIssue", description=description))
        await resource_discovery.refresh_atlassian_rovo_tools()
        return store.updated

    # Given: an inventory published under the platform key.
    await tool_seeder.seed_atlassian_rovo_config()
    await save_rovo_key(store, "key-one")
    _ = await refresh()
    page, issue = store.tools["atlassian_rovo_getPage"], store.tools["atlassian_rovo_getJiraIssue"]
    published = [dict(page.config), dict(issue.config)]
    # When / Then: the same listing writes nothing, also after the same key was saved again.
    assert await refresh() == []
    await save_rovo_key(store, "key-one")
    assert await refresh() == []
    # When / Then: a new description rewrites the row and keeps its stored key.
    assert await refresh(" v2") == [page.name, issue.name]
    assert [page.config, issue.config] == published
    # When / Then: a row that holds the key in plain text gets it encrypted, once.
    page.config = {"api_key": "key-one"}
    assert await refresh(" v2") == [page.name]
    assert encrypted_key(page) == "key-one"
    assert await refresh(" v2") == []
    # When / Then: a row that holds more than the key gets a config of the key alone.
    page.config = {**page.config, "region": "eu"}
    assert await refresh(" v2") == [page.name]
    assert (list(page.config), encrypted_key(page)) == (["api_key"], "key-one")
    # When / Then: another platform key reaches every row.
    await save_rovo_key(store, "key-two")
    assert await refresh(" v2") == [page.name, issue.name]
    assert [encrypted_key(page), encrypted_key(issue)] == ["key-two", "key-two"]


@pytest.mark.parametrize(("saved_meanwhile", "published"), [("key-two", False), ("key-one", True)])
async def test_a_rovo_listing_is_published_only_while_the_key_that_listed_it_is_current(
    store: SeedStore, rovo: FakeMCPServer, saved_meanwhile: str, published: bool
) -> None:
    # Given: a saved platform key, and an admin who saves a key while the listing is in flight.
    await tool_seeder.seed_atlassian_rovo_config()
    await save_rovo_key(store, "key-one")

    async def save_then_list(request: httpx.Request) -> httpx.Response:
        await save_rovo_key(store, saved_meanwhile)
        return await rovo_listing("getJiraIssue")(request)

    rovo.queue("tools/list", save_then_list)
    # When: the listing answers.
    await resource_discovery.refresh_atlassian_rovo_tools()
    # Then: another key discards it; the same key, although encrypted anew, does not.
    assert ("atlassian_rovo_getJiraIssue" in store.tools) is published


def test_seeder_import_does_not_require_legacy_tenant_config_migration(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given: migration-only tenant config APIs are unavailable.
    monkeypatch.setitem(sys.modules, "app.services.tool_config", None)
    # When: startup orchestration is imported again.
    importlib.reload(tool_seeder)
    # Then: fresh startup has no migration dependency on tenant config APIs.
    assert callable(tool_seeder.seed_builtin_tools)
    assert not hasattr(tool_seeder, "tenant_dao")


async def tool_row(db: DbConnection, name: str) -> dict[str, object]:
    row = await db.fetchone(
        "SELECT id, is_default, config, description FROM tools WHERE name = %(name)s", {"name": name}
    )
    assert row is not None
    return row


async def test_an_unchanged_boot_reads_the_tool_catalog_once_and_writes_nothing(catalog_db: CatalogDb) -> None:
    # Given: an agent and a catalog an earlier boot seeded.
    _ = await add_agent(catalog_db.db)
    await tool_seeder.seed_builtin_tools()
    before = await row_versions(catalog_db.db)
    # When: the next boot reconciles it.
    with recorded_statements() as log:
        await tool_seeder.seed_builtin_tools()
    # Then: one read, no write, and every tool and grant keeps its version.
    assert len(log.statements) == 1
    assert log.writes == []
    assert await row_versions(catalog_db.db) == before


async def test_a_new_default_is_written_and_granted_set_wise_keeping_operator_choices(catalog_db: CatalogDb) -> None:
    # Given: a seeded catalog where a synced default tool lost its flag, one agent lost its grant and another agent
    # disabled it, an operator cleared a non-synced default flag and chose a model for an image tool.
    db = catalog_db.db
    granted, disabled = await add_agent(db), await add_agent(db)
    await tool_seeder.seed_builtin_tools()
    search_x = (await tool_row(db, "search_x"))["id"]
    await db.execute("UPDATE tools SET is_default = FALSE WHERE id = %(id)s", {"id": search_x})
    await db.execute(
        "DELETE FROM agent_tools WHERE tool_id = %(t)s AND agent_id = %(a)s", {"t": search_x, "a": granted}
    )
    await db.execute(
        "UPDATE agent_tools SET enabled = FALSE WHERE tool_id = %(t)s AND agent_id = %(a)s",
        {"t": search_x, "a": disabled},
    )
    await db.execute("UPDATE tools SET is_default = FALSE WHERE name = 'list_files'")
    operator_config = {**canonical_tools()["generate_image_openai"]["config"], "model": "operator-model"}
    await db.execute(
        "UPDATE tools SET config = %(config)s::json WHERE name = 'generate_image_openai'",
        {"config": json.dumps(operator_config)},
    )
    before = await row_versions(db)
    # When
    with recorded_statements() as log:
        await tool_seeder.seed_builtin_tools()
    # Then: one tool row and one set-wise grant are written; the disabled grant and the operator choices stay.
    after = await row_versions(db)
    assert log.write_targets == ["INSERT INTO agent_tools", "UPDATE tools"]
    assert len(log.statements) <= 5
    assert len(before["tools"] - after["tools"]) == 1
    assert before["agent_tools"] < after["agent_tools"]
    assert len(after["agent_tools"] - before["agent_tools"]) == 1
    assert (await tool_row(db, "search_x"))["is_default"] is True
    assert (await tool_row(db, "list_files"))["is_default"] is False
    assert (await tool_row(db, "generate_image_openai"))["config"] == operator_config
    grants = await db.fetchall(
        "SELECT agent_id, enabled FROM agent_tools WHERE tool_id = %(t)s ORDER BY enabled", {"t": search_x}
    )
    assert grants == [{"agent_id": disabled, "enabled": False}, {"agent_id": granted, "enabled": True}]


async def test_two_first_boots_at_once_converge_without_duplicate_tools_or_grants(catalog_db: CatalogDb) -> None:
    # Given: an agent and an empty catalog.
    db = catalog_db.db
    agent = await add_agent(db)
    # When: two replicas seed it together.
    await boot_twice_at_once(catalog_db, ("tools", "agent_tools"), tool_seeder.seed_builtin_tools)
    # Then: both succeed, every tool exists once and the agent holds each default once.
    names = [str(row["name"]) for row in await db.fetchall("SELECT name FROM tools")]
    assert sorted(names) == sorted(canonical_tools())
    grants = await db.fetchall(
        "SELECT t.name, count(*) AS grants FROM agent_tools a JOIN tools t ON t.id = a.tool_id "
        "WHERE a.agent_id = %(agent)s GROUP BY t.name",
        {"agent": agent},
    )
    assert {str(row["name"]): row["grants"] for row in grants} == {
        name: 1 for name, definition in canonical_tools().items() if definition["is_default"]
    }


async def test_a_failed_reconciliation_leaves_the_previous_tool_catalog(
    catalog_db: CatalogDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given: a seeded catalog with one stale tool, and a definition set whose new tool PostgreSQL rejects.
    db = catalog_db.db
    _ = await add_agent(db)
    await tool_seeder.seed_builtin_tools()
    await db.execute("UPDATE tools SET description = 'stale' WHERE name = 'search_x'")
    before = await row_versions(db)
    rejected: tool_seeder.BuiltinToolDefinition = {**canonical_tools()["search_x"], "name": "x" * 101}
    monkeypatch.setattr(tool_seeder, "BUILTIN_TOOLS", [*tool_seeder.BUILTIN_TOOLS, rejected])
    # When
    with pytest.raises(DbError):
        await tool_seeder.seed_builtin_tools()
    # Then: the stale row was not half-updated: the catalog and grants are exactly as before.
    assert await row_versions(db) == before
    assert (await tool_row(db, "search_x"))["description"] == "stale"
