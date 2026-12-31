"""Fetching one DingTalk file and storing it in the agent's workspace.

A file passes ``authorize_stream_source`` before every external effect (the token, the download URL, the download and
the store), is charged to the event's ``MediaBudget`` whether or not it is kept, and ends as one confirmed outcome the
intake row keeps: stored, skipped with its note, or missing. A DingTalk temporary URL carries no credentials; the app
secret is only handed to the token manager.
"""

import base64
from pathlib import PurePosixPath
from uuid import UUID

import httpx

from app.core.logging import logger
from app.records.dingtalk_intake import ConfirmedMedia, MissingMedia, SkippedMedia, StoredMedia
from app.services.channels import dingtalk_downloads
from app.services.channels.dingtalk_downloads import get_media_download_url as _get_media_download_url
from app.services.channels.dingtalk_render import Slot
from app.services.channels.media_limits import MediaBudget, MediaTooLargeError, file_limit, too_large_note
from app.services.channels.stream_source import StreamSource, authorize_stream_source
from app.services.dingtalk_token import dingtalk_token_manager
from app.services.document_parser import MAX_INPUT_BYTES
from app.services.storage import agent_storage_key, get_storage_backend, store_agent_upload

_IMAGE_TYPE = "image/jpeg"


async def _download_file(url: str, max_bytes: int, budget: MediaBudget | None = None) -> bytes | None:
    """Stream a file from a URL and return its bytes.

    Raises ``MediaTooLargeError`` once the body passes ``max_bytes``. Timeouts, transport errors and 5xx propagate so the
    caller can retry; a 4xx (expired or forbidden URL) is reported as ``None``. A failure never carries the signed URL.
    """
    try:
        return await dingtalk_downloads.download_file(url, max_bytes, budget)
    except httpx.HTTPStatusError as error:
        raise httpx.HTTPStatusError(
            "DingTalk temporary download failed", request=error.request, response=error.response
        ) from None
    except httpx.RequestError as error:
        raise type(error)("DingTalk temporary download failed", request=error.request) from None


async def download_dingtalk_media(
    app_key: str,
    app_secret: str,
    download_code: str,
    *,
    max_bytes: int = MAX_INPUT_BYTES,
    source: StreamSource | None = None,
    budget: MediaBudget | None = None,
) -> bytes | None:
    """Download a media file from DingTalk using downloadCode.

    Steps: get access_token -> get download URL -> download file bytes.
    Returns None on a permanent failure; raises ``MediaTooLargeError`` when the file passes ``max_bytes`` and lets
    timeouts and 5xx from the URL and download steps propagate.
    """
    if source is not None:
        await authorize_stream_source(source)
    access_token = await dingtalk_token_manager.get_token(app_key, app_secret)
    if access_token in (None, ""):
        return None

    if source is not None:
        await authorize_stream_source(source)

    download_url = await _get_media_download_url(access_token, download_code, app_key)
    if download_url in (None, ""):
        return None

    if source is not None:
        await authorize_stream_source(source)

    return await _download_file(download_url, max_bytes, budget)


def data_uri(data: bytes) -> str:
    return f"data:{_IMAGE_TYPE};base64,{base64.b64encode(data).decode('ascii')}"


async def fetch_slot(
    slot: Slot, source: StreamSource, credentials: tuple[str, str], budget: MediaBudget
) -> tuple[ConfirmedMedia, str | None]:
    """Fetch and store one file under ``budget``; an image also returns its data URI.

    Whatever the read pulled is charged to ``budget`` however it ends. A file past its limit is skipped with its note.
    HTTP errors, a passed budget deadline (``MediaDeadlineError``) and storage failures propagate for the caller to decide.
    """
    before = budget.remaining
    await authorize_stream_source(source)
    try:
        limit = budget.limit_for(slot.filename)
        async with budget.window():
            data = await download_dingtalk_media(*credentials, slot.code, max_bytes=limit, source=source, budget=budget)
    except MediaTooLargeError as error:
        budget.spend(error.read)
        note = too_large_note(slot.label, error.limit)
        return SkippedMedia(ordinal=slot.ordinal, read=before - budget.remaining, note=note), None
    budget.spend(0 if data is None else len(data))
    await authorize_stream_source(source)
    if data is None or len(data) == 0:
        return MissingMedia(ordinal=slot.ordinal, read=before - budget.remaining), None
    budget.check()
    _, path, _ = await store_agent_upload(
        source.agent_id, slot.filename, data, content_type=_IMAGE_TYPE if slot.image else None
    )
    logger.info("[DingTalk] Saved a file for agent {} ({} bytes)", source.agent_id, len(data))
    stored = StoredMedia(ordinal=slot.ordinal, read=before - budget.remaining, path=path, name=PurePosixPath(path).name)
    return stored, data_uri(data) if slot.image else None


async def stored_image_uri(agent_id: UUID, stored: StoredMedia) -> str:
    """The data URI of an image an earlier attempt stored, read back from the agent's workspace."""
    data = await get_storage_backend().read_bytes_bounded(
        agent_storage_key(agent_id, stored.path), file_limit(stored.name)
    )
    return data_uri(data)
