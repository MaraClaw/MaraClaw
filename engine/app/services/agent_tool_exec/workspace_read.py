from __future__ import annotations

import asyncio
import codecs
import fnmatch
import json
import re
import uuid
from bisect import bisect_right
from collections.abc import AsyncGenerator, Callable
from contextlib import aclosing
from itertools import accumulate
from pathlib import Path
from typing import Final

from app.services.storage_runtime.base import StorageBackend, StorageEntry

from .workspace_read_window import LineWindow
from .workspace_search import search_page
from .workspace_search_cursor import FILE_BYTES, InvalidSearchCursorError, SearchQuery, parse_position
from .workspace_search_scope import search_key_allowed, search_path_allowed

READ_CHUNK_BYTES: Final = FILE_BYTES
MAX_READ_CHUNK_BYTES: Final = 4 * FILE_BYTES
LIST_ROWS: Final = 200
# A page (its rows, its header and its last line) must stay below ``TOOL_RESULT_MAX_CHARS`` of ``llm/tool_result.py``.
LIST_CHARS: Final = 50_000
COUNTS_AT_ONCE: Final = 4
_WIDEST_COUNT: Final = 999_999_999

type StorageBackendFactory = Callable[[], StorageBackend]
type ToolStorageKeyFn = Callable[[uuid.UUID, str, str | None], tuple[str, str, bool]]
type DisplaySizeFn = Callable[[int], str]
type StorageWalkFn = Callable[[StorageBackend, str], AsyncGenerator[StorageEntry]]
type RelativeDisplayFn = Callable[[str, str, str], str]


def _display_size(size_bytes: int) -> str:
    return f"{size_bytes}B" if size_bytes < 1024 else f"{size_bytes / 1024:.1f}KB"


async def _storage_list_dir(
    agent_id: uuid.UUID,
    rel_path: str,
    tenant_id: str | None = None,
    *,
    after: str = "",
    get_storage_backend: StorageBackendFactory,
    tool_storage_key: ToolStorageKeyFn,
    display_size: DisplaySizeFn,
) -> str:
    storage = get_storage_backend()
    storage_key, normalized, _is_enterprise = tool_storage_key(agent_id, rel_path, tenant_id)

    is_dir = await storage.is_dir(storage_key)
    if not is_dir and await storage.exists(storage_key):
        return f"Path is not a directory: {rel_path}"
    if not is_dir and normalized:
        return f"Directory not found: {rel_path or '/'}"

    entries = await storage.list_dir(storage_key) if is_dir else []
    visible = sorted((entry for entry in entries if not entry.name.startswith(".")), key=_row_order)
    shared_folder = not normalized and tenant_id not in (None, "")
    dir_count = sum(entry.is_dir for entry in visible) + shared_folder
    file_count = sum(not entry.is_dir for entry in visible)
    if not dir_count and not file_count:
        return f"📂 {rel_path or 'root'}: Empty directory (0 files, 0 folders)"

    start = bisect_right(visible, _last_shown(visible, after), key=_row_order) if after else 0
    page = _fitting(visible[start : start + LIST_ROWS], display_size)
    child_counts = await _child_counts(storage, [entry for entry in page if entry.is_dir])

    items: list[str] = []
    if shared_folder and not after:
        items.append("  📁 enterprise_info/ (shared company info)")
    items.extend(_list_row(entry, child_counts.get(entry.key, 0), display_size) for entry in page)
    remaining = len(visible) - start - len(page)
    if remaining:
        last = page[-1]
        marker = json.dumps(f"{last.name}/" if last.is_dir else last.name, ensure_ascii=False)
        hint = f"To continue, call list_files with the same path and after={marker}"
        items.append(f"  ... [{remaining} more entries not shown. {hint}]")
    if not items:
        items.append(f"  No entries after {json.dumps(after, ensure_ascii=False)}.")
    header = f"📂 {rel_path or 'root'}: {dir_count} folder(s), {file_count} file(s)\n"
    return header + "\n".join(items)


def _row_order(entry: StorageEntry) -> tuple[bool, str]:
    return (not entry.is_dir, entry.name)


def _last_shown(visible: list[StorageEntry], after: str) -> tuple[bool, str]:
    """The place of ``after`` in the row order; a name without a slash is a folder only when no file has it."""
    is_folder = after.endswith("/") or {entry.is_dir for entry in visible if entry.name == after} == {True}
    return (not is_folder, after.removesuffix("/"))


def _list_row(entry: StorageEntry, item_count: int, display_size: DisplaySizeFn) -> str:
    if entry.is_dir:
        return f"  📁 {entry.name}/ ({item_count} items)"
    return f"  📄 {entry.name} ({display_size(entry.size)})"


def _fitting(entries: list[StorageEntry], display_size: DisplaySizeFn) -> list[StorageEntry]:
    """The first entries whose rows have at most ``LIST_CHARS`` characters together, and at least one.

    The items of a folder are counted only once it is on the page, so its row is measured with the widest count.
    """
    ends = accumulate(len(_list_row(entry, _WIDEST_COUNT, display_size)) + 1 for entry in entries)
    return entries[: max(1, sum(end <= LIST_CHARS for end in ends))]


async def _child_counts(storage: StorageBackend, folders: list[StorageEntry]) -> dict[str, int]:
    """The visible items of each folder by its key, ``COUNTS_AT_ONCE`` listings at a time; 0 if a listing fails."""
    counts: dict[str, int] = {}
    pending = iter(folders)

    async def count() -> None:
        for folder in pending:
            try:
                children = await storage.list_dir(folder.key)
            except Exception:
                children = []
            counts[folder.key] = sum(not child.name.startswith(".") for child in children)

    async with asyncio.TaskGroup() as group:
        for _ in range(min(COUNTS_AT_ONCE, len(folders))):
            _ = group.create_task(count())
    return counts


async def _storage_read_file(
    agent_id: uuid.UUID,
    rel_path: str,
    tenant_id: str | None = None,
    offset: int = 0,
    limit: int = 2000,
    *,
    get_storage_backend: StorageBackendFactory,
    tool_storage_key: ToolStorageKeyFn,
) -> str:
    storage = get_storage_backend()
    storage_key, normalized, _ = tool_storage_key(agent_id, rel_path, tenant_id)
    if not normalized:
        return "File not found: root"
    if not await storage.is_file(storage_key):
        return f"File not found: {rel_path}"
    try:
        window = LineWindow(max(0, offset), max(0, limit))
        total_lines = await _feed_window(storage, storage_key, window)
        start = window.start
        end = start + len(window.rows)
        output = "\n".join(window.rows)
        if total_lines is None:
            output += f"\n\n... [more lines not shown; continue with offset={end}]"
            return f"📄 {rel_path} (lines {start + 1}-{end}; more lines follow)\n" + output
        if start >= total_lines > 0:
            return f"Offset {offset} exceeds file length ({total_lines} lines total)"
        end = min(total_lines, end)
        if total_lines > end:
            output += f"\n\n... [{total_lines - end} more lines not shown, lines {end + 1}-{total_lines}; continue with offset={end}]"
        header = f"📄 {rel_path} (lines {start + 1 if total_lines else 0}-{end} of {total_lines})\n"
        return header + output
    except Exception as error:
        return f"Read failed: {error}"


async def _feed_window(storage: StorageBackend, storage_key: str, window: LineWindow) -> int | None:
    """Stream the file into ``window`` in ranged reads; the file's line count, or ``None``.

    The first read is ``READ_CHUNK_BYTES`` and each later one doubles up to ``MAX_READ_CHUNK_BYTES``, so a small file
    costs one read and a deep page costs few round trips while no more than the cap is held. ``None`` means reading
    stopped at a chunk that showed a line after the window with more of the file still unread, so the total is
    unknown. A chunk that ends the file is always counted to its end, which keeps the exact totals a file read whole
    used to report. Each chunk is decoded by one incremental decoder, so a character cut by a chunk boundary decodes
    as it does in a whole read, with the same replacement of invalid bytes.
    """
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    position = 0
    size = READ_CHUNK_BYTES
    while True:
        data = await storage.read_bytes_bounded(storage_key, size, offset=position)
        end_of_file = len(data) < size
        window.feed(decoder.decode(data, final=end_of_file))
        if end_of_file:
            return window.finish()
        if window.more:
            return None
        position += len(data)
        size = min(2 * size, MAX_READ_CHUNK_BYTES)


def _storage_walk_files(storage: StorageBackend, root_key: str) -> AsyncGenerator[StorageEntry]:
    return storage.walk(root_key)


def _relative_storage_display(entry_key: str, base_key: str, display_base: str) -> str:
    rel = entry_key.removeprefix(base_key.rstrip("/") + "/")
    return f"{display_base.rstrip('/')}/{rel}".strip("/") if display_base else rel


async def _storage_search_files(
    agent_id: uuid.UUID,
    pattern: str,
    path: str = ".",
    file_pattern: str = "*",
    ignore_case: bool = False,
    tenant_id: str | None = None,
    *,
    cursor: str | None = None,
    limit: int = 50,
    get_storage_backend: StorageBackendFactory,
    tool_storage_key: ToolStorageKeyFn,
    storage_walk_files: StorageWalkFn,
    relative_storage_display: RelativeDisplayFn,
) -> str:
    del storage_walk_files, relative_storage_display
    if isinstance(limit, bool) or not 1 <= limit <= 50:
        return "Invalid search_files limit: expected an integer between 1 and 50"
    if not search_path_allowed(path):
        return "Access denied for this path"
    storage = get_storage_backend()
    rel_path = "" if path in ("", ".") else path
    base_key, normalized, enterprise = tool_storage_key(agent_id, rel_path, tenant_id)
    if enterprise and tenant_id in (None, ""):
        return f"Directory not found: {path}"
    query = SearchQuery(
        agent=str(agent_id),
        tenant=tenant_id,
        root=base_key,
        display=normalized,
        pattern=pattern,
        file_pattern=file_pattern,
        ignore_case=ignore_case,
        limit=limit,
    )
    if not search_key_allowed(storage, base_key, base_key):
        return "Access denied for this path"
    try:
        position = await parse_position(cursor, query)
        if cursor is None and normalized and not await storage.is_dir(base_key):
            return f"Directory not found: {path}"
        return await search_page(storage, position)
    except re.error as error:
        return f"Invalid regex pattern: {error}"
    except InvalidSearchCursorError as error:
        return str(error)


async def _storage_find_files(
    agent_id: uuid.UUID,
    pattern: str,
    path: str = ".",
    tenant_id: str | None = None,
    *,
    get_storage_backend: StorageBackendFactory,
    tool_storage_key: ToolStorageKeyFn,
    storage_walk_files: StorageWalkFn,
    relative_storage_display: RelativeDisplayFn,
    display_size: DisplaySizeFn,
) -> str:
    storage = get_storage_backend()
    rel_path = "" if path in ("", ".") else path
    base_key, normalized, _ = tool_storage_key(agent_id, rel_path, tenant_id)
    is_dir = await storage.is_dir(base_key)
    if not is_dir and normalized:
        return f"Directory not found: {path}"
    total = 0
    shown: list[tuple[StorageEntry, str]] = []
    if is_dir:
        async with aclosing(storage_walk_files(storage, base_key)) as entries:
            async for entry in entries:
                rel_display = relative_storage_display(entry.key, base_key, normalized)
                if fnmatch.fnmatch(rel_display, pattern) or fnmatch.fnmatch(Path(rel_display).name, pattern):
                    total += 1
                    if len(shown) < 100:
                        shown.append((entry, rel_display))
    if not total:
        return f"No files matching pattern: {pattern}"
    results: list[str] = []
    dir_count = 0
    file_count = 0
    for entry, rel_display in shown:
        if entry.is_dir:
            dir_count += 1
            results.append(f"📁 {rel_display}/")
        else:
            file_count += 1
            results.append(f"📄 {rel_display} ({display_size(entry.size)})")
    return f"📂 Found {total} item(s) ({dir_count} dirs, {file_count} files) matching '{pattern}':\n" + "\n".join(
        results
    )
