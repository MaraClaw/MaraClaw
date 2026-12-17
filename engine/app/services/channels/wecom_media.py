"""Bounded WeCom resource downloads and SDK attachment decryption."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, replace
from pathlib import PurePosixPath
from typing import Final

import httpx
from fastapi import HTTPException
from wecom_aibot_sdk.crypto import extract_filename

from app.core.json_types import JsonObject, http_header, json_as_str_or, json_loads_object, json_object_from
from app.core.outbound_policy import ensure_same_origin
from app.core.outbound_transport import public_http_client
from app.records.channel_config import ChannelConfigRecord
from app.records.chat_attachment import ChatAttachment
from app.services.storage import store_agent_upload_source
from app.services.wecom_service import get_wecom_access_token

from .media_limits import (
    MediaBudget,
    MediaDeadlineError,
    MediaTooLargeError,
    deadline_note,
    limit_attachments,
    skipped_attachments_note,
    spool_capped,
    too_large_note,
)
from .media_spool import ChunkSink, MediaSpool, media_spool
from .stream_source import authorize_stream_source
from .submissions import ChannelEvent, accept_channel_event, is_channel_event_replay
from .wecom_cipher import WeComPlaintext

WECOM_RESOURCE_ORIGIN: Final = "https://qyapi.weixin.qq.com"
WECOM_STREAM_ORIGIN: Final = "https://ww-aibot-img-1258476243.cos.ap-guangzhou.myqcloud.com"
_RANGE_BYTES: Final = 20 * 1024 * 1024
# The plaintext is padded to 32 bytes, so its ciphertext may run this far past the file limit.
_CIPHER_SLACK: Final = 32
# A WeCom failure answer is a few dozen bytes of JSON; a longer body is a file that happens to be JSON.
_ERROR_BODY_BYTES: Final = 64 * 1024


@dataclass(frozen=True, slots=True)
class WeComMedia:
    kind: str
    filename: str
    media_id: str = ""
    url: str = ""
    aes_key: str = ""

    def fingerprint_id(self) -> str:
        # Signed URLs and attachment keys must never become persisted native IDs.
        if self.media_id:
            return self.media_id
        payload = json.dumps([self.kind, self.filename, self.url, self.aes_key], separators=(",", ":"))
        return hashlib.sha256(payload.encode()).hexdigest()


def stream_media(body: JsonObject) -> tuple[str, tuple[WeComMedia, ...]]:
    """Parse the SDK's image/file and mixed text/image descriptors without retaining secrets in text."""
    kind = json_as_str_or(body.get("msgtype"))
    parts = [body]
    if kind == "mixed":
        raw = json_object_from(body.get("mixed")).get("msg_item")
        parts = [json_object_from(item) for item in raw] if isinstance(raw, list) else []
    texts: list[str] = []
    media: list[WeComMedia] = []
    for part in parts:
        part_kind = json_as_str_or(part.get("msgtype")) or json_as_str_or(part.get("type"))
        text = json_as_str_or(json_object_from(part.get("text")).get("content")).strip()
        if text:
            texts.append(text)
        if part_kind in {"image", "file", "video"}:
            item = json_object_from(part.get(part_kind))
            url, key = json_as_str_or(item.get("url")), json_as_str_or(item.get("aeskey"))
            if not url or not key:
                raise HTTPException(400, "WeCom attachment URL and AES key are required")
            name = (
                json_as_str_or(item.get("name"))
                or {"image": "image.jpg", "video": "video.mp4", "file": "file.bin"}[part_kind]
            )
            media.append(WeComMedia(part_kind, name, url=url, aes_key=key))
    return "\n".join(texts), tuple(media)


async def _resource(media: WeComMedia, config: ChannelConfigRecord) -> tuple[str, dict[str, str], str]:
    """The URL, query and origin to download ``media`` from."""
    if media.media_id:
        token_data = await get_wecom_access_token(config.app_id or "", config.app_secret or "")
        token = json_as_str_or(token_data.get("access_token"))
        if not token:
            raise HTTPException(503, "WeCom media token unavailable")
        params = {"access_token": token, "media_id": media.media_id}
        return WECOM_RESOURCE_ORIGIN + "/cgi-bin/media/get", params, WECOM_RESOURCE_ORIGIN
    ensure_same_origin(WECOM_STREAM_ORIGIN, media.url)
    return media.url, {}, WECOM_STREAM_ORIGIN


def _content_range(response: httpx.Response, offset: int, known_total: int | None) -> tuple[int, int]:
    """The last byte and the total of a 206 answer that continues at ``offset``, else 503."""
    parsed = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", http_header(response.headers, "content-range"))
    if (
        parsed is None
        or int(parsed[1]) != offset
        or int(parsed[2]) < offset
        or int(parsed[2]) - offset >= _RANGE_BYTES
        or (known_total is not None and known_total != int(parsed[3]))
    ):
        raise HTTPException(503, "Invalid WeCom media range response")
    return int(parsed[2]), int(parsed[3])


def _is_failure_answer(response: httpx.Response, spool: MediaSpool, start: int) -> bool:
    """Whether the small JSON body the spool holds from ``start`` is WeCom's failure answer: an ``errcode`` other than 0."""
    size = spool.size - start
    if size > _ERROR_BODY_BYTES or "json" not in http_header(response.headers, "content-type").lower():
        return False
    return json_loads_object(spool.read_from(start, size)).get("errcode") not in (None, 0)


async def _download(media: WeComMedia, config: ChannelConfigRecord, budget: MediaBudget, spool: MediaSpool) -> str:
    """Fill ``spool`` with the plaintext of ``media`` and return its file name; nothing is published from here.

    A resource fetched by media ID arrives in aligned ranges, each checked against its Content-Range; an AI bot
    attachment arrives as one encrypted body that ``WeComPlaintext`` decrypts on its way in, which ``spool_capped``
    refuses to take as a 206, since no range was asked of a signed URL. Either way the bytes are appended in bounded chunks, so only the
    spool holds the file, and the limit bounds the total across the ranges. A refusal after decryption charges the
    plaintext, never the padding.
    """
    name = media.filename
    _ = budget.limit_for("image.jpg" if media.kind == "image" else name)
    url, params, origin = await _resource(media, config)
    plaintext = WeComPlaintext(media.aes_key, spool) if media.aes_key else None
    sink: ChunkSink = spool if plaintext is None else plaintext
    slack = _CIPHER_SLACK if media.aes_key else 0
    async with public_http_client(timeout=30, origin=origin) as client:
        total_size: int | None = None
        while True:
            offset = sink.size
            headers = {"Accept-Encoding": "identity"}
            if media.media_id:
                headers["Range"] = f"bytes={offset}-{offset + _RANGE_BYTES - 1}"
            async with client.stream("GET", url, params=params, headers=headers) as response:
                if offset and response.status_code != 206:
                    raise HTTPException(503, "WeCom media range continuation was not partial")
                header_name = extract_filename(http_header(response.headers, "content-disposition"))
                if header_name != "unknown_file":
                    name = header_name
                limit = budget.limit_for("image.jpg" if media.kind == "image" else name)
                last: int | None = None
                if media.media_id and response.status_code == 206:
                    last, total_size = _content_range(response, offset, total_size)
                    if total_size > limit + slack:
                        raise MediaTooLargeError(limit, offset)
                try:
                    await spool_capped(response, sink, limit + slack, budget, allow_partial=bool(media.media_id))
                except MediaTooLargeError as error:
                    raise MediaTooLargeError(limit, error.read) from error
                if media.media_id and plaintext is None and _is_failure_answer(response, spool, offset):
                    raise HTTPException(503, "WeCom media resource request failed")
                if (
                    last is not None
                    and total_size is not None
                    and (last - offset + 1 != sink.size - offset or last >= total_size)
                ):
                    raise HTTPException(503, "Invalid WeCom media range length")
                if last is None or sink.size == total_size:
                    break
    if plaintext is not None:
        plaintext.finish()
        if spool.size > limit:
            raise MediaTooLargeError(limit, spool.size)
    return name


async def accept_wecom_media(
    native: ChannelEvent,
    config: ChannelConfigRecord,
    media: tuple[WeComMedia, ...],
    *,
    budget: MediaBudget | None = None,
) -> None:
    """Authorize the original before I/O, then enrich only attachment refs and accepted content.

    Each file is downloaded into a spool inside the acknowledgement window and published from it once the window's work
    is done; the store itself is never under the window, so one that has started always finishes and is attached.
    """
    if await is_channel_event_replay(native):
        return
    content = native.text
    attachments: list[ChatAttachment] = []
    if budget is None:
        budget = MediaBudget() if native.stream_source is not None else MediaBudget.for_acknowledgement()
    retrieved, skipped = limit_attachments(media)
    for item in retrieved:
        if native.stream_source is not None:
            await authorize_stream_source(native.stream_source)
        with media_spool() as spool:
            try:
                async with budget.window():
                    name = await _download(item, config, budget, spool)
                if native.stream_source is not None:
                    await authorize_stream_source(native.stream_source)
                budget.check()
            except MediaTooLargeError as error:
                budget.spend(error.read)
                content = f"{content}\n{too_large_note(item.filename, error.limit)}".strip()
                continue
            except MediaDeadlineError:
                content = f"{content}\n{deadline_note(item.filename)}".strip()
                continue
            budget.spend(spool.size)
            _, path, _ = await store_agent_upload_source(config.agent_id, name, spool.source())
        attachments.append(ChatAttachment(path=path, name=PurePosixPath(path).name))
        content = f"{content}\n[file:{path}]".strip()
    if skipped:
        content = f"{content}\n{skipped_attachments_note(skipped)}".strip()
    await accept_channel_event(replace(native, attachments=tuple(attachments)), content=content, saved_content=content)
