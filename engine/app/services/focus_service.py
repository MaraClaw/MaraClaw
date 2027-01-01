"""Structured Focus service backed exclusively by the focus DAO."""

from __future__ import annotations

import hashlib
import re
import unicodedata
import uuid
from datetime import UTC, datetime
from typing import TypedDict

from app.core.domain.focus import FocusKind, FocusStatus
from app.core.json_types import JsonObject
from app.dao.focus_dao import agent_focus_item_dao
from app.records.focus import AgentFocusItemRecord
from app.services.storage_runtime.utils import normalize_storage_key


class SerializedFocusItem(TypedDict):
    id: str
    agent_id: str
    key: str
    title: str | None
    description: str
    status: FocusStatus
    kind: FocusKind
    source: str
    metadata: JsonObject
    sort_order: int
    completed_at: str | None
    created_at: str | None
    updated_at: str | None


_KEY_SEPARATORS = re.compile(r"[^a-z0-9\u4e00-\u9fff]+")
_MAX_SLUG_LENGTH = 80
_DIGEST_LENGTH = 16
_MAX_KEY_LENGTH = 200


def slugify_focus_key(value: str, *, fallback: str = "focus") -> str:
    """Create a stable ASCII-ish key usable as focus_ref."""
    raw = (value or "").strip().lower()
    raw = _KEY_SEPARATORS.sub("_", raw)
    raw = re.sub(r"_+", "_", raw).strip("_")
    return (raw or fallback)[:_MAX_SLUG_LENGTH]


def _is_word_character(char: str) -> bool:
    return unicodedata.category(char)[0] in "LMN"


def _normalize_description(description: str) -> str:
    folded = unicodedata.normalize("NFC", description).casefold()
    return " ".join("".join(char if _is_word_character(char) else " " for char in folded).split())


def _slug_drops_letters(description: str) -> bool:
    dropped = _KEY_SEPARATORS.finditer(description.strip().lower())
    return any(_is_word_character(char) for match in dropped for char in match.group())


def _holds_description(item: AgentFocusItemRecord | None, description: str) -> bool:
    return item is not None and _normalize_description(item.description) == _normalize_description(description)


def _digest_focus_key(description: str) -> str:
    text = _normalize_description(description)
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:_DIGEST_LENGTH]
    prefix = slugify_focus_key(text)[: _MAX_SLUG_LENGTH - 1 - _DIGEST_LENGTH].rstrip("_")
    return f"{prefix}_{digest}"


def _scoped_key(key: str, kind: FocusKind) -> str:
    key = key[:_MAX_KEY_LENGTH]
    if kind == "system" and not key.startswith("system:"):
        key = f"system:{key}"[:_MAX_KEY_LENGTH]
    return key


def is_focus_file_path(path: str | None) -> bool:
    """Whether a path below an agent's root names a retired Focus file, by the file it reaches: ``x/../focus.md`` does."""
    return normalize_storage_key(path or "").lower() in {"focus.md", "agenda.md"}


def _serialize_focus_item(item: AgentFocusItemRecord) -> SerializedFocusItem:
    return {
        "id": str(item.id),
        "agent_id": str(item.agent_id),
        "key": item.key,
        "title": item.title,
        "description": item.description or item.key,
        "status": item.status,
        "kind": item.kind,
        "source": item.source,
        "metadata": item.item_metadata or {},
        "sort_order": item.sort_order,
        "completed_at": item.completed_at.isoformat() if item.completed_at else None,
        "created_at": item.created_at.isoformat() if item.created_at else None,
        "updated_at": item.updated_at.isoformat() if item.updated_at else None,
    }


async def list_focus_items(agent_id: uuid.UUID, *, include_completed: bool = True) -> list[SerializedFocusItem]:
    items = await agent_focus_item_dao.list_for_agent(agent_id, include_completed=include_completed)
    return [_serialize_focus_item(item) for item in items]


async def upsert_focus_item(
    agent_id: uuid.UUID,
    *,
    key: str | None,
    title: str | None = None,
    description: str,
    status: FocusStatus = FocusStatus.IN_PROGRESS,
    kind: FocusKind = FocusKind.NORMAL,
    source: str = "user",
    metadata: JsonObject | None = None,
) -> SerializedFocusItem:
    desc = (description or "").strip()
    explicit_key = (key or "").strip()
    item_key = _scoped_key(explicit_key or slugify_focus_key(desc), kind)
    item = await agent_focus_item_dao.get_by_key(agent_id, item_key)
    if not explicit_key and _slug_drops_letters(desc) and not _holds_description(item, desc):
        # Distinct non-ASCII texts collapse to one slug: only a legacy row holding this very text keeps the slug key.
        item_key = _scoped_key(_digest_focus_key(desc), kind)
        item = await agent_focus_item_dao.get_by_key(agent_id, item_key)
    if item:
        updates: dict[str, str | datetime | JsonObject | None] = {
            "description": desc or item.description or item_key,
            "status": status,
            "kind": kind,
            "source": source or item.source or "user",
            "completed_at": datetime.now(UTC) if status == "completed" else None,
        }
        if title is not None:
            updates["title"] = title
        if metadata is not None and metadata:
            updates["item_metadata"] = {**(item.item_metadata or {}), **metadata}
        updated = await agent_focus_item_dao.update(db_obj=item, obj_in=updates)
        return _serialize_focus_item(updated)

    max_order = await agent_focus_item_dao.max_sort_order(agent_id)
    created = await agent_focus_item_dao.create(
        obj_in={
            "agent_id": agent_id,
            "key": item_key,
            "title": title,
            "description": desc or item_key,
            "status": status,
            "kind": kind,
            "source": source or "user",
            "item_metadata": metadata or {},
            "sort_order": max_order + 1,
            "completed_at": datetime.now(UTC) if status == "completed" else None,
        }
    )
    return _serialize_focus_item(created)


async def ensure_focus_item(
    agent_id: uuid.UUID,
    *,
    focus_ref: str | None,
    title: str | None = None,
    description: str,
    system: bool = False,
    source: str = "trigger",
) -> str:
    item = await upsert_focus_item(
        agent_id,
        key=focus_ref,
        title=title,
        description=description,
        status=FocusStatus.IN_PROGRESS,
        kind=FocusKind.SYSTEM if system else FocusKind.NORMAL,
        source=source,
    )
    return item["key"]


async def complete_focus_item(agent_id: uuid.UUID, *, key: str) -> SerializedFocusItem | None:
    item = await agent_focus_item_dao.get_by_key(agent_id, key)
    if not item:
        return None
    updated = await agent_focus_item_dao.update(
        db_obj=item,
        obj_in={"status": FocusStatus.COMPLETED, "completed_at": datetime.now(UTC)},
    )
    return _serialize_focus_item(updated)


async def render_focus_context(agent_id: uuid.UUID) -> str:
    items = await list_focus_items(agent_id, include_completed=True)
    active = [i for i in items if i["status"] != "completed" and i["kind"] != "system"]
    system = [i for i in items if i["status"] != "completed" and i["kind"] == "system"]
    completed = [i for i in items if i["status"] == "completed"][:12]
    lines: list[str] = []
    if active:
        lines.append("In Progress")
        for i in active:
            if i.get("title") not in (None, ""):
                lines.append(f"- {i['title']} ({i['key']}): {i['description']}")
            else:
                lines.append(f"- {i['key']}: {i['description']}")
    if system:
        if lines:
            lines.append("")
        lines.append("System Focus")
        for i in system:
            if i.get("title") not in (None, ""):
                lines.append(f"- {i['title']} ({i['key']}): {i['description']}")
            else:
                lines.append(f"- {i['key']}: {i['description']}")
    if completed:
        if lines:
            lines.append("")
        lines.append("Recently Completed")
        for i in completed:
            if i.get("title") not in (None, ""):
                lines.append(f"- {i['title']} ({i['key']}): {i['description']}")
            else:
                lines.append(f"- {i['key']}: {i['description']}")
    return "\n".join(lines)
