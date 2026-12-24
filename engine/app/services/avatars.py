"""Avatars of accounts and agents: the built-in ones, what an upload becomes, and the transaction that sets one.

What an uploaded company logo becomes is here too, so that every image decode shares one limiter.
"""

import uuid
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from typing import Final

import anyio
from PIL import Image, ImageOps

from app.config import get_settings
from app.core.acl_locks import lock_agent, lock_user
from app.core.domain.avatars import AgentAvatar, BuiltinAvatar, UserAvatar
from app.dao import agent_dao, user_dao
from app.dao.avatar_dao import AvatarOwner, AvatarOwnerKind, avatar_dao, builtin_avatar_url
from app.db.session import connection_ctx
from app.records.agent import AgentRecord
from app.records.user import UserRecord

_ASSETS: Final = Path(__file__).parent.parent / "assets"
BUILTIN_AVATARS: Final[Mapping[BuiltinAvatar, bytes]] = {
    avatar: (_ASSETS / folder / f"{avatar}.svg").read_bytes()
    for folder, avatars in (("agent_avatars", AgentAvatar), ("user_avatars", UserAvatar))
    for avatar in avatars
}
MAX_UPLOAD_BYTES: Final = 1024 * 1024
MAX_SIDE_PIXELS: Final = 2048
AVATAR_PIXELS: Final = 256
_FORMATS: Final = ("PNG", "JPEG", "WEBP")
_UNREADABLE: Final = "This file could not be read as a PNG, JPEG or WebP image"
_TOO_LARGE: Final = f"The image must be at most {MAX_SIDE_PIXELS} pixels wide and high"
# Decoding holds up to three copies of 16 MB, so only a few uploads are decoded at once.
_DECODERS: Final = anyio.CapacityLimiter(4)


class AvatarImageError(Exception):
    """The upload cannot become an avatar or a company logo. The message is meant for the person who sent it."""


@contextmanager
def _opened_upload(data: bytes) -> Generator[Image.Image]:
    """The uploaded picture, its size checked from the header before anything decodes the pixels."""
    try:
        with Image.open(BytesIO(data), formats=_FORMATS) as image:
            if max(image.size) > MAX_SIDE_PIXELS:
                raise AvatarImageError(_TOO_LARGE)
            yield image
    except AvatarImageError:
        raise
    except Image.DecompressionBombError as exc:
        raise AvatarImageError(_TOO_LARGE) from exc
    except Exception as exc:  # Pillow's decoders raise many types for a broken file.
        raise AvatarImageError(_UNREADABLE) from exc


def render_avatar(data: bytes) -> bytes:
    """The upload's middle square, upright and small, re-encoded so that nothing but pixels is kept."""
    with _opened_upload(data) as image:
        upright = ImageOps.exif_transpose(image).convert("RGBA")
    square = ImageOps.fit(upright, (AVATAR_PIXELS, AVATAR_PIXELS), Image.Resampling.LANCZOS)
    output = BytesIO()
    square.save(output, "WEBP", quality=85)
    return output.getvalue()


def render_logo(data: bytes) -> bytes:
    """The whole square picture, upright, re-encoded as PNG so that nothing but pixels is kept."""
    with _opened_upload(data) as image:
        if image.width != image.height:
            raise AvatarImageError("Logo image must be a 1:1 square")
        pixels = ImageOps.exif_transpose(image).convert("RGBA")
    output = BytesIO()
    pixels.save(output, "PNG", optimize=True)
    return output.getvalue()


async def render_upload(data: bytes) -> bytes:
    return await anyio.to_thread.run_sync(render_avatar, data, limiter=_DECODERS)


async def render_logo_upload(data: bytes) -> bytes:
    return await anyio.to_thread.run_sync(render_logo, data, limiter=_DECODERS)


async def save_avatar(record: UserRecord | AgentRecord, avatar: bytes | AgentAvatar | UserAvatar | None) -> str:
    """Give an account or agent a rendered image, a built-in avatar or, for None, the one of its id again.

    Returns the address it has now, which is written before the image: concurrent changes of one owner queue on that
    row, so the last one owns both. An owner that was deleted (404) or moved to another company (409) since ``record``
    was read gets no image.
    """
    image_id = uuid.uuid4()
    if isinstance(avatar, bytes):
        url = f"{get_settings().API_PREFIX}/avatars/{image_id}"
    else:
        own = AgentAvatar if isinstance(record, AgentRecord) else UserAvatar
        url = builtin_avatar_url(own.for_id(record.id) if avatar is None else avatar)
    async with connection_ctx() as db:
        if isinstance(record, UserRecord):
            owner = AvatarOwner(AvatarOwnerKind.USER, record.id)
            # Shared, because the audit entry of an admin locks the admin's own row: two admins changing each other
            # would deadlock on exclusive locks. The update below only waits for another change of this account.
            await lock_user(db, record.id, record.tenant_id, shared=True)
            _ = await user_dao.update(db_obj=record, obj_in={"avatar_url": url})
        else:
            owner = AvatarOwner(AvatarOwnerKind.AGENT, record.id)
            await lock_agent(db, record.id, record.tenant_id)
            _ = await agent_dao.update(db_obj=record, obj_in={"avatar_url": url})
        if isinstance(avatar, bytes):
            await avatar_dao.put(owner, image_id, avatar)
        else:
            await avatar_dao.delete(owner)
    return url
