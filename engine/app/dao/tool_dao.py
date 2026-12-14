"""DAO for tools and agent_tools"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import cache
from typing import ClassVar, Final, final, override
from uuid import UUID, uuid4

from app.core.json_types import JsonObject, int_from_row, str_from_row, uuid_list_from_rows
from app.dao.base import BaseDAO
from app.dao.tool_assignment_metadata import ToolAssignmentMetadata
from app.dao.tool_catalog_page import ToolCatalogPage, ToolCatalogPosition
from app.db.types import as_jsonb
from app.records.tool import AgentToolRecord, ToolRecord

_TOOL_COLUMNS = (
    "id",
    "name",
    "display_name",
    "description",
    "type",
    "category",
    "icon",
    "parameters_schema",
    "config",
    "config_schema",
    "mcp_server_url",
    "mcp_server_name",
    "mcp_tool_name",
    "enabled",
    "is_default",
    "source",
    "tenant_id",
    "created_at",
    "updated_at",
)

_AGENT_TOOL_COLUMNS = (
    "id",
    "agent_id",
    "tool_id",
    "enabled",
    "config",
    "source",
    "installed_by_agent_id",
    "created_at",
)


# Historical builtin rows are kept in storage but are no longer catalog entries.
_VISIBLE_TOOL_ROW: Final = (
    "(tools.source <> 'builtin' OR tools.type <> 'builtin' OR tools.name = ANY(%(builtin_names)s::text[]))"
)


@dataclass(frozen=True, slots=True)
class ManagedMCPCatalog:
    """The global MCP rows one engine-managed server inventory owns, matched exactly (see ``_MANAGED_MCP_ROW``)."""

    server_name: str
    server_url: str
    name_prefix: str


# Global admin MCP rows of exactly this server name and URL, named prefix + remote tool name. NULL never matches, so
# ``(...) IS NOT TRUE`` keeps a look-alike row collectable.
_MANAGED_MCP_ROW: Final = (
    "(tools.type = 'mcp' AND tools.tenant_id IS NULL AND tools.source = 'admin'"
    " AND tools.mcp_server_name = %(catalog_server)s AND tools.mcp_server_url = %(catalog_url)s"
    " AND tools.name = %(catalog_prefix)s || tools.mcp_tool_name)"
)


# ``agent_tools.config`` is JSON, not JSONB; a non-object configuration merges as an empty one, as records read it.
_MERGE_ASSIGNMENT: Final = (
    "config = (CASE WHEN json_typeof(agent_tools.config) = 'object' THEN agent_tools.config::jsonb "
    "ELSE '{}'::jsonb END) || %(config)s"
)
_REPLACE_ASSIGNMENT: Final = "enabled = TRUE, config = %(config)s"


def _catalog_params(catalog: ManagedMCPCatalog) -> dict[str, object]:
    return {
        "catalog_server": catalog.server_name,
        "catalog_url": catalog.server_url,
        "catalog_prefix": catalog.name_prefix,
    }


def _json_scalar(value: object) -> object:
    """A column value as ``jsonb_populate_recordset`` reads it back into the column's own type."""
    return str(value) if isinstance(value, UUID) else value


def _platform_catalog(tenant_id: UUID | None) -> tuple[str, dict[str, object]]:
    """The WHERE and parameters of the platform catalog one company sees (every company when ``tenant_id`` is None)."""
    params: dict[str, object] = {"sources": ["builtin", "admin"], "builtin_names": _current_builtin_names()}
    where = f"source = ANY(%(sources)s) AND {_VISIBLE_TOOL_ROW}"
    if tenant_id is not None:
        where += " AND (tenant_id IS NULL OR tenant_id = %(tenant_id)s)"
        params["tenant_id"] = tenant_id
    return where, params


@cache
def _current_builtin_names() -> list[str]:
    # The composer imports the LLM package, which itself imports DAOs.
    from app.services.tool_definitions import BUILTIN_TOOLS

    return sorted({tool["name"] for tool in BUILTIN_TOOLS})


@final
class ToolDAO(BaseDAO[ToolRecord]):
    """DAO for the tools catalog."""

    table: ClassVar[str] = "tools"
    columns: ClassVar[tuple[str, ...]] = _TOOL_COLUMNS
    record_factory = staticmethod(ToolRecord.from_row)

    @override
    async def get(self, record_id: UUID) -> ToolRecord | None:
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM tools WHERE id = %(id)s AND {_VISIBLE_TOOL_ROW}",
                {"id": record_id, "builtin_names": _current_builtin_names()},
            )
            return self._from_row(row) if row is not None else None

    async def get_by_name(self, name: str) -> ToolRecord | None:
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM tools WHERE name = %(name)s",
                {"name": name},
            )
            return ToolRecord.from_row(row) if row is not None else None

    async def list_by_names(self, names: Sequence[str]) -> Sequence[ToolRecord]:
        if not names:
            return list[ToolRecord]()
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM tools WHERE name = ANY(%(names)s)",
                {"names": list(names)},
            )
            return [ToolRecord.from_row(row) for row in rows]

    async def create_many(self, rows: Sequence[Mapping[str, object]]) -> Sequence[ToolRecord]:
        """Insert ``rows`` in one statement, with the defaults and ids ``create`` fills; returns them in input order.

        A taken name fails the whole statement with the unique violation ``create`` raises for one row.
        """
        if not rows:
            return list[ToolRecord]()
        defaults = {column: value for column, value in self._record_defaults().items() if value is not None}
        ids = [uuid4() for _ in rows]
        prepared = [{**defaults, **row, "id": tool_id} for tool_id, row in zip(ids, rows, strict=True)]
        columns = list(dict.fromkeys(column for row in prepared for column in row if column in self.columns))
        column_sql = ", ".join(columns)
        payload = [{column: _json_scalar(row.get(column)) for column in columns} for row in prepared]
        async with self.session() as db:
            created = await db.fetchall(
                f"INSERT INTO tools ({column_sql}) SELECT {column_sql} "
                f"FROM jsonb_populate_recordset(NULL::tools, %(rows)s) RETURNING {self._select_list()}",
                {"rows": as_jsonb(payload)},
            )
        by_id = {record.id: record for record in map(ToolRecord.from_row, created)}
        return [by_id[tool_id] for tool_id in ids]

    async def refresh_mcp_server_url(self, tool_ids: Sequence[UUID], mcp_server_url: str, *, disable: bool) -> None:
        """Point every tool of ``tool_ids`` at ``mcp_server_url`` in one statement; ``disable`` also turns them off."""
        if not tool_ids:
            return
        async with self.session() as db:
            await db.execute(
                "UPDATE tools SET mcp_server_url = %(url)s, "
                "enabled = CASE WHEN %(disable)s THEN FALSE ELSE enabled END, updated_at = NOW() "
                "WHERE id = ANY(%(ids)s::uuid[])",
                {"url": mcp_server_url, "disable": disable, "ids": list(tool_ids)},
            )

    async def refresh_definitions(self, definitions: Sequence[tuple[UUID, str, Mapping[str, object]]]) -> None:
        """Set each ``(id, description, parameters_schema)`` on its tool, all in one statement."""
        if not definitions:
            return
        payload = [
            {"id": str(tool_id), "description": description, "parameters_schema": dict(schema)}
            for tool_id, description, schema in definitions
        ]
        async with self.session() as db:
            await db.execute(
                "UPDATE tools SET description = listed.description, parameters_schema = listed.parameters_schema, "
                "updated_at = NOW() FROM jsonb_populate_recordset(NULL::tools, %(rows)s) AS listed "
                "WHERE tools.id = listed.id",
                {"rows": as_jsonb(payload)},
            )

    async def lock_builtin_seed(self, names: Sequence[str]) -> Sequence[ToolRecord]:
        """Take the builtin seed lock for this transaction, then read ``names`` again with their rows locked."""
        async with self.session() as db:
            await db.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%(key)s, 0))", {"key": "maraclaw:seed:builtin-tools"}
            )
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM tools WHERE name = ANY(%(names)s) FOR NO KEY UPDATE",
                {"names": list(names)},
            )
            return [ToolRecord.from_row(row) for row in rows]

    async def get_mcp_by_mcp_tool_name(self, mcp_tool_name: str) -> ToolRecord | None:
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM tools "
                "WHERE type = 'mcp' AND mcp_tool_name = %(mcp_tool_name)s LIMIT 1",
                {"mcp_tool_name": mcp_tool_name},
            )
            return ToolRecord.from_row(row) if row is not None else None

    async def list_mcp_by_server_url(self, mcp_server_url: str) -> Sequence[ToolRecord]:
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM tools WHERE type = 'mcp' AND mcp_server_url = %(mcp_server_url)s",
                {"mcp_server_url": mcp_server_url},
            )
            return [ToolRecord.from_row(row) for row in rows]

    async def list_by_source(self, source: str) -> Sequence[ToolRecord]:
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM tools WHERE source = %(source)s",
                {"source": source},
            )
            return [ToolRecord.from_row(row) for row in rows]

    async def list_enabled_for_agent_catalog(
        self,
        *,
        agent_tenant_id: UUID | None,
        assigned_tool_ids: Sequence[UUID],
    ) -> Sequence[ToolRecord]:
        """Tools visible in the LLM catalog for an agent."""
        params: dict[str, object] = {"builtin_names": _current_builtin_names()}
        clauses = [
            "enabled IS TRUE",
            _VISIBLE_TOOL_ROW,
            "("
            " source = 'builtin'"
            " OR (source = 'admin' AND (tenant_id IS NULL"
            + (" OR tenant_id = %(tenant_id)s" if agent_tenant_id is not None else "")
            + "))"
            + (" OR id = ANY(%(assigned_ids)s)" if assigned_tool_ids else "")
            + ")",
        ]
        if agent_tenant_id is not None:
            params["tenant_id"] = agent_tenant_id
        if assigned_tool_ids:
            params["assigned_ids"] = list(assigned_tool_ids)
        where = " AND ".join(clauses)
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM tools WHERE {where}",
                params,
            )
            return [ToolRecord.from_row(row) for row in rows]

    async def delete_orphan_mcp_tools(self, assigned_ids: Sequence[UUID], kept: ManagedMCPCatalog | None) -> int:
        """Delete global MCP rows outside ``assigned_ids``, except the rows ``kept`` owns."""
        params: dict[str, object] = {"assigned_ids": list(assigned_ids)}
        kept_sql = ""
        if kept is not None:
            kept_sql = f" AND {_MANAGED_MCP_ROW} IS NOT TRUE"
            params |= _catalog_params(kept)
        async with self.session() as db:
            result = await db.fetchone(
                "WITH deleted AS ("
                "  DELETE FROM tools "
                f"  WHERE type = 'mcp' AND tenant_id IS NULL AND NOT (id = ANY(%(assigned_ids)s::uuid[])){kept_sql} "
                "  RETURNING 1"
                ") SELECT COUNT(*) AS cnt FROM deleted",
                params,
            )
            return int_from_row(result["cnt"] if result is not None else 0)

    async def list_managed_mcp(self, catalog: ManagedMCPCatalog) -> Sequence[ToolRecord]:
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM tools WHERE {_MANAGED_MCP_ROW}", _catalog_params(catalog)
            )
            return [ToolRecord.from_row(row) for row in rows]

    async def lock_by_name(self, name: str) -> None:
        """Hold the named row against updates until the caller's transaction ends."""
        async with self.session() as db:
            await db.execute("SELECT 1 FROM tools WHERE name = %(name)s FOR NO KEY UPDATE", {"name": name})

    async def delete_unassigned(self, tool_ids: Sequence[UUID]) -> int:
        """Delete the rows of ``tool_ids`` that no agent is assigned; assigned rows stay."""
        async with self.session() as db:
            rows = await db.fetchall(
                "DELETE FROM tools WHERE id = ANY(%(ids)s::uuid[]) "
                "AND NOT EXISTS (SELECT 1 FROM agent_tools WHERE agent_tools.tool_id = tools.id) RETURNING id",
                {"ids": list(tool_ids)},
            )
            return len(rows)

    async def list_platform_for_tenant(self, tenant_id: UUID | None) -> Sequence[ToolRecord]:
        where, params = _platform_catalog(tenant_id)
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM tools WHERE {where} ORDER BY category, name", params
            )
            return [ToolRecord.from_row(row) for row in rows]

    async def list_platform_page(
        self, tenant_id: UUID | None, *, after: ToolCatalogPosition | None, limit: int
    ) -> ToolCatalogPage:
        """Seek the next ``limit`` visible platform tools strictly after ``after`` in (category, name, id) order.

        Visibility is part of the WHERE, so retired and other companies' rows never take a slot; there is no count:
        ``next_position`` comes from reading one row past the page.
        """
        where, params = _platform_catalog(tenant_id)
        if after is not None:
            where += " AND (category, name, id) > (%(after_category)s, %(after_name)s, %(after_id)s)"
            params |= {"after_category": after.category, "after_name": after.name, "after_id": after.id}
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM tools WHERE {where} ORDER BY category, name, id LIMIT %(limit)s",
                {**params, "limit": limit + 1},
            )
        kept = [ToolRecord.from_row(row) for row in rows[:limit]]
        if len(rows) <= limit:
            return ToolCatalogPage(kept, None)
        last = kept[-1]
        return ToolCatalogPage(kept, ToolCatalogPosition(category=last.category, name=last.name, id=last.id))

    async def get_by_name_and_tenant(self, name: str, tenant_id: UUID | None) -> ToolRecord | None:
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM tools "
                "WHERE name = %(name)s AND tenant_id IS NOT DISTINCT FROM %(tenant_id)s LIMIT 1",
                {"name": name, "tenant_id": tenant_id},
            )
            return ToolRecord.from_row(row) if row is not None else None

    async def list_by_ids(self, tool_ids: Sequence[UUID]) -> Sequence[ToolRecord]:
        if not tool_ids:
            return list[ToolRecord]()
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM tools WHERE id = ANY(%(ids)s) AND {_VISIBLE_TOOL_ROW}",
                {"ids": list(tool_ids), "builtin_names": _current_builtin_names()},
            )
            return [ToolRecord.from_row(row) for row in rows]

    async def list_enabled_visible(
        self,
        *,
        agent_tenant_id: UUID | None,
        assigned_tool_ids: Sequence[UUID],
    ) -> Sequence[ToolRecord]:
        params: dict[str, object] = {"builtin_names": _current_builtin_names()}
        clauses = [
            "enabled IS TRUE",
            _VISIBLE_TOOL_ROW,
            "("
            " source = 'builtin'"
            " OR (source = 'admin' AND (tenant_id IS NULL"
            + (" OR tenant_id = %(tenant_id)s" if agent_tenant_id is not None else "")
            + "))"
            + (" OR id = ANY(%(assigned_ids)s)" if assigned_tool_ids else "")
            + ")",
        ]
        if agent_tenant_id is not None:
            params["tenant_id"] = agent_tenant_id
        if assigned_tool_ids:
            params["assigned_ids"] = list(assigned_tool_ids)
        where = " AND ".join(clauses)
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM tools WHERE {where} ORDER BY category, name",
                params,
            )
            return [ToolRecord.from_row(row) for row in rows]

    async def list_by_mcp_server(self, server_name: str, tenant_id: UUID | None) -> Sequence[ToolRecord]:
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM tools "
                "WHERE mcp_server_name = %(server_name)s AND tenant_id IS NOT DISTINCT FROM %(tenant_id)s",
                {"server_name": server_name, "tenant_id": tenant_id},
            )
            return [ToolRecord.from_row(row) for row in rows]

    async def list_enabled_by_category_visible(
        self,
        category: str,
        *,
        agent_tenant_id: UUID | None,
        assigned_tool_ids: Sequence[UUID],
    ) -> Sequence[ToolRecord]:
        tools = await self.list_enabled_visible(
            agent_tenant_id=agent_tenant_id,
            assigned_tool_ids=assigned_tool_ids,
        )
        return [tool for tool in tools if tool.category == category]

    async def top_enabled_categories(self, *, limit: int = 10) -> Sequence[dict[str, object]]:
        async with self.session() as db:
            rows = await db.fetchall(
                "SELECT tools.category, COUNT(*) AS count "
                "FROM tools JOIN agent_tools at ON at.tool_id = tools.id "
                f"WHERE at.enabled IS TRUE AND {_VISIBLE_TOOL_ROW} "
                "GROUP BY tools.category ORDER BY COUNT(*) DESC LIMIT %(limit)s",
                {"limit": limit, "builtin_names": _current_builtin_names()},
            )
            return [
                {"category": row["category"] or "uncategorized", "count": int_from_row(row.get("count"))}
                for row in rows
            ]

    async def list_defaults(self) -> Sequence[ToolRecord]:
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM tools WHERE is_default IS TRUE AND {_VISIBLE_TOOL_ROW}",
                {"builtin_names": _current_builtin_names()},
            )
            return [ToolRecord.from_row(row) for row in rows]

    async def list_mcp_by_server_display_name(self, display_name: str) -> Sequence[ToolRecord]:
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM tools WHERE mcp_server_name = %(display_name)s AND type = 'mcp'",
                {"display_name": display_name},
            )
            return [ToolRecord.from_row(row) for row in rows]

    async def list_mcp_by_name_prefixes(self, prefixes: Sequence[str]) -> Sequence[ToolRecord]:
        if not prefixes:
            return list[ToolRecord]()
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM tools WHERE type = 'mcp' AND name LIKE ANY(%(patterns)s)",
                {"patterns": [f"{p}%" for p in prefixes]},
            )
            return [ToolRecord.from_row(row) for row in rows]


@final
class AgentToolDAO(BaseDAO[AgentToolRecord]):
    """DAO for agent tool assignments."""

    table: ClassVar[str] = "agent_tools"
    columns: ClassVar[tuple[str, ...]] = _AGENT_TOOL_COLUMNS
    record_factory = staticmethod(AgentToolRecord.from_row)

    async def get_assignment(self, agent_id: UUID, tool_id: UUID) -> AgentToolRecord | None:
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM agent_tools "
                "WHERE agent_id = %(agent_id)s AND tool_id = %(tool_id)s",
                {"agent_id": agent_id, "tool_id": tool_id},
            )
            return AgentToolRecord.from_row(row) if row is not None else None

    async def get_assignment_with_tool_by_name(
        self, agent_id: UUID, tool_name: str
    ) -> tuple[AgentToolRecord, ToolAssignmentMetadata] | None:
        """Return (assignment, tool row fields) for an agent+tool name join."""
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list('at')}, "
                "t.config AS tool_config, t.config_schema AS tool_config_schema, "
                "t.source AS tool_source, t.name AS tool_name "
                "FROM agent_tools at "
                "JOIN tools t ON t.id = at.tool_id "
                "WHERE at.agent_id = %(agent_id)s AND t.name = %(tool_name)s "
                "LIMIT 1",
                {"agent_id": agent_id, "tool_name": tool_name},
            )
            if row is None:
                return None
            assignment = AgentToolRecord.from_row({col: row[col] for col in self.columns if col in row})
            tool_fields: ToolAssignmentMetadata = {
                "config": row.get("tool_config") or {},
                "config_schema": row.get("tool_config_schema") or {},
                "source": str_from_row(row.get("tool_source") or "builtin"),
                "name": str_from_row(row.get("tool_name") or tool_name),
            }
            return assignment, tool_fields

    async def list_for_tool(self, tool_id: UUID) -> Sequence[AgentToolRecord]:
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM agent_tools WHERE tool_id = %(tool_id)s",
                {"tool_id": tool_id},
            )
            return [AgentToolRecord.from_row(row) for row in rows]

    async def list_for_agent(self, agent_id: UUID) -> Sequence[AgentToolRecord]:
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM agent_tools WHERE agent_id = %(agent_id)s",
                {"agent_id": agent_id},
            )
            return [AgentToolRecord.from_row(row) for row in rows]

    async def list_assignments(self, agent_id: UUID, tool_ids: Sequence[UUID]) -> Sequence[AgentToolRecord]:
        """Every row of ``agent_id``'s assignment of each tool, legacy duplicates included, oldest first per tool."""
        if not tool_ids:
            return list[AgentToolRecord]()
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM agent_tools "
                "WHERE agent_id = %(agent_id)s AND tool_id = ANY(%(tool_ids)s::uuid[]) "
                "ORDER BY tool_id, created_at, id",
                {"agent_id": agent_id, "tool_ids": list(tool_ids)},
            )
            return [AgentToolRecord.from_row(row) for row in rows]

    async def lock_inventory(self, agent_id: UUID) -> None:
        """Queue behind any other writer of this agent's MCP inventory until the caller's transaction ends.

        ``(agent_id, tool_id)`` has no unique key, so writers that read before they insert serialize here instead of on
        ``ON CONFLICT``. Take it first in the transaction, before reading what to write.
        """
        async with self.session() as db:
            await db.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%(key)s, 0))",
                {"key": f"maraclaw:mcp-inventory:{agent_id}"},
            )

    async def merge_assignments(
        self,
        agent_id: UUID,
        tool_ids: Sequence[UUID],
        *,
        config: JsonObject,
        source: str,
        installed_by_agent_id: UUID | None,
    ) -> None:
        """Merge ``config`` shallowly into every row of each pair, which keeps its enabled state, in one statement.

        A pair without a row gets an enabled one; rows are never deduplicated.
        """
        _ = await self._write_assignments(
            _MERGE_ASSIGNMENT, agent_id, tool_ids, config=config, source=source, installed_by=installed_by_agent_id
        )

    async def replace_assignments(
        self,
        agent_id: UUID,
        tool_ids: Sequence[UUID],
        *,
        config: JsonObject,
        source: str,
        installed_by_agent_id: UUID | None,
    ) -> int:
        """Enable every row of each pair with ``config`` as its whole configuration; a pair without a row gets one.

        One statement; rows are never deduplicated. Returns how many pairs got a new row.
        """
        return await self._write_assignments(
            _REPLACE_ASSIGNMENT, agent_id, tool_ids, config=config, source=source, installed_by=installed_by_agent_id
        )

    async def _write_assignments(
        self,
        set_sql: str,
        agent_id: UUID,
        tool_ids: Sequence[UUID],
        *,
        config: JsonObject,
        source: str,
        installed_by: UUID | None,
    ) -> int:
        if not tool_ids:
            return 0
        async with self.session() as db:
            value = await db.fetchval(
                "WITH written AS ("
                f"  UPDATE agent_tools SET {set_sql} "
                "  WHERE agent_id = %(agent_id)s AND tool_id = ANY(%(tool_ids)s::uuid[]) RETURNING tool_id"
                "), created AS ("
                "  INSERT INTO agent_tools (id, agent_id, tool_id, enabled, config, source, installed_by_agent_id) "
                "  SELECT gen_random_uuid(), %(agent_id)s::uuid, wanted.id, TRUE, %(config)s, %(source)s, "
                "  %(installed_by)s::uuid FROM unnest(%(tool_ids)s::uuid[]) AS wanted(id) "
                "  WHERE NOT EXISTS (SELECT 1 FROM written WHERE written.tool_id = wanted.id) "
                "  RETURNING 1"
                ") SELECT COUNT(*) FROM created",
                {
                    "agent_id": agent_id,
                    "tool_ids": list(tool_ids),
                    "config": as_jsonb(config),
                    "source": source,
                    "installed_by": installed_by,
                },
            )
            return int_from_row(value)

    async def unassign_mcp_placeholder(self, agent_id: UUID, tool_name: str) -> None:
        """Delete every row of ``agent_id``'s assignment of the generic MCP server placeholder named ``tool_name``.

        Only a placeholder (no remote tool name) matches, so another server's tool of that name keeps its assignment;
        other agents' rows stay.
        """
        async with self.session() as db:
            await db.execute(
                "DELETE FROM agent_tools WHERE agent_id = %(agent_id)s AND tool_id IN "
                "(SELECT id FROM tools WHERE name = %(name)s AND type = 'mcp' AND mcp_tool_name IS NULL)",
                {"agent_id": agent_id, "name": tool_name},
            )

    async def list_distinct_tool_ids(self) -> Sequence[UUID]:
        async with self.session() as db:
            rows = await db.fetchall("SELECT DISTINCT tool_id FROM agent_tools")
            return uuid_list_from_rows(rows, "tool_id")

    async def ensure_enabled(self, agent_id: UUID, tool_id: UUID) -> bool:
        """Create assignment if missing. Returns True when a new row was created."""
        existing = await self.get_assignment(agent_id, tool_id)
        if existing is not None:
            return False
        _ = await self.create(obj_in={"agent_id": agent_id, "tool_id": tool_id, "enabled": True})
        return True

    async def assign_to_every_agent(self, tool_ids: Sequence[UUID]) -> int:
        """Grant each tool, enabled, to every agent without an assignment of it; a disabled one is kept as it is.

        One set-wise insert with ``ensure_enabled``'s row shape. The pair has no unique key, so concurrent callers
        serialize on a lock of their own (the builtin seed lock) instead of ``ON CONFLICT``.
        """
        async with self.session() as db:
            value = await db.fetchval(
                "WITH granted AS ("
                "  INSERT INTO agent_tools (id, agent_id, tool_id, enabled, config, source) "
                "  SELECT gen_random_uuid(), a.id, t.id, TRUE, '{}', 'system' "
                "  FROM agents a CROSS JOIN unnest(%(tool_ids)s::uuid[]) AS t(id) "
                "  WHERE NOT EXISTS (SELECT 1 FROM agent_tools x WHERE x.agent_id = a.id AND x.tool_id = t.id) "
                "  RETURNING 1"
                ") SELECT COUNT(*) FROM granted",
                {"tool_ids": list(tool_ids)},
            )
            return int_from_row(value)

    async def ensure_with_config(
        self,
        agent_id: UUID,
        tool_id: UUID,
        *,
        config: JsonObject | None = None,
        source: str = "user_installed",
        installed_by_agent_id: UUID | None = None,
        merge_config: bool = True,
    ) -> AgentToolRecord:
        """Create or update an agent tool assignment with optional config."""
        existing = await self.get_assignment(agent_id, tool_id)
        if existing is not None:
            if config is None:
                return existing
            new_config = {**(existing.config or {}), **config} if merge_config else dict(config)
            return await self.update(db_obj=existing, obj_in={"config": new_config})
        return await self.create(
            obj_in={
                "agent_id": agent_id,
                "tool_id": tool_id,
                "enabled": True,
                "source": source,
                "installed_by_agent_id": installed_by_agent_id,
                "config": config or {},
            }
        )

    async def reassign_tool(self, *, from_tool_id: UUID, to_tool_id: UUID) -> None:
        """Move assignments from one tool to another (merge rename path)."""
        async with self.session() as db:
            await db.execute(
                """
                UPDATE agent_tools AS at
                SET tool_id = %(to_tool_id)s
                WHERE tool_id = %(from_tool_id)s
                  AND NOT EXISTS (
                    SELECT 1 FROM agent_tools x
                    WHERE x.agent_id = at.agent_id AND x.tool_id = %(to_tool_id)s
                  )
                """,
                {"from_tool_id": from_tool_id, "to_tool_id": to_tool_id},
            )
            await db.execute(
                "DELETE FROM agent_tools WHERE tool_id = %(from_tool_id)s",
                {"from_tool_id": from_tool_id},
            )

    async def delete_for_tool(self, tool_id: UUID) -> None:
        async with self.session() as db:
            await db.execute("DELETE FROM agent_tools WHERE tool_id = %(tool_id)s", {"tool_id": tool_id})

    async def list_agent_installed(self, tenant_id: str | UUID | None) -> Sequence[dict[str, object]]:
        params: dict[str, object] = {"builtin_names": _current_builtin_names()}
        tenant_sql = ""
        if tenant_id is not None:
            tenant_sql = " AND owner.tenant_id::text = %(tenant_id)s"
            params["tenant_id"] = str(tenant_id)
        async with self.session() as db:
            rows = await db.fetchall(
                "SELECT at.id AS agent_tool_id, at.agent_id, at.tool_id, at.enabled, at.config, "
                "at.installed_by_agent_id, at.created_at AS installed_at, "
                "tools.name AS tool_name, tools.display_name AS tool_display_name, tools.description, "
                "tools.type, tools.category, tools.source, tools.mcp_server_name, tools.mcp_server_url, "
                "tools.mcp_tool_name, installer.name AS installed_by_agent_name "
                "FROM agent_tools at "
                "JOIN tools ON tools.id = at.tool_id "
                "JOIN agents owner ON owner.id = at.agent_id "
                "LEFT JOIN agents installer ON installer.id = at.installed_by_agent_id "
                "WHERE (at.source = 'user_installed' OR tools.source = 'agent') "
                f"AND {_VISIBLE_TOOL_ROW}{tenant_sql} "
                "ORDER BY at.created_at DESC NULLS LAST",
                params,
            )
            return list(rows)


tool_dao = ToolDAO()
agent_tool_dao = AgentToolDAO()
