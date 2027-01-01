from __future__ import annotations

import posixpath
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path, PurePosixPath

from app.config import get_settings
from app.services.agent_tool_exec.registry import ToolArguments
from app.services.agent_tool_exec.workspace_paths import _normalize_tool_rel_path, _tool_storage_key
from app.services.agent_tool_exec.workspace_temp import (
    _is_enterprise_info_path,
    _prepare_temp_workspace,
    flush_temp_workspace,
)
from app.services.file_storage_paths import is_company_information
from app.services.focus_service import is_focus_file_path
from app.services.storage import get_storage_backend, normalize_storage_key
from app.services.storage_runtime.base import StorageReadLimitExceededError
from app.services.storage_runtime.local_contained import NAME_MAX_BYTES, names_fit_a_disk
from app.services.workspace_collaboration import (
    TASKS_SNAPSHOT_FILE,
    delete_workspace_file,
    move_workspace_path,
    normalize_workspace_path,
    write_workspace_file,
)

type TempWorkspaceRunner = Callable[[Path], Awaitable[str]]
# Opens a workspace, runs the given runner in it and closes it again.
type WorkspaceScope = Callable[[TempWorkspaceRunner], Awaitable[str]]

_TASKS_SNAPSHOT_READ_ONLY = (
    f"❌ {TASKS_SNAPSHOT_FILE} is a legacy read-only snapshot. Use the task APIs/UI to manage tasks."
)
_ENTERPRISE_INFO_READ_ONLY = (
    "❌ enterprise_info is shared company context and is read-only for agents. Ask an admin to update it."
)


def _string_argument(arguments: ToolArguments, name: str) -> str:
    value = arguments.get(name)
    return value if isinstance(value, str) else ""


def _is_tasks_snapshot(path: str) -> bool:
    return normalize_workspace_path(path) == TASKS_SNAPSHOT_FILE


def climbs_out(path: str) -> bool:
    """Whether the ``..`` segments of a relative path lead above the folder it starts in."""
    return posixpath.normpath(path).split("/", 1)[0] == ".."


def settle_tool_path(raw: str) -> str:
    """The one spelling of a tool path, or "" when it names nothing below the workspace root.

    The copy into a temporary workspace strips leading dots and composes Unicode, the write-back does not, so a tool that
    writes back uses this spelling for ``paths`` and for its own reads and writes. It drops leading ``../`` as the copy
    does: whoever has to refuse a path that climbs out checks ``climbs_out`` on the raw one first.
    """
    path = _normalize_tool_rel_path(raw)
    while (settled := _normalize_tool_rel_path(path)) != path:
        path = settled
    stored = normalize_workspace_path(path)
    if stored and posixpath.normpath(path) != stored and not climbs_out(path):
        # An inner ``..`` stays as written, unless resolving it leaves a space at an end of the path (``a/../ x.png``):
        # storage trims that space, a tool would write it into the name.
        return settle_tool_path(stored)
    return path if stored else ""


def read_only_refusal(path: str) -> str | None:
    """The reply to a tool that would save a file where agents may only read, or None when the path is their own."""
    if _is_tasks_snapshot(path):
        return _TASKS_SNAPSHOT_READ_ONLY
    if is_company_information(normalize_workspace_path(path)):
        return _ENTERPRISE_INFO_READ_ONLY
    return None


def name_refusal(argument: str, path: str, *, existing: bool = False) -> str | None:
    """The reply to a tool whose ``argument`` is a path no disk can hold, or None. An object store would take it.

    An ``existing`` file may have a longer name: one that such a store took can still be edited, renamed and deleted.
    """
    if names_fit_a_disk(path, None if existing else NAME_MAX_BYTES):
        return None
    return (
        f"❌ '{argument}' cannot be stored: a folder or file name can have at most {NAME_MAX_BYTES} bytes of UTF-8 "
        "and no NUL character"
    )


async def file_in_the_way(agent_id: uuid.UUID, path: str) -> str | None:
    """The first parent of a settled path, from the workspace root down, that is stored as a file, or None.

    No disk keeps anything below a file, while S3 would take the object. Each parent folder is probed once, but for one
    whose key names another file: the key of the folder ``a/notes `` read again is ``a/notes``.
    """
    storage = get_storage_backend()
    for parent in reversed(PurePosixPath(normalize_workspace_path(path)).parents[:-1]):
        key = f"{agent_id}/{parent}"
        if normalize_storage_key(key) == key and await storage.is_file(key):
            return str(parent)
    return None


def below_a_file(parent: str) -> str:
    """The reply to a tool that would save something below the file ``parent``."""
    return f"❌ {parent} is a file, so nothing can be saved below it."


async def _run_with_temp_workspace(
    agent_id: uuid.UUID,
    tenant_id: str | None,
    runner: TempWorkspaceRunner,
    *,
    paths: list[str] | None = None,
    sync_back: bool = False,
    company_files: bool = False,
) -> str:
    """Materialize a temporary workspace for tools that require local files.

    ``company_files`` is only for a tool whose result stays in the agent's workspace, never for one that sends a file
    out of the company.
    """
    temp_workspace = await _prepare_temp_workspace(
        agent_id, tenant_id=tenant_id, paths=paths, company_files=company_files
    )
    try:
        result = await runner(temp_workspace.root)
        if sync_back:
            flush_result = await flush_temp_workspace(temp_workspace, conflict_mode="fail")
            if flush_result["conflicted"]:
                conflict_list = ", ".join(flush_result["conflicted"][:5])
                return f"❌ Workspace sync conflict for: {conflict_list}"
        return result
    finally:
        temp_workspace.cleanup()


async def _execute_workspace_mutation(
    tool_name: str,
    arguments: ToolArguments,
    *,
    agent_id: uuid.UUID,
    session_id: str | None,
) -> str:
    """Handle shared workspace mutations for both direct and normal tool execution."""

    if tool_name == "write_file":
        path = _string_argument(arguments, "path")
        content = _string_argument(arguments, "content")
        if not path:
            return "❌ Missing required argument 'path' for write_file. Please provide a file path like 'skills/my-skill/SKILL.md'"
        if "content" not in arguments:
            return "❌ Missing required argument 'content' for write_file"
        if is_focus_file_path(path):
            return "❌ Focus is no longer stored in focus.md. Use upsert_focus_item or complete_focus_item."
        if (refusal := read_only_refusal(path) or name_refusal("path", normalize_workspace_path(path))) is not None:
            return refusal
        write_result = await write_workspace_file(
            agent_id=agent_id,
            path=path,
            content=content,
            actor_type="agent",
            actor_id=agent_id,
            operation="write",
            session_id=session_id,
            enforce_human_lock=True,
        )
        return (
            f"✅ Written to {write_result.path} ({len(content)} chars)"
            if write_result.ok
            else f"❌ {write_result.message}"
        )

    if tool_name == "move_file":
        source_path = _string_argument(arguments, "source_path")
        destination_path = _string_argument(arguments, "destination_path")
        if not source_path:
            return "❌ Missing required argument 'source_path' for move_file"
        if not destination_path:
            return "❌ Missing required argument 'destination_path' for move_file"
        if is_focus_file_path(source_path) or is_focus_file_path(destination_path):
            return "❌ Focus is no longer stored in focus.md. Use Focus tools instead."
        source, destination = normalize_workspace_path(source_path), normalize_workspace_path(destination_path)
        if is_company_information(source):
            return _ENTERPRISE_INFO_READ_ONLY
        refusal = (
            read_only_refusal(destination)
            or name_refusal("source_path", source, existing=True)
            or name_refusal("destination_path", destination)
        )
        if refusal is not None:
            return refusal
        move_result = await move_workspace_path(
            agent_id=agent_id,
            source_path=source_path,
            destination_path=destination_path,
            actor_type="agent",
            actor_id=agent_id,
            session_id=session_id,
            enforce_human_lock=True,
            overwrite=arguments.get("overwrite") is True,
        )
        return f"✅ {move_result.message}" if move_result.ok else f"❌ {move_result.message}"

    if tool_name == "delete_file":
        path = _string_argument(arguments, "path")
        if is_focus_file_path(path):
            return "❌ Focus is no longer stored in focus.md. Use Focus tools instead."
        if is_company_information(normalize_workspace_path(path)):
            return _ENTERPRISE_INFO_READ_ONLY
        if (refusal := name_refusal("path", normalize_workspace_path(path), existing=True)) is not None:
            return refusal
        delete_result = await delete_workspace_file(
            agent_id=agent_id,
            path=path,
            actor_type="agent",
            actor_id=agent_id,
            session_id=session_id,
            enforce_human_lock=True,
        )
        return f"✅ Deleted {delete_result.path}" if delete_result.ok else f"❌ {delete_result.message}"

    if tool_name == "edit_file":
        path = _string_argument(arguments, "path")
        old_string = _string_argument(arguments, "old_string")
        new_string = _string_argument(arguments, "new_string")
        if not path:
            return "❌ Missing required argument 'path' for edit_file"
        if "old_string" not in arguments:
            return "❌ Missing required argument 'old_string' for edit_file"
        if "new_string" not in arguments:
            return "❌ Missing required argument 'new_string' for edit_file"

        replace_all = arguments.get("replace_all") is True
        storage = get_storage_backend()
        storage_key, normalized_path, _ = _tool_storage_key(
            agent_id,
            path,
            None,
            normalize_workspace_path_fn=normalize_workspace_path,
            normalize_tool_rel_path=_normalize_tool_rel_path,
            is_enterprise_info_path=_is_enterprise_info_path,
            normalize_storage_key_fn=normalize_storage_key,
        )
        # The path drops leading dots, so ``.focus.md`` is an edit of ``focus.md``: the file that would change is checked.
        if is_focus_file_path(normalized_path):
            return "❌ Focus is no longer stored in focus.md. Use upsert_focus_item or complete_focus_item."
        refusal = read_only_refusal(normalized_path) or name_refusal("path", normalized_path, existing=True)
        if refusal is not None:
            return refusal
        if not await storage.is_file(storage_key):
            return f"File not found: {path}"

        max_bytes = get_settings().WORKSPACE_FILE_CONTENT_MAX_BYTES
        try:
            raw = await storage.read_bytes_bounded(storage_key, max_bytes)
        except StorageReadLimitExceededError:
            return (
                f"❌ {path} is larger than the {max_bytes}-byte limit for edit_file, so it was not changed. "
                "Read the part you need with read_file (offset and limit), or replace the whole file with write_file."
            )
        try:
            content = raw.decode("utf-8")
        except UnicodeDecodeError:
            return (
                f"❌ {path} is not valid UTF-8 text, so edit_file cannot change it without corrupting it; "
                "it was left unchanged. Replace the whole file with write_file if you mean to overwrite it."
            )
        if old_string not in content:
            return (
                f"❌ 'old_string' not found in {path}. Please check the exact text including whitespace and newlines."
            )
        count = content.count(old_string)
        if count > 1 and not replace_all:
            return f"❌ 'old_string' appears {count} times in {path}. Use replace_all=true or provide more context to make the match unique."

        new_content = (
            content.replace(old_string, new_string) if replace_all else content.replace(old_string, new_string, 1)
        )
        write_result = await write_workspace_file(
            agent_id=agent_id,
            path=normalized_path,
            content=new_content,
            actor_type="agent",
            actor_id=agent_id,
            operation="edit",
            session_id=session_id,
            enforce_human_lock=True,
        )
        replaced = count if replace_all else 1
        return (
            f"✅ Replaced {replaced} occurrence(s) in {write_result.path}"
            if write_result.ok
            else f"❌ {write_result.message}"
        )

    return f"Tool {tool_name} does not support workspace mutation execution"
