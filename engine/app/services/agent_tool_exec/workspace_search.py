"""Resumable search using bounded directory pages and origin content windows.

Budgets bound origin reads, consumed entries and completed lines, not backend
listing internals, spill reconstruction, or Python regex time/memory per line.
The line loop pauses for other work every LINES_PER_PAUSE (200) lines, so a slow
pattern can run over 200 lines before the next pause.

A listed batch lives for one page. Changes to the entries a page walks from a
batch are not seen: a file added among them is left out, also after the last name
if the batch reached the end of the folder, and a deleted file that passes the
filters is reported as unreadable when it is read. Entries the page did not reach
are listed again by the next page.
"""

import fnmatch
import json
import re
from collections import deque
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Final, Literal, assert_never

import anyio
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import HTTPException

from app.services.storage_runtime.base import (
    StorageBackend,
    StorageConditionalRaceError,
    StorageEntry,
    walk_order,
)
from app.services.storage_runtime.fallback import FallbackStorageBackend

from .workspace_search_content import OpenWindow, SearchLine, feed_window, take_line
from .workspace_search_cursor import (
    CONTENT_BYTES,
    FILE_BYTES,
    LINE_STEPS,
    SCAN_STEPS,
    DirectoryPosition,
    FilePosition,
    SearchPosition,
    SearchQuery,
)
from .workspace_search_scope import search_key_allowed

LINES_PER_PAUSE: Final = 200
_BINARY_SUFFIXES: Final = frozenset(
    {".pyc", ".pyo", ".so", ".dll", ".exe", ".bin", ".png", ".jpg", ".jpeg", ".gif", ".zip", ".tar", ".gz"}
)
type StopReason = Literal["exhausted", "result_limit", "scan_budget", "content_budget", "line_budget"]


@dataclass(slots=True)
class _Batch:
    """The entries of one folder that are listed and not yet consumed."""

    entries: deque[StorageEntry]
    more: bool


async def search_page(storage: StorageBackend, position: SearchPosition) -> str:
    query = position.query
    regex = re.compile(query.pattern, re.IGNORECASE if query.ignore_case else 0)
    directories = list(position.directories)
    batches: dict[str, _Batch] = {}
    window = None if position.pending is None else OpenWindow(position.pending)
    unreadable = position.unreadable
    results: list[str] = []
    issues: list[str] = []
    files_searched: set[str] = set()
    steps = content_bytes = lines_scanned = 0
    reason: StopReason = "exhausted"
    read_amplification = _read_amplification(storage)
    reservation = FILE_BYTES * read_amplification
    if reservation > CONTENT_BYTES:
        return "Search failed: configured storage read amplification exceeds content budget"
    while directories or window is not None:
        # The line count stands still while the walk goes through folders, so those passes always pause.
        if window is None or lines_scanned % LINES_PER_PAUSE == 0:
            await anyio.lowlevel.checkpoint()
        while directories and directories[-1].done:
            directories.pop()
        if not directories and window is None:
            break
        if len(results) == query.limit:
            reason = "result_limit"
            break
        if lines_scanned == LINE_STEPS:
            reason = "line_budget"
            break
        if window is not None:
            key = window.position.key
            files_searched.add(key)
            line_or_window = await take_line(window, position.started)
            match line_or_window:
                case SearchLine(text=text, number=line_number, last=last):
                    if regex.search(text):
                        results.append(f"{_display(key, query)}:{line_number}: {text.strip()[:100]}")
                    lines_scanned += 1
                    if last:
                        window = None
                    continue
                case None:
                    window = None
                    continue
                case FilePosition() as unfinished:
                    window = OpenWindow(unfinished)
                case _:
                    assert_never(line_or_window)
            if CONTENT_BYTES - content_bytes < reservation:
                reason = "content_budget"
                break
            display = _display(key, query)
            if not search_key_allowed(storage, key, query.root):
                issues.append(f"{display}: access denied")
                unreadable += 1
                window = None
                continue
            try:
                data = await storage.read_bytes_bounded(key, FILE_BYTES, offset=unfinished.offset)
            except OSError, HTTPException, BotoCoreError, ClientError, StorageConditionalRaceError:
                content_bytes += reservation
                issues.append(f"{display}: content unreadable")
                unreadable += 1
                window = None
            else:
                content_bytes += len(data) * read_amplification
                window = OpenWindow(feed_window(unfinished, data, FILE_BYTES))
            continue
        if steps == SCAN_STEPS:
            reason = "scan_budget"
            break
        directory = directories[-1]
        if not search_key_allowed(storage, directory.key, query.root):
            issues.append(f"{_display(directory.key, query)}: access denied")
            unreadable += 1
            directories.pop()
            continue
        steps += 1
        batch = batches.get(directory.key)
        if batch is None or not batch.entries:
            try:
                page = await storage.list_dir_page(directory.key, limit=SCAN_STEPS - steps + 1, after=directory.after)
            except OSError, HTTPException, BotoCoreError, ClientError:
                issues.append(f"{_display(directory.key, query)}: directory unreadable")
                unreadable += 1
                directories.pop()
                continue
            if not page.entries:
                if page.has_more:
                    return "Search failed: storage listing returned no resumable position"
                directories.pop()
                continue
            batch = _Batch(deque(page.entries), page.has_more)
            batches[directory.key] = batch
        entry = batch.entries.popleft()
        order = walk_order(entry)
        if order <= directory.after or entry.key != f"{directory.key}/{entry.name}":
            return "Search failed: invalid storage listing position"
        done = not batch.entries and not batch.more
        directories[-1] = DirectoryPosition(key=directory.key, after=order, done=done)
        if entry.name.startswith(".") or not search_key_allowed(storage, entry.key, query.root):
            continue
        if entry.is_dir:
            if directories[-1].done:
                directories.pop()
            directories.append(DirectoryPosition(key=entry.key))
            continue
        display = _display(entry.key, query)
        if not (
            fnmatch.fnmatch(PurePosixPath(display).name, query.file_pattern)
            or fnmatch.fnmatch(display, query.file_pattern)
        ):
            continue
        if PurePosixPath(display).suffix.lower() in _BINARY_SUFFIXES:
            continue
        window = OpenWindow(FilePosition(key=entry.key))
    pending = None if window is None else window.captured()
    exhausted = not directories and pending is None
    next_position = SearchPosition(
        query=query, directories=tuple(directories), pending=pending, unreadable=unreadable, started=position.started
    )
    metadata = {
        "exhausted": exhausted,
        "complete": exhausted and unreadable == 0,
        "stop_reason": reason,
        "next_cursor": None if exhausted else await next_position.encode(),
        "unreadable_files": unreadable,
        "issues": issues,
        "entries_scanned": steps,
        "content_bytes": content_bytes,
        "lines_scanned": lines_scanned,
    }
    header = (
        f"🔍 Found {len(results)}+ match(es) in {len(files_searched)} file(s) for pattern '{query.pattern}':"
        if results
        else f"No matches found for pattern '{query.pattern}' in {len(files_searched)} file(s)"
    )
    return "\n".join([header, *results, "Search page: " + json.dumps(metadata, ensure_ascii=True)])


def _display(key: str, query: SearchQuery) -> str:
    relative = key.removeprefix(query.root.rstrip("/") + "/")
    return f"{query.display.rstrip('/')}/{relative}".strip("/") if query.display else relative


def _read_amplification(storage: StorageBackend) -> int:
    if isinstance(storage, FallbackStorageBackend):
        return _read_amplification(storage.primary) + _read_amplification(storage.fallback)
    return 1
