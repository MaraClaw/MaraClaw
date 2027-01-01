"""Public HTML page publishing tool behavior."""

import re
import secrets
import uuid
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Final

from app.config import get_settings
from app.dao.agent_dao import agent_dao
from app.dao.published_page_dao import published_page_dao
from app.records.published_page import PublishedPageRecord
from app.services.agent_tool_exec.registry import ToolArguments
from app.services.file_storage_paths import is_company_information
from app.services.platform_service import PublicBaseUrlNotConfiguredError, platform_service
from app.services.storage_runtime import StorageReadLimitExceededError, get_storage_backend, normalize_storage_key
from app.services.storage_runtime.text_head import read_text_head

TITLE_HEAD_BYTES: Final = 64 * 1024
PAGE_TOO_LARGE_PREFIX: Final = "File is too large to publish"


def _published_page_storage_key(agent_id: uuid.UUID, path: str) -> str | None:
    """Return a normalized storage key only when it remains under the agent root."""
    posix_path = PurePosixPath(path.replace("\\", "/"))
    windows_path = PureWindowsPath(path)
    raw_parts = path.replace("\\", "/").split("/")
    if posix_path.is_absolute() or windows_path.is_absolute() or any(part in {".", ".."} for part in raw_parts):
        return None

    agent_prefix = normalize_storage_key(str(agent_id))
    storage_key = normalize_storage_key(f"{agent_prefix}/{path}")
    agent_parts = PurePosixPath(agent_prefix).parts
    storage_parts = PurePosixPath(storage_key).parts
    if storage_parts[: len(agent_parts)] != agent_parts or len(storage_parts) == len(agent_parts):
        return None
    return storage_key


async def publish_workspace_page(agent_id: uuid.UUID, user_id: uuid.UUID, path: str) -> PublishedPageRecord | str:
    """Publish an agent-relative HTML file; the row its own insert returned, or the refusal text."""
    if not path:
        return "Missing required argument 'path'"

    if not path.lower().endswith((".html", ".htm")):
        return "Only .html and .htm files can be published"

    storage_key = _published_page_storage_key(agent_id, path)
    if storage_key is None:
        return f"Invalid path: {path}"
    # A page is public, and the agent's own folder can hold company information that an earlier release put there.
    if is_company_information(storage_key.partition("/")[2]):
        return f"{path} is shared company information, which cannot be published"

    storage = get_storage_backend()
    if not await storage.is_file(storage_key):
        return f"File not found: {path}"

    max_bytes = get_settings().PUBLISHED_PAGE_MAX_BYTES
    try:
        version = await storage.get_version_bounded(storage_key, max_bytes)
    except StorageReadLimitExceededError:
        return f"{PAGE_TOO_LARGE_PREFIX}: {path} (limit {max_bytes} bytes)"
    if not version.exists or version.is_dir:
        return f"File not found: {path}"

    try:
        head = await read_text_head(storage, storage_key, TITLE_HEAD_BYTES)
        title_match = re.search(r"<title[^>]*>(.*?)</title>", head.text, re.IGNORECASE | re.DOTALL)
        title = title_match.group(1).strip()[:200] if title_match else Path(path).stem
    except Exception:
        title = Path(path).stem

    short_id = secrets.token_urlsafe(6)[:8]
    tenant_id = None
    try:
        agent = await agent_dao.get(agent_id)
        tenant_id = agent.tenant_id if agent else None
    except Exception:
        tenant_id = None

    try:
        return await published_page_dao.create(
            obj_in={
                "short_id": short_id,
                "agent_id": agent_id,
                "user_id": user_id,
                "tenant_id": tenant_id,
                "source_path": path,
                "title": title,
                "view_count": 0,
            }
        )
    except Exception as e:
        return f"Failed to publish: {e}"


async def _publish_page(agent_id: uuid.UUID, user_id: uuid.UUID, ws: Path, arguments: ToolArguments) -> str:
    """Publish an HTML file as a public page."""
    _ = ws
    path_value = arguments.get("path", "")
    page = await publish_workspace_page(agent_id, user_id, path_value if isinstance(path_value, str) else "")
    if isinstance(page, str):
        return page

    try:
        public_base = await platform_service.get_public_base_url()
    except PublicBaseUrlNotConfiguredError:
        public_base = ""
    if not public_base:
        url = f"/p/{page.short_id}"
        url_note = (
            "\n\n> Note: PUBLIC_BASE_URL is not configured on this server. "
            "The link above is a relative path - prepend your server's domain "
            "to get the full URL. Set PUBLIC_BASE_URL in your .env to have "
            "the agent generate complete links automatically."
        )
    else:
        url = f"{public_base}/p/{page.short_id}"
        url_note = ""

    return (
        "Published successfully!\n\n"
        f"Public URL: {url}\n"
        f"Title: {page.title}\n\n"
        f"Anyone can access this page without logging in.{url_note}"
    )


async def _list_published_pages(agent_id: uuid.UUID) -> str:
    """List all published pages for this agent."""
    try:
        public_base = await platform_service.get_public_base_url()
    except PublicBaseUrlNotConfiguredError:
        public_base = ""

    try:
        pages = await published_page_dao.list_for_agent(agent_id)

        if not pages:
            return "No published pages yet."

        lines = [f"Published pages ({len(pages)} total):\n"]
        for page in pages:
            url = f"{public_base}/p/{page.short_id}" if public_base else f"/p/{page.short_id}"
            lines.append(f"- {page.title or 'Untitled'}")
            lines.append(f"  URL: {url}")
            lines.append(f"  Source: {page.source_path}")
            lines.append(f"  Views: {page.view_count}")
            lines.append("")
        if not public_base:
            lines.append("> Note: PUBLIC_BASE_URL is not configured on this server. Links above are relative paths.")
        return "\n".join(lines)
    except Exception as e:
        return f"Failed to list pages: {e}"
