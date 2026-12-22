"""Avatar routes: upload an image for an account or an agent, choose or go back to a built-in one, and serve them.

Mounted without ``bind_crud_connection``: an upload is decoded while no database connection is held.
"""

import uuid
from typing import Final

from fastapi import APIRouter, Depends, File, HTTPException, Response, UploadFile

from app.api.multipart_body import MULTIPART_OVERHEAD_BYTES, MultipartBodyRoute
from app.core.acl_locks import lock_tenants
from app.core.domain.avatars import AgentAvatar, UserAvatar
from app.core.permissions import editable_agent, editable_user
from app.core.security import get_current_admin, get_current_user
from app.dao.avatar_dao import avatar_dao
from app.db.session import connection_ctx
from app.records.user import UserRecord
from app.schemas.avatars import AvatarOut, BuiltinAgentAvatarIn, BuiltinUserAvatarIn
from app.services.admin_audit import write_admin_audit
from app.services.avatars import BUILTIN_AVATARS, MAX_UPLOAD_BYTES, AvatarImageError, render_upload, save_avatar

router = APIRouter(prefix="/avatars", tags=["avatars"], route_class=MultipartBodyRoute)

_MAX_BODY_BYTES: Final = MAX_UPLOAD_BYTES + MULTIPART_OVERHEAD_BYTES
_INERT_HEADERS: Final = {
    "Content-Security-Policy": "default-src 'none'; sandbox",
    "X-Content-Type-Options": "nosniff",
}
# The address changes with the image, so a browser never asks for the same one twice.
_IMAGE_HEADERS: Final = _INERT_HEADERS | {"Cache-Control": "private, max-age=31536000, immutable"}
# A built-in avatar keeps its address when a release redraws it.
_BUILTIN_HEADERS: Final = _INERT_HEADERS | {"Cache-Control": "public, max-age=86400"}


async def _uploaded_image(file: UploadFile) -> bytes:
    data = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, "The image must be 1 MB or smaller")
    try:
        return await render_upload(data)
    except AvatarImageError as exc:
        raise HTTPException(400, str(exc)) from exc


async def _save_for_admin(admin: UserRecord, target: UserRecord, avatar: bytes | UserAvatar | None) -> AvatarOut:
    async with connection_ctx() as db:
        # The audit entry refers to the company, which a change of membership locks before the member.
        await lock_tenants(db, (target.tenant_id,), shared=True)
        url = await save_avatar(target, avatar)
        if url != target.avatar_url:
            await write_admin_audit(
                actor=admin,
                action="user.profile_updated",
                target_type="user",
                target_id=target.id,
                tenant_id=target.tenant_id,
                details={"avatar_changed": True},
            )
    return AvatarOut(avatar_url=url)


@router.put("/me", response_model=AvatarOut, max_body_size=_MAX_BODY_BYTES)
async def set_my_avatar(
    file: UploadFile = File(...), current_user: UserRecord = Depends(get_current_user)
) -> AvatarOut:
    return AvatarOut(avatar_url=await save_avatar(current_user, await _uploaded_image(file)))


@router.delete("/me", response_model=AvatarOut)
async def remove_my_avatar(current_user: UserRecord = Depends(get_current_user)) -> AvatarOut:
    return AvatarOut(avatar_url=await save_avatar(current_user, None))


@router.put("/me/builtin", response_model=AvatarOut)
async def choose_my_builtin_avatar(
    body: BuiltinUserAvatarIn, current_user: UserRecord = Depends(get_current_user)
) -> AvatarOut:
    return AvatarOut(avatar_url=await save_avatar(current_user, body.name))


@router.put("/users/{user_id}", response_model=AvatarOut, max_body_size=_MAX_BODY_BYTES)
async def set_user_avatar(
    user_id: uuid.UUID, file: UploadFile = File(...), current_user: UserRecord = Depends(get_current_admin)
) -> AvatarOut:
    target = await editable_user(current_user, user_id)
    return await _save_for_admin(current_user, target, await _uploaded_image(file))


@router.delete("/users/{user_id}", response_model=AvatarOut)
async def remove_user_avatar(user_id: uuid.UUID, current_user: UserRecord = Depends(get_current_admin)) -> AvatarOut:
    return await _save_for_admin(current_user, await editable_user(current_user, user_id), None)


@router.put("/users/{user_id}/builtin", response_model=AvatarOut)
async def choose_builtin_user_avatar(
    user_id: uuid.UUID, body: BuiltinUserAvatarIn, current_user: UserRecord = Depends(get_current_admin)
) -> AvatarOut:
    return await _save_for_admin(current_user, await editable_user(current_user, user_id), body.name)


@router.put("/agents/{agent_id}", response_model=AvatarOut, max_body_size=_MAX_BODY_BYTES)
async def set_agent_avatar(
    agent_id: uuid.UUID, file: UploadFile = File(...), current_user: UserRecord = Depends(get_current_user)
) -> AvatarOut:
    agent = await editable_agent(current_user, agent_id)
    return AvatarOut(avatar_url=await save_avatar(agent, await _uploaded_image(file)))


@router.delete("/agents/{agent_id}", response_model=AvatarOut)
async def remove_agent_avatar(agent_id: uuid.UUID, current_user: UserRecord = Depends(get_current_user)) -> AvatarOut:
    return AvatarOut(avatar_url=await save_avatar(await editable_agent(current_user, agent_id), None))


@router.put("/agents/{agent_id}/builtin", response_model=AvatarOut)
async def choose_builtin_agent_avatar(
    agent_id: uuid.UUID, body: BuiltinAgentAvatarIn, current_user: UserRecord = Depends(get_current_user)
) -> AvatarOut:
    return AvatarOut(avatar_url=await save_avatar(await editable_agent(current_user, agent_id), body.name))


@router.get("/builtin/{name}", response_class=Response)
async def get_builtin_avatar(name: AgentAvatar | UserAvatar) -> Response:
    return Response(BUILTIN_AVATARS[name], media_type="image/svg+xml", headers=_BUILTIN_HEADERS)


@router.get("/{avatar_id}", response_class=Response)
async def get_avatar(avatar_id: uuid.UUID) -> Response:
    """Serve an avatar without a login: an ``<img>`` cannot send the token, and the address is unguessable."""
    image = await avatar_dao.image(avatar_id)
    if image is None:
        raise HTTPException(404, "Avatar not found", headers={"Cache-Control": "no-store"})
    return Response(image, media_type="image/webp", headers=_IMAGE_HEADERS)
