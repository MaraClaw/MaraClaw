"""Discord attachment CDN intake and the interaction deferral; native receipt semantics stay with submissions.

Contract: https://docs.discord.com/developers/reference#signed-attachment-cdn-urls
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import PurePosixPath
from typing import Final
from urllib.parse import quote

import anyio
import httpx
from fastapi import HTTPException
from pydantic import ValidationError

from app.core.json_types import JsonObject, json_as_int, json_object_from, json_object_from_response
from app.core.outbound_transport import public_http_client
from app.records.chat_attachment import ChatAttachment
from app.records.discord_intake import DiscordAttachment, DiscordDeferral
from app.services.channels import submissions
from app.services.channels.media_limits import (
    MediaBudget,
    MediaTooLargeError,
    limit_attachments,
    skipped_attachments_note,
    spool_capped,
    too_large_note,
)
from app.services.channels.media_spool import media_spool
from app.services.channels.stream_source import authorize_stream_source
from app.services.storage import store_agent_upload_source

__all__ = [
    "DiscordAttachment",
    "accept_discord_media",
    "defer_discord_media",
    "resolved_attachments",
    "retrieve_discord_attachment",
]

# Only Discord's documented CDN attachment paths; no bot credential is needed on signed URLs.
_CDN_URL: Final = re.compile(
    r"https://(cdn\.discordapp\.com|media\.discordapp\.net)(/attachments/[0-9]+/[0-9]+/[^/?#\\\s]+)(?:\?[^#\\\s]*)?"
)
_ALREADY_ACKNOWLEDGED: Final = 40060


@dataclass(frozen=True, slots=True)
class RetrievedFile:
    ref: ChatAttachment
    read: int

    @property
    def part(self) -> str:
        return f"[file: {self.ref.path}]"


@dataclass(frozen=True, slots=True)
class SkippedFile:
    note: str
    read: int

    @property
    def part(self) -> str:
        return self.note


def discord_cdn_origin(attachment: DiscordAttachment) -> str:
    """The CDN origin of an attachment whose URL is Discord's resource for that same attachment ID, else 400."""
    match = _CDN_URL.fullmatch(attachment.url)
    if match is None or match[2].split("/")[3] != str(attachment.id):
        raise HTTPException(400, "Discord attachment must use its official CDN resource URL")
    return f"https://{match[1]}"


def resolved_attachments(option_values: Sequence[str], data: JsonObject) -> tuple[DiscordAttachment, ...]:
    """The resolved descriptor of each attachment option of a slash command's ``data``, in option order.

    400 unless every option names an object in ``data.resolved.attachments`` that parses, carries that same attachment
    ID and points at that attachment's own CDN resource.
    """
    resolved = json_object_from(json_object_from(data.get("resolved")).get("attachments"))
    attachments: list[DiscordAttachment] = []
    for value in option_values:
        try:
            attachment = DiscordAttachment.model_validate(resolved.get(value))
        except ValidationError:
            raise HTTPException(400, "Discord attachment option has no resolved attachment") from None
        if str(attachment.id) != value:
            raise HTTPException(400, "Discord attachment option resolves to another attachment")
        _ = discord_cdn_origin(attachment)
        attachments.append(attachment)
    return tuple(attachments)


def _error_code(response: httpx.Response) -> int:
    try:
        return json_as_int(json_object_from_response(response).get("code"))
    except ValueError:
        return 0


async def defer_discord_media(interaction_id: str, token: str, within: float) -> DiscordDeferral:
    """Send the type 5 deferral with a two-second request timeout, the whole exchange cut off after ``within`` seconds.

    A 2xx, or 40060 (already acknowledged) for this same interaction, is ``acknowledged``. Any other 4xx is Discord's
    definite ``refused``. No answer (a transport error, a timeout, the window closing) or a 5xx is ``lost``: Discord
    may have taken it. A window already spent sends nothing and is ``lost``. A deferral only says Discord is waiting;
    it is never a submitted turn.
    """
    if within <= 0:
        return "lost"
    with anyio.move_on_after(within):
        try:
            async with public_http_client(timeout=2, origin="https://discord.com") as client:
                response = await client.post(
                    f"https://discord.com/api/v10/interactions/{interaction_id}/{quote(token, safe='')}/callback",
                    json={"type": 5},
                )
        except httpx.TransportError:
            return "lost"
        if response.is_success or (response.status_code == 400 and _error_code(response) == _ALREADY_ACKNOWLEDGED):
            return "acknowledged"
        return "lost" if response.status_code >= 500 else "refused"
    return "lost"


async def retrieve_discord_attachment(
    event: submissions.ChannelEvent, attachment: DiscordAttachment, budget: MediaBudget
) -> RetrievedFile | SkippedFile:
    """Fetch one attachment into a spool under ``budget`` and publish it from there, or leave it out with its note.

    The CDN URL is checked before anything is requested. Whatever the read pulled is charged to ``budget`` however it
    ends: a kept file, an abandoned oversize read (``MediaTooLargeError.read``) or a failure after some bytes, so a later
    file meets only what the event has left. HTTP errors, timeouts and a passed budget deadline (``MediaDeadlineError``)
    propagate for the caller to decide.
    """
    origin = discord_cdn_origin(attachment)
    filename = attachment.filename
    with media_spool() as spool:
        try:
            limit = budget.limit_for(filename)
            if attachment.size > limit:
                raise MediaTooLargeError(limit)
            if event.stream_source is not None:
                await authorize_stream_source(event.stream_source)
            async with (
                budget.window(),
                public_http_client(timeout=30, origin=origin) as client,
                client.stream("GET", attachment.url, headers={"Accept-Encoding": "identity"}) as response,
            ):
                await spool_capped(response, spool, limit, budget)
        except MediaTooLargeError as error:
            budget.spend(error.read)
            return SkippedFile(too_large_note(filename, error.limit), error.read)
        except Exception:
            budget.spend(spool.size)
            raise
        budget.spend(spool.size)
        if event.stream_source is not None:
            await authorize_stream_source(event.stream_source)
        _, path, _ = await store_agent_upload_source(
            event.agent_id, filename, spool.source(), content_type=attachment.content_type
        )
        size = spool.size
    return RetrievedFile(ChatAttachment(path=path, name=PurePosixPath(path).name), size)


def media_content(text: str, parts: Sequence[str], skipped: int) -> str:
    """The turn's content: the command text, one reference or note per file in order, then the overflow notice."""
    lines = [text] if text else []
    lines.extend(parts)
    if skipped:
        lines.append(skipped_attachments_note(skipped))
    return "\n".join(lines)


async def accept_discord_media(event: submissions.ChannelEvent, attachments: tuple[DiscordAttachment, ...]) -> None:
    """Fetch, store and accept a Gateway message's attachments in one delivery."""
    if await submissions.is_channel_event_replay(event):
        return
    budget = MediaBudget()
    retrieved, skipped = limit_attachments(attachments)
    files = [await retrieve_discord_attachment(event, attachment, budget) for attachment in retrieved]
    refs = tuple(file.ref for file in files if isinstance(file, RetrievedFile))
    content = media_content(event.text, [file.part for file in files], skipped)
    await submissions.accept_channel_event(replace(event, attachments=refs), content=content, saved_content=content)
