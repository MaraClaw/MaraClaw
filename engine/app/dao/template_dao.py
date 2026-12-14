"""DAO for agent_templates"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import ClassVar, final
from uuid import UUID

from app.core.json_types import int_from_row
from app.dao.base import BaseDAO
from app.db.connection import DbConnection, Row
from app.records.template import AgentTemplateRecord
from app.services.service_contracts import TemplateSeed

_TEMPLATE_COLUMNS = (
    "id",
    "name",
    "description",
    "icon",
    "category",
    "soul_template",
    "default_skills",
    "default_mcp_servers",
    "default_autonomy_policy",
    "capability_bullets",
    "bootstrap_content",
    "is_builtin",
    "created_by",
    "created_at",
)


@dataclass(frozen=True, slots=True)
class BuiltinTemplateChanges:
    """Built-in names one reconciliation wrote; all empty when the catalog already matched its folders."""

    created: tuple[str, ...] = ()
    updated: tuple[str, ...] = ()
    retired: tuple[tuple[str, int], ...] = ()
    """Each retired name with the number of agents detached from it."""


@dataclass(frozen=True, slots=True)
class _TemplatePlan:
    retire: tuple[AgentTemplateRecord, ...]
    update: tuple[tuple[AgentTemplateRecord, dict[str, object]], ...]
    create: tuple[TemplateSeed, ...]


def _seeded_columns(seed: TemplateSeed) -> dict[str, object]:
    return {
        "description": seed["description"],
        "icon": seed["icon"],
        "category": seed["category"],
        "soul_template": seed["soul_template"],
        "default_skills": seed["default_skills"],
        "default_mcp_servers": seed.get("default_mcp_servers", []),
        "default_autonomy_policy": seed["default_autonomy_policy"],
        "capability_bullets": seed["capability_bullets"],
        "bootstrap_content": seed["bootstrap_content"],
    }


def _plan(desired: Sequence[TemplateSeed], builtin_rows: Sequence[Row]) -> _TemplatePlan:
    """Diff stored built-in rows (oldest first) with the folders; the oldest row of a name is its match."""
    seeds = {seed["name"]: seed for seed in desired}
    matched: dict[str, Row] = {}
    retire: list[AgentTemplateRecord] = []
    for row in builtin_rows:
        name = str(row["name"])
        if name not in seeds:
            retire.append(AgentTemplateRecord.from_row(row))
        else:
            _ = matched.setdefault(name, row)
    update: list[tuple[AgentTemplateRecord, dict[str, object]]] = []
    for name, row in matched.items():
        changes = {col: value for col, value in _seeded_columns(seeds[name]).items() if row[col] != value}
        if changes:
            update.append((AgentTemplateRecord.from_row(row), changes))
    create = tuple(seed for name, seed in seeds.items() if name not in matched)
    return _TemplatePlan(tuple(retire), tuple(update), create)


@final
class AgentTemplateDAO(BaseDAO[AgentTemplateRecord]):
    """DAO for agent template catalog rows."""

    table: ClassVar[str] = "agent_templates"
    columns: ClassVar[tuple[str, ...]] = _TEMPLATE_COLUMNS
    record_factory = staticmethod(AgentTemplateRecord.from_row)

    async def reconcile_builtins(self, desired: Sequence[TemplateSeed]) -> BuiltinTemplateChanges:
        """Bring the built-in rows to ``desired`` in one transaction; same-name custom templates are never read.

        A catalog that already matches costs one read. Otherwise the seed lock is taken, the built-ins are read again
        locked, and only what still differs is written: retired names (renamed roles included) detach their agents
        and are deleted, changed rows get only their differing columns, missing names are created.
        """
        async with self.session() as db:
            plan = _plan(desired, await self._builtin_rows(db, locked=False))
            if not (plan.retire or plan.update or plan.create):
                return BuiltinTemplateChanges()
            await db.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%(key)s, 0))", {"key": "maraclaw:seed:agent-templates"}
            )
            plan = _plan(desired, await self._builtin_rows(db, locked=True))
            retired: list[tuple[str, int]] = []
            for template in plan.retire:
                retired.append((template.name, await self.clear_agent_references(template.id)))
                _ = await self.delete(record_id=template.id)
            for template, changes in plan.update:
                _ = await self.update(db_obj=template, obj_in=changes)
            for seed in plan.create:
                _ = await self.create(obj_in={"name": seed["name"], "is_builtin": True, **_seeded_columns(seed)})
            return BuiltinTemplateChanges(
                created=tuple(seed["name"] for seed in plan.create),
                updated=tuple(template.name for template, _ in plan.update),
                retired=tuple(retired),
            )

    async def _builtin_rows(self, db: DbConnection, *, locked: bool) -> list[Row]:
        return await db.fetchall(
            f"SELECT {self._select_list()} FROM agent_templates WHERE is_builtin IS TRUE "
            "ORDER BY created_at, id" + (" FOR NO KEY UPDATE" if locked else "")
        )

    async def count_agents_using(self, template_id: UUID) -> int:
        async with self.session() as db:
            value = await db.fetchval(
                "SELECT COUNT(*) FROM agents WHERE template_id = %(template_id)s",
                {"template_id": template_id},
            )
            return int_from_row(value)

    async def clear_agent_references(self, template_id: UUID) -> int:
        """Detach agents from ``template_id`` so the catalog row can be deleted.

        Workspace soul/files stay on the agent; only the catalog pointer is cleared.
        """
        async with self.session() as db:
            rows = await db.fetchall(
                "UPDATE agents SET template_id = NULL " + "WHERE template_id = %(template_id)s RETURNING id",
                {"template_id": template_id},
            )
            return len(rows)

    async def list_all_ordered(self) -> Sequence[AgentTemplateRecord]:
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM agent_templates ORDER BY is_builtin DESC, created_at ASC NULLS LAST"
            )
            return [AgentTemplateRecord.from_row(row) for row in rows]

    async def list_ordered_by_name(self, *, category: str | None = None) -> Sequence[AgentTemplateRecord]:
        params: dict[str, object] = {}
        category_sql = ""
        if category not in (None, ""):
            category_sql = " WHERE category = %(category)s"
            params["category"] = category
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM agent_templates{category_sql} ORDER BY name",
                params,
            )
            return [AgentTemplateRecord.from_row(row) for row in rows]

    async def get_by_name(self, name: str) -> AgentTemplateRecord | None:
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM agent_templates WHERE name = %(name)s LIMIT 1",
                {"name": name},
            )
            return AgentTemplateRecord.from_row(row) if row is not None else None


agent_template_dao = AgentTemplateDAO()
