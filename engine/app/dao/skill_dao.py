"""DAO for skills and skill_files"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import ClassVar, final
from uuid import UUID

from app.core.domain.users import UserRole
from app.core.json_types import object_attr, uuid_from_row
from app.dao.base import BaseDAO
from app.db.connection import DbConnection
from app.records.skill import SkillFileRecord, SkillRecord, SkillSource
from app.services.skill_content import skill_fingerprint
from app.services.skill_provider import SkillFilePayload

_SKILL_COLUMNS = (
    "id",
    "tenant_id",
    "name",
    "description",
    "category",
    "icon",
    "folder_name",
    "is_builtin",
    "is_default",
    "source_metadata",
    "imported_fingerprint",
    "created_at",
)

_SKILL_FILE_COLUMNS = ("id", "skill_id", "path", "content")


@dataclass(frozen=True, slots=True)
class BuiltinSkillPackage:
    """A built-in skill as the code ships it: its registry metadata and its files as ``(path, content)``."""

    name: str
    description: str
    category: str
    icon: str
    folder_name: str
    is_default: bool
    files: Sequence[tuple[str, str]]


@dataclass(frozen=True, slots=True)
class SkillCatalogChanges:
    """Folder names one reconciliation created or changed; both empty when the catalog already matched."""

    created: tuple[str, ...] = ()
    updated: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class _PackageWrites:
    metadata: dict[str, object]
    new_files: Sequence[tuple[str, str]]
    changed_files: Sequence[tuple[SkillFileRecord, str]]
    dropped_file_ids: Sequence[UUID]


def _package_metadata(package: BuiltinSkillPackage) -> dict[str, object]:
    return {
        "name": package.name,
        "description": package.description,
        "category": package.category,
        "icon": package.icon,
        "is_builtin": True,
        "is_default": package.is_default,
    }


def _package_writes(package: BuiltinSkillPackage, skill: SkillRecord, drop_missing_files: bool) -> _PackageWrites:
    stored = {file.path: file for file in skill.files}
    listed = {path for path, _ in package.files}
    return _PackageWrites(
        metadata={key: value for key, value in _package_metadata(package).items() if object_attr(skill, key) != value},
        new_files=[(path, content) for path, content in package.files if path not in stored],
        changed_files=[
            (stored[path], content)
            for path, content in package.files
            if path in stored and stored[path].content != content
        ],
        dropped_file_ids=[file.id for file in skill.files if file.path not in listed] if drop_missing_files else [],
    )


def _plan(
    packages: Sequence[BuiltinSkillPackage], stored: dict[str, SkillRecord], drop_missing_files: bool
) -> list[tuple[BuiltinSkillPackage, SkillRecord | None, _PackageWrites]]:
    """The packages that need writes, each with its stored skill (``None`` when missing) and what differs."""
    plan: list[tuple[BuiltinSkillPackage, SkillRecord | None, _PackageWrites]] = []
    for package in packages:
        skill = stored.get(package.folder_name)
        if skill is None:
            plan.append((package, None, _PackageWrites({}, package.files, [], [])))
            continue
        writes = _package_writes(package, skill, drop_missing_files)
        if writes.metadata or writes.new_files or writes.changed_files or writes.dropped_file_ids:
            plan.append((package, skill, writes))
    return plan


@final
class SkillDAO(BaseDAO[SkillRecord]):
    """DAO for global skill registry rows."""

    table: ClassVar[str] = "skills"
    columns: ClassVar[tuple[str, ...]] = _SKILL_COLUMNS
    record_factory = staticmethod(SkillRecord.from_row)

    async def get_by_folder_name(
        self,
        folder_name: str,
        *,
        tenant_id: UUID | None = None,
        tenant_scoped: bool = False,
    ) -> SkillRecord | None:
        params: dict[str, object] = {"folder_name": folder_name}
        tenant_sql = ""
        if tenant_scoped:
            if tenant_id is not None:
                tenant_sql = " AND tenant_id = %(tenant_id)s"
                params["tenant_id"] = tenant_id
            else:
                tenant_sql = " AND tenant_id IS NULL"
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM skills WHERE folder_name = %(folder_name)s{tenant_sql} LIMIT 1",
                params,
            )
            return SkillRecord.from_row(row) if row is not None else None

    async def list_for_tenant_scope(self, tenant_id: UUID | None) -> Sequence[SkillRecord]:
        async with self.session() as db:
            if tenant_id is not None:
                rows = await db.fetchall(
                    f"SELECT {self._select_list()} FROM skills "
                    "WHERE tenant_id IS NULL OR tenant_id = %(tenant_id)s ORDER BY name",
                    {"tenant_id": tenant_id},
                )
            else:
                rows = await db.fetchall(f"SELECT {self._select_list()} FROM skills ORDER BY name")
            return [SkillRecord.from_row(row) for row in rows]

    async def get_for_tenant_scope(
        self,
        skill_id: UUID | str,
        *,
        tenant_id: UUID | None,
        role: UserRole | None = None,
        with_files: bool = False,
        for_update: bool = False,
    ) -> SkillRecord | None:
        params: dict[str, object] = {"skill_id": skill_id}
        scope_sql = ""
        if role != UserRole.PLATFORM_ADMIN and tenant_id is not None:
            scope_sql = " AND (tenant_id IS NULL OR tenant_id = %(tenant_id)s)"
            params["tenant_id"] = tenant_id
        async with self.session() as db:
            lock_sql = " FOR UPDATE" if for_update else ""
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM skills WHERE id = %(skill_id)s{scope_sql} LIMIT 1{lock_sql}",
                params,
            )
            if row is None:
                return None
            files = list(await skill_file_dao.list_for_skill(uuid_from_row(row["id"]))) if with_files else []
            return SkillRecord.from_row(row, files=files)

    async def get_by_folder_for_tenant_scope(
        self,
        folder_name: str,
        *,
        tenant_id: UUID | None,
        role: UserRole | None = None,
        with_files: bool = False,
        for_update: bool = False,
    ) -> SkillRecord | None:
        params: dict[str, object] = {"folder_name": folder_name}
        scope_sql = ""
        if role != UserRole.PLATFORM_ADMIN and tenant_id is not None:
            scope_sql = " AND (tenant_id IS NULL OR tenant_id = %(tenant_id)s)"
            params["tenant_id"] = tenant_id
        async with self.session() as db:
            lock_sql = " FOR UPDATE" if for_update else ""
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM skills WHERE folder_name = %(folder_name)s{scope_sql} LIMIT 1{lock_sql}",
                params,
            )
            if row is None:
                return None
            files = list(await skill_file_dao.list_for_skill(uuid_from_row(row["id"]))) if with_files else []
            return SkillRecord.from_row(row, files=files)

    async def replace_files(self, skill_id: UUID, files: Sequence[tuple[str, str]]) -> None:
        async with self.session() as db:
            await db.fetchone("SELECT id FROM skills WHERE id = %(skill_id)s FOR UPDATE", {"skill_id": skill_id})
            await db.execute("DELETE FROM skill_files WHERE skill_id = %(skill_id)s", {"skill_id": skill_id})
            for path, content in files:
                _ = await skill_file_dao.create(obj_in={"skill_id": skill_id, "path": path, "content": content})

    async def replace_imported_package(
        self, skill: SkillRecord, files: Sequence[SkillFilePayload], source: SkillSource
    ) -> SkillRecord:
        """Publish children and provenance inside the caller's locked transaction."""
        async with self.session():
            await self.replace_files(skill.id, [(file["path"], file["content"]) for file in files])
            return await self.update(
                db_obj=skill,
                obj_in={
                    "source_metadata": source.model_dump(mode="json"),
                    "imported_fingerprint": skill_fingerprint((file["path"], file["content"]) for file in files),
                },
            )

    async def delete_with_files(self, skill_id: UUID) -> None:
        async with self.session() as db:
            await db.fetchone("SELECT id FROM skills WHERE id = %(skill_id)s FOR UPDATE", {"skill_id": skill_id})
            await db.execute("DELETE FROM skill_files WHERE skill_id = %(skill_id)s", {"skill_id": skill_id})
            await db.execute("DELETE FROM skills WHERE id = %(skill_id)s", {"skill_id": skill_id})

    async def list_defaults_with_files(self) -> Sequence[SkillRecord]:
        return await self._list_with_files("is_default IS TRUE")

    async def list_all_with_files(self) -> Sequence[SkillRecord]:
        return await self._list_with_files("TRUE")

    async def _list_with_files(self, where_sql: str) -> Sequence[SkillRecord]:
        async with self.session() as db:
            skill_rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM skills WHERE {where_sql} ORDER BY folder_name"
            )
            if not skill_rows:
                return list[SkillRecord]()
            skill_ids = [row["id"] for row in skill_rows]
            file_rows = await db.fetchall(
                f"SELECT {skill_file_dao._select_list()} FROM skill_files "
                "WHERE skill_id = ANY(%(skill_ids)s) ORDER BY path",
                {"skill_ids": skill_ids},
            )
            files_by_skill: dict[UUID, list[SkillFileRecord]] = {}
            for frow in file_rows:
                rec = SkillFileRecord.from_row(frow)
                files_by_skill.setdefault(rec.skill_id, []).append(rec)
            return [
                SkillRecord.from_row(row, files=files_by_skill.get(uuid_from_row(row["id"]), [])) for row in skill_rows
            ]

    async def list_default_ids(self) -> set[UUID]:
        async with self.session() as db:
            rows = await db.fetchall("SELECT id FROM skills WHERE is_default IS TRUE")
            return {uuid_from_row(row["id"]) for row in rows}

    async def list_ids_by_folder_names(self, folder_names: Sequence[str]) -> set[UUID]:
        if not folder_names:
            return set()
        async with self.session() as db:
            rows = await db.fetchall(
                "SELECT id FROM skills WHERE folder_name = ANY(%(names)s)",
                {"names": list(folder_names)},
            )
            return {uuid_from_row(row["id"]) for row in rows}

    async def list_with_files_by_ids(self, skill_ids: Sequence[UUID]) -> Sequence[SkillRecord]:
        if not skill_ids:
            return list[SkillRecord]()
        async with self.session() as db:
            skill_rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM skills WHERE id = ANY(%(ids)s)",
                {"ids": list(skill_ids)},
            )
            if not skill_rows:
                return list[SkillRecord]()
            file_rows = await db.fetchall(
                f"SELECT {skill_file_dao._select_list()} FROM skill_files "
                "WHERE skill_id = ANY(%(skill_ids)s) ORDER BY path",
                {"skill_ids": [row["id"] for row in skill_rows]},
            )
            files_by_skill: dict[UUID, list[SkillFileRecord]] = {}
            for frow in file_rows:
                rec = SkillFileRecord.from_row(frow)
                files_by_skill.setdefault(rec.skill_id, []).append(rec)
            return [
                SkillRecord.from_row(row, files=files_by_skill.get(uuid_from_row(row["id"]), [])) for row in skill_rows
            ]

    async def list_files(self, skill_id: UUID) -> Sequence[SkillFileRecord]:
        return await skill_file_dao.list_for_skill(skill_id)

    async def reconcile_builtin_packages(
        self, packages: Sequence[BuiltinSkillPackage], *, drop_missing_files: bool
    ) -> SkillCatalogChanges:
        """Bring each package's skill row and files to the code's version in one transaction, matched by folder.

        A catalog that already matches costs one joined read. Otherwise the seed lock is taken, the skills are read
        again with their rows locked, and only what still differs is written: changed metadata columns, missing or
        changed files. Files a package does not list stay unless ``drop_missing_files``.
        """
        folders = [package.folder_name for package in packages]
        async with self.session() as db:
            plan = _plan(packages, await self._stored_packages(db, folders, locked=False), drop_missing_files)
            if not plan:
                return SkillCatalogChanges()
            await db.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%(key)s, 0))", {"key": "maraclaw:seed:builtin-skills"}
            )
            plan = _plan(packages, await self._stored_packages(db, folders, locked=True), drop_missing_files)
            for package, stored, writes in plan:
                skill = stored
                if skill is None:
                    skill = await self.create(obj_in={**_package_metadata(package), "folder_name": package.folder_name})
                elif writes.metadata:
                    _ = await self.update(db_obj=skill, obj_in=writes.metadata)
                for path, content in writes.new_files:
                    _ = await skill_file_dao.create(obj_in={"skill_id": skill.id, "path": path, "content": content})
                for file, content in writes.changed_files:
                    _ = await skill_file_dao.update(db_obj=file, obj_in={"content": content})
                if writes.dropped_file_ids:
                    await db.execute(
                        "DELETE FROM skill_files WHERE id = ANY(%(ids)s)", {"ids": list(writes.dropped_file_ids)}
                    )
            return SkillCatalogChanges(
                created=tuple(package.folder_name for package, existing, _ in plan if existing is None),
                updated=tuple(package.folder_name for package, existing, _ in plan if existing is not None),
            )

    async def _stored_packages(
        self, db: DbConnection, folders: Sequence[str], *, locked: bool
    ) -> dict[str, SkillRecord]:
        rows = await db.fetchall(
            f"SELECT {self._select_list('s')}, f.id AS file_id, f.path, f.content "
            "FROM skills s LEFT JOIN skill_files f ON f.skill_id = s.id WHERE s.folder_name = ANY(%(folders)s)"
            + (" FOR NO KEY UPDATE OF s" if locked else ""),
            {"folders": list(folders)},
        )
        skills: dict[str, SkillRecord] = {}
        for row in rows:
            folder = str(row["folder_name"])
            skill = skills.get(folder)
            if skill is None:
                skill = skills[folder] = SkillRecord.from_row(row)
            if row["file_id"] is not None:
                skill.files.append(SkillFileRecord.from_row({**row, "id": row["file_id"], "skill_id": skill.id}))
        return skills


@final
class SkillFileDAO(BaseDAO[SkillFileRecord]):
    """DAO for skill file rows."""

    table: ClassVar[str] = "skill_files"
    columns: ClassVar[tuple[str, ...]] = _SKILL_FILE_COLUMNS
    record_factory = staticmethod(SkillFileRecord.from_row)

    async def list_for_skill(self, skill_id: UUID) -> Sequence[SkillFileRecord]:
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM skill_files WHERE skill_id = %(skill_id)s ORDER BY path",
                {"skill_id": skill_id},
            )
            return [SkillFileRecord.from_row(row) for row in rows]

    async def get_by_skill_and_path(self, skill_id: UUID, path: str) -> SkillFileRecord | None:
        async with self.session() as db:
            row = await db.fetchone(
                f"SELECT {self._select_list()} FROM skill_files WHERE skill_id = %(skill_id)s AND path = %(path)s",
                {"skill_id": skill_id, "path": path},
            )
            return SkillFileRecord.from_row(row) if row is not None else None

    async def delete_by_skill_and_path(self, skill_id: UUID, path: str) -> None:
        async with self.session() as db:
            await db.execute(
                "DELETE FROM skill_files WHERE skill_id = %(skill_id)s AND path = %(path)s",
                {"skill_id": skill_id, "path": path},
            )


skill_file_dao = SkillFileDAO()
skill_dao = SkillDAO()
