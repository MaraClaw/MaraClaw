"""Agent-scoped storage helpers.

This module centralizes how agent and tenant workspace keys are built so
channel handlers and background services do not manually assemble
`workspace/uploads/...` paths all over the codebase.
"""

from __future__ import annotations

import secrets
import uuid
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal, override
from unicodedata import category

from app.services.storage_runtime.base import ConditionalWriteResult, WriteCondition
from app.services.storage_runtime.facade import get_storage_backend, guess_content_type
from app.services.storage_runtime.upload_source import UploadSource
from app.services.storage_runtime.utils import normalize_storage_key

MAX_FILENAME_BYTES: Final = 255  # the usual limit of a file system for one name
RANDOM_UPLOAD_NAMES: Final = 6


@dataclass(slots=True)
class UploadStorageError(RuntimeError):
    code: Literal["create_not_confirmed", "filename_collision"]

    @override
    def __str__(self) -> str:
        return self.code


def sanitize_filename(filename: str, fallback: str = "file.bin") -> str:
    name = "".join("_" if char in "/\\" or category(char) == "Cc" else char for char in filename).strip()
    if not name or name in (".", ".."):
        return fallback
    suffix = Path(name.lstrip(".")).suffix
    if len(suffix.encode("utf-8")) > 32:
        suffix = ""
    stem = name.removesuffix(suffix)
    return stem.encode("utf-8")[: 240 - len(suffix.encode("utf-8"))].decode("utf-8", errors="ignore") + suffix


def upload_names(filename: str) -> Iterator[str]:
    """The names to try for an upload: its own, ``_1``, then random endings."""
    yield filename
    suffix = Path(filename.lstrip(".")).suffix
    if len(suffix.encode("utf-8")) > 32:  # not an extension, as in sanitize_filename
        suffix = ""
    stem = filename.removesuffix(suffix)
    for number in range(RANDOM_UPLOAD_NAMES + 1):
        ending = "_1" if number == 0 else f"_{secrets.token_hex(4)}"
        tail = f"{ending}{suffix}"
        room = MAX_FILENAME_BYTES - len(tail.encode("utf-8"))
        yield stem.encode("utf-8")[:room].decode("utf-8", errors="ignore") + tail


def agent_storage_key(agent_id: uuid.UUID | str, rel_path: str = "") -> str:
    prefix = str(agent_id)
    rel = normalize_storage_key(rel_path)
    return f"{prefix}/{rel}" if rel else prefix


def agent_workspace_key(agent_id: uuid.UUID | str, rel_path: str = "") -> str:
    rel = normalize_storage_key(rel_path)
    workspace_rel = f"workspace/{rel}" if rel else "workspace"
    return agent_storage_key(agent_id, workspace_rel)


def agent_upload_key(agent_id: uuid.UUID | str, filename: str) -> str:
    safe_name = sanitize_filename(filename)
    return agent_workspace_key(agent_id, f"uploads/{safe_name}")


def tenant_storage_key(tenant_id: uuid.UUID | str, rel_path: str = "") -> str:
    prefix = normalize_storage_key(f"enterprise_info_{tenant_id}")
    rel = normalize_storage_key(rel_path)
    return f"{prefix}/{rel}" if rel else prefix


async def store_agent_bytes(
    agent_id: uuid.UUID | str,
    rel_path: str,
    data: bytes,
    *,
    content_type: str | None = None,
) -> str:
    key = agent_storage_key(agent_id, rel_path)
    storage = get_storage_backend()
    await storage.write_bytes(
        key,
        data,
        content_type=content_type or guess_content_type(Path(rel_path).name),
    )
    return key


async def store_agent_upload(
    agent_id: uuid.UUID | str,
    filename: str,
    data: bytes,
    *,
    content_type: str | None = None,
) -> tuple[str, str, None]:
    """Store an upload and return ``(key, workspace_path, None)``.

    No caller reads a local path, so none is materialized; the third slot only keeps existing unpacking intact.
    """
    storage = get_storage_backend()
    return await _publish_upload(
        agent_id, filename, content_type, lambda key, kind: storage.create_bytes_if_absent(key, data, kind)
    )


async def store_agent_upload_source(
    agent_id: uuid.UUID | str,
    filename: str,
    source: UploadSource,
    *,
    content_type: str | None = None,
) -> tuple[str, str, None]:
    """``store_agent_upload`` for a body in an open file, streamed by the source-based conditional create.

    The caller owns ``source`` and closes it. A name already taken sends the same source again, rewound, under the next.
    """
    storage = get_storage_backend()
    return await _publish_upload(
        agent_id,
        filename,
        content_type,
        lambda key, kind: storage.write_source_if_match(
            key, source, condition=WriteCondition(require_absent=True), content_type=kind
        ),
    )


async def _publish_upload(
    agent_id: uuid.UUID | str,
    filename: str,
    content_type: str | None,
    create: Callable[[str, str], Awaitable[ConditionalWriteResult]],
) -> tuple[str, str, None]:
    for candidate in upload_names(sanitize_filename(filename)):
        key = agent_workspace_key(agent_id, f"uploads/{candidate}")
        result = await create(key, content_type or guess_content_type(candidate))
        if result.ok:
            return key, f"workspace/uploads/{candidate}", None
        if not result.conflict:
            raise UploadStorageError("create_not_confirmed")
    raise UploadStorageError("filename_collision")
