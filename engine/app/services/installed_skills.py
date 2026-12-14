"""The installed skills chat offers as ``@`` mentions: ``skills/`` listed once, then each folder's entry point.

The rules are the ones chat applied when it listed every folder itself. Names starting with ``.`` are skipped. A folder
is a skill through ``SKILL.md``, else ``skill.md``, a regular file in the folder itself (checked with ``is_file``: one
exact key on S3, an ``lstat`` on local storage). A flat ``<name>.md`` is a skill unless a folder of that name has an
entry point. Skills come back by name. A missing ``skills`` folder, or one reached through a link, holds none; a
``skills`` file is refused as the listing refuses it; one failed check fails the whole inventory.
"""

import asyncio
from typing import Final
from uuid import UUID

from app.schemas.file_pages import InstalledSkill, InstalledSkillInventory
from app.services.file_storage_paths import agent_storage_key, is_member_reachable
from app.services.storage_runtime.base import StorageBackend, StorageLinkRefusedError

SKILLS_FOLDER: Final = "skills"
ENTRY_POINTS: Final = ("SKILL.md", "skill.md")
CHECKS_AT_ONCE: Final = 4


class SkillsFolderNotDirectoryError(Exception):
    """The agent's ``skills`` path is a file."""


async def read_installed_skills(storage: StorageBackend, agent_id: UUID) -> InstalledSkillInventory:
    if not is_member_reachable(agent_id, SKILLS_FOLDER):
        return InstalledSkillInventory(items=[])
    root = agent_storage_key(agent_id, SKILLS_FOLDER)
    listed = await storage.list_dir(root)
    if not listed and await storage.is_file(root):
        raise SkillsFolderNotDirectoryError
    visible = [entry for entry in listed if not entry.name.startswith(".")]
    folders = [entry.name for entry in visible if entry.is_dir]
    skills: dict[str, InstalledSkill] = {}
    for folder, entry_point in zip(folders, await _entry_points(storage, root, folders), strict=True):
        if entry_point is not None:
            skills[folder] = InstalledSkill(name=folder, path=f"{SKILLS_FOLDER}/{folder}/{entry_point}")
    for entry in visible:
        name = entry.name.removesuffix(".md")
        if not entry.is_dir and entry.name.endswith(".md") and name not in skills:
            skills[name] = InstalledSkill(name=name, path=f"{SKILLS_FOLDER}/{entry.name}")
    return InstalledSkillInventory(items=sorted(skills.values(), key=lambda skill: skill.name))


async def _entry_points(storage: StorageBackend, root: str, folders: list[str]) -> list[str | None]:
    """Each folder's entry point, ``CHECKS_AT_ONCE`` folders at a time; the first error stops the rest and is raised."""
    found: list[str | None] = [None] * len(folders)
    pending = iter(enumerate(folders))

    async def check() -> None:
        for index, folder in pending:
            found[index] = await _entry_point(storage, f"{root}/{folder}")

    try:
        async with asyncio.TaskGroup() as group:
            for _ in range(min(CHECKS_AT_ONCE, len(folders))):
                _ = group.create_task(check())
    except ExceptionGroup as failed:
        raise failed.exceptions[0] from None
    return found


async def _entry_point(storage: StorageBackend, folder_key: str) -> str | None:
    for name in ENTRY_POINTS:
        if await _is_regular_file(storage, f"{folder_key}/{name}"):
            return name
    return None


async def _is_regular_file(storage: StorageBackend, key: str) -> bool:
    """A link the guest planted on the way is no skill file, just as listings skip links."""
    try:
        return await storage.is_file(key)
    except StorageLinkRefusedError:
        return False
