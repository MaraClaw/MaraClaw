"""Public pages API - serves published HTML without authentication."""

import uuid
from typing import Annotated

import anyio
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from app.config import get_settings
from app.core.domain.agents import PermissionAccessLevel
from app.core.domain.users import UserRole
from app.core.permissions import check_agent_access
from app.core.security import get_current_user
from app.dao.published_page_dao import published_page_dao
from app.records.published_page import PublishedPageRecord
from app.records.user import UserRecord
from app.schemas.content_response_catalog import (
    MAX_PUBLISHED_PAGE_CURSOR_LENGTH,
    DeletedAcknowledgement,
    PublishedPageCursor,
    PublishedPageCursorPage,
    PublishedPageResponse,
)
from app.services.file_storage_paths import require_member_visible_path
from app.services.storage import get_storage_backend, normalize_storage_key
from app.services.storage_runtime import LocalStorageBackend, StorageBackend, StorageReadLimitExceededError
from app.services.storage_runtime.base import StorageReadChangedError
from app.services.storage_runtime.bounded import read_bounded
from app.services.storage_runtime.file_stream import etag_matches, file_etag

# Public router - no /api prefix, no auth
public_router = APIRouter(tags=["pages"])

# Authenticated router - under /api prefix
router = APIRouter(prefix="/pages", tags=["pages"])
# Publishing reads the source file from storage, so it is mounted without `bind_crud_connection`.
publish_router = APIRouter(prefix="/pages", tags=["pages"])

# ── Public render (NO auth) ────────────────────────────


async def _page_source(storage: StorageBackend, key: str, if_none_match: str) -> tuple[str, bytes | None]:
    """The page's weak tag and its bytes, or None for the bytes while the browser already holds this version."""
    limit = get_settings().PUBLISHED_PAGE_MAX_BYTES
    if isinstance(storage, LocalStorageBackend):
        # A local version hashes the whole file, so the tag comes from the open file's time and size.
        if (opened := await storage.open_local_file(key)) is None:
            raise FileNotFoundError(key)
        stream, info = opened
        with stream:
            if info.st_size > limit:
                raise StorageReadLimitExceededError(limit, info.st_size)
            etag = f"W/{file_etag(info)}"
            if etag_matches(if_none_match, etag):
                return etag, None
            return etag, await anyio.to_thread.run_sync(read_bounded, stream, limit)
    if if_none_match:
        version = await storage.get_version_bounded(key, limit)
        if not version.exists or version.is_dir:
            raise FileNotFoundError(key)
        etag = f'W/"{version.token}"'
        if etag_matches(if_none_match, etag):
            return etag, None
    snapshot = await storage.read_snapshot_bounded(key, limit)
    return f'W/"{snapshot.version.token}"', snapshot.data


@public_router.get("/p/{short_id}")
async def render_page(short_id: str, request: Request) -> Response:
    """Serve a published HTML page. No authentication required."""
    page = await published_page_dao.get_by_short_id(short_id)
    if not page:
        raise HTTPException(status_code=404, detail="Page not found")

    storage = get_storage_backend()
    storage_key = normalize_storage_key(f"{page.agent_id}/{page.source_path}")
    try:
        etag, raw = await _page_source(storage, storage_key, request.headers.get("if-none-match", ""))
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Source file no longer exists") from exc
    except StorageReadLimitExceededError as exc:
        raise HTTPException(status_code=413, detail="Page is too large to display") from exc
    except StorageReadChangedError as exc:
        raise HTTPException(status_code=409, detail="Page changed while it was being read") from exc

    await published_page_dao.increment_view_count(page.id)

    headers = {
        "ETag": etag,
        # The browser asks each time, so an edited or unpublished page shows on the next view
        "Cache-Control": "no-cache",
        # CSP sandbox: isolates origin, prevents access to parent localStorage/cookies
        "Content-Security-Policy": "sandbox allow-scripts allow-forms allow-popups allow-modals",
        "X-Content-Type-Options": "nosniff",
    }
    if raw is None:
        return Response(status_code=304, headers=headers)
    return HTMLResponse(content=raw.decode("utf-8", errors="replace"), headers=headers)


# ── Authenticated endpoints ────────────────────────────


class PagePublish(BaseModel):
    agent_id: uuid.UUID
    path: str = Field(..., min_length=1, max_length=500)


def _page_payload(page: PublishedPageRecord) -> PublishedPageResponse:
    return {
        "id": str(page.id),
        "short_id": page.short_id,
        "source_path": page.source_path,
        "title": page.title,
        "view_count": page.view_count,
        "created_at": page.created_at.isoformat() if page.created_at else None,
        "url": f"/p/{page.short_id}",
    }


def _require_manage(current_user: UserRecord, access_level: PermissionAccessLevel) -> None:
    if access_level == PermissionAccessLevel.MANAGE or current_user.role in (
        UserRole.PLATFORM_ADMIN,
        UserRole.ORG_ADMIN,
    ):
        return
    raise HTTPException(status_code=403, detail="Manage access required")


@router.get("/list", response_model=list[dict[str, object]])
async def list_pages(
    agent_id: uuid.UUID, current_user: UserRecord = Depends(get_current_user)
) -> list[PublishedPageResponse]:
    """List published pages for an agent."""
    _ = await check_agent_access(current_user, agent_id)

    pages = await published_page_dao.list_for_agent(agent_id)
    return [_page_payload(p) for p in pages]


def _shelf_cursor(agent_id: uuid.UUID, last: PublishedPageRecord) -> str:
    if last.created_at is None:
        raise ValueError("Persisted published page has no creation timestamp")
    return PublishedPageCursor(agent_id=agent_id, created_at=last.created_at, id=last.id).encode()


@router.get("/page", response_model=PublishedPageCursorPage)
async def list_pages_page(
    agent_id: uuid.UUID,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    cursor: Annotated[str | None, Query(max_length=MAX_PUBLISHED_PAGE_CURSOR_LENGTH)] = None,
    current_user: UserRecord = Depends(get_current_user),
) -> PublishedPageCursorPage:
    """One newest-first page of the agent's published pages; ``next_cursor`` continues only this agent's shelf."""
    _ = await check_agent_access(current_user, agent_id)
    before = PublishedPageCursor.decode(cursor, agent_id) if cursor is not None else None
    rows = await published_page_dao.list_page_for_agent(agent_id, limit=limit + 1, before=before)
    page = rows[:limit]
    next_cursor = _shelf_cursor(agent_id, page[-1]) if len(rows) > limit else None
    return {"items": [_page_payload(p) for p in page], "next_cursor": next_cursor}


@publish_router.post("/", response_model=dict[str, object])
async def publish_page(
    body: PagePublish, current_user: UserRecord = Depends(get_current_user)
) -> PublishedPageResponse:
    """Publish an HTML workspace file as a public /p/{short_id} page; the answer is the row this request created."""
    from app.services.agent_tool_exec.publish import PAGE_TOO_LARGE_PREFIX, publish_workspace_page

    _agent, access_level = await check_agent_access(current_user, body.agent_id)
    _require_manage(current_user, access_level)
    require_member_visible_path(body.agent_id, body.path)

    published = await publish_workspace_page(body.agent_id, current_user.id, body.path)
    if isinstance(published, str):
        raise HTTPException(status_code=413 if published.startswith(PAGE_TOO_LARGE_PREFIX) else 400, detail=published)
    return _page_payload(published)


@router.delete("/{page_id}", response_model=dict[str, bool])
async def unpublish_page(
    page_id: uuid.UUID, current_user: UserRecord = Depends(get_current_user)
) -> DeletedAcknowledgement:
    """Remove a published page. The workspace HTML file is left in place."""
    page = await published_page_dao.get(page_id)
    if not page:
        raise HTTPException(status_code=404, detail="Page not found")

    _agent, access_level = await check_agent_access(current_user, page.agent_id)
    _require_manage(current_user, access_level)
    _ = await published_page_dao.delete(record_id=page_id)
    return {"deleted": True}
