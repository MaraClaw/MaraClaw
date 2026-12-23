"""Base DAO for pure-psycopg repositories.

Table/column names are class constants, not user input; ruff S608 is therefore
suppressed for the SQL builders in this module.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import MISSING, fields, is_dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import ClassVar
from uuid import UUID, uuid4

from app.core.json_types import is_any_list, is_str_dict, object_attr, object_call
from app.db.connection import DbConnection
from app.db.session import connection_ctx, single_read_ctx
from app.db.types import as_jsonb


class BaseDAO[RecordT]:
    """Shared CRUD helpers over a single table of plain records."""

    table: ClassVar[str]
    pk: ClassVar[str] = "id"
    columns: ClassVar[tuple[str, ...]] = ()
    update_side_effects: ClassVar[Mapping[str, str]] = MappingProxyType[str, str]({})
    record_factory: Callable[[Mapping[str, object]], RecordT]

    def __init__(self) -> None:
        if not self.table or not self.columns or not getattr(self, "record_factory", None):
            raise TypeError(f"{type(self).__name__} must define table, columns, and record_factory")

    @asynccontextmanager
    async def session(self) -> AsyncGenerator[DbConnection]:
        """Yield a context-bound psycopg connection (joins outer transaction when present)."""
        async with connection_ctx() as db:
            yield db

    @asynccontextmanager
    async def read_session(self) -> AsyncGenerator[DbConnection]:
        """Yield the bound connection, or one without a transaction, for a method that runs one plain SELECT."""
        async with single_read_ctx() as db:
            yield db

    def _select_list(self, alias: str | None = None) -> str:
        if alias not in (None, ""):
            return ", ".join(f"{alias}.{col}" for col in self.columns)
        return ", ".join(self.columns)

    def _from_row(self, row: Mapping[str, object]) -> RecordT:
        """Materialize a runtime row, including DAO-owned storage transforms."""
        return self.record_factory(row)

    def _deleted_row(self, row: Mapping[str, object]) -> RecordT:
        return self._from_row(row)

    def _updated_row(self, row: Mapping[str, object]) -> RecordT:
        return self._from_row(row)

    async def get(self, record_id: UUID) -> RecordT | None:
        """Fetch one row by primary key."""
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM {self.table} WHERE {self.pk} = %(id)s",
                {"id": record_id},
            )
            return self._from_row(row) if row is not None else None

    async def get_many(self, ids: Sequence[UUID]) -> list[RecordT]:
        """Fetch rows whose primary keys are in ``ids`` (order not preserved)."""
        if not ids:
            return []
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM {self.table} WHERE {self.pk} = ANY(%(ids)s)",
                {"ids": list(ids)},
            )
            return [self._from_row(row) for row in rows]

    async def is_empty(self) -> bool:
        """Return True when the table has no rows."""
        async with self.session() as db:
            value = await db.fetchval(f"SELECT 1 FROM {self.table} LIMIT 1")
            return value is None

    async def get_all(self, skip: int = 0, limit: int = 100) -> Sequence[RecordT]:
        """Fetch a page of rows."""
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM {self.table} ORDER BY {self.pk} OFFSET %(skip)s LIMIT %(limit)s",
                {"skip": skip, "limit": limit},
            )
            return [self._from_row(row) for row in rows]

    def _record_defaults(self) -> dict[str, object]:
        """Return dataclass field defaults for columns this DAO owns."""
        record_cls = object_attr(self.record_factory, "__self__", None)
        if record_cls is None or not is_dataclass(record_cls):
            return {}
        defaults: dict[str, object] = {}
        for item in fields(record_cls):
            if item.name not in self.columns:
                continue
            default_value = object_attr(item, "default", MISSING)
            if default_value is not MISSING:
                defaults[item.name] = default_value
                continue
            factory = object_attr(item, "default_factory", MISSING)
            if factory is not MISSING:
                defaults[item.name] = object_call(factory)
        return defaults

    def _insert_statement(self, obj_in: Mapping[str, object]) -> tuple[str, dict[str, object]]:
        """The ``INSERT ... VALUES`` text, without ``RETURNING``, and its parameters; defaults and the id are filled in."""
        data = dict(obj_in)
        for column, value in self._record_defaults().items():
            if column not in data and value is not None:
                data[column] = value
        if self.pk not in data and self.pk == "id":
            data[self.pk] = uuid4()
        cols = list(dict.fromkeys([c for c in data if c in self.columns or c == self.pk]))
        if not cols:
            raise ValueError("create() requires at least one column value")
        params: dict[str, object] = {}
        for col in cols:
            value: object = data[col]
            if is_str_dict(value) or is_any_list(value):
                params[col] = as_jsonb(value)
            else:
                params[col] = value.value if isinstance(value, StrEnum) else value
        col_sql = ", ".join(cols)
        val_sql = ", ".join(f"%({c})s" for c in cols)
        return f"INSERT INTO {self.table} ({col_sql}) VALUES ({val_sql})", params

    async def create(self, *, obj_in: Mapping[str, object]) -> RecordT:
        """Insert a row and return the created record."""
        insert_sql, params = self._insert_statement(obj_in)
        async with self.session() as db:
            row = await db.fetchone(f"{insert_sql} RETURNING {self._select_list()}", params)
            if row is None:
                raise RuntimeError(f"INSERT into {self.table} returned no row")
            return self._from_row(row)

    async def update(self, *, db_obj: RecordT, obj_in: Mapping[str, object]) -> RecordT:
        """Update columns on an existing record and return the refreshed row."""
        data = {k: v for k, v in obj_in.items() if k in self.columns and k != self.pk}
        if not data:
            return db_obj
        pk_value = object_attr(db_obj, self.pk)
        params: dict[str, object] = {self.pk: pk_value}
        assignments: list[str] = []
        for col, raw_value in data.items():
            value: object = raw_value
            if is_str_dict(value) or is_any_list(value):
                params[col] = as_jsonb(value)
            else:
                params[col] = value.value if isinstance(value, StrEnum) else value
            assignments.append(f"{col} = %({col})s")
            if col in self.update_side_effects:
                assignments.append(self.update_side_effects[col])
        if "updated_at" in self.columns and "updated_at" not in data:
            assignments.append("updated_at = NOW()")
        async with self.session() as db:
            row = await db.fetchone(
                f"UPDATE {self.table} SET {', '.join(assignments)} "
                f"WHERE {self.pk} = %({self.pk})s RETURNING {self._select_list()}",
                params,
            )
            if row is None:
                return db_obj
            return self._updated_row(row)

    async def delete(self, *, record_id: UUID) -> RecordT | None:
        """Delete by primary key and return the deleted row when present."""
        async with self.session() as db:
            row = await db.fetchone(
                f"DELETE FROM {self.table} WHERE {self.pk} = %(id)s RETURNING {self._select_list()}",
                {"id": record_id},
            )
            return self._deleted_row(row) if row is not None else None


def as_uuid(value: object) -> UUID | None:
    """Normalize optional UUID-ish values."""
    if value is None:
        return None
    if isinstance(value, UUID):
        return value
    return UUID(str(value))
