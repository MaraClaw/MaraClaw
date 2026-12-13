from base64 import b64decode, urlsafe_b64encode
from binascii import Error as Base64Error
from hashlib import sha256
from typing import ClassVar, Literal
from uuid import UUID

from fastapi import HTTPException
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from app.dao.invitation_code_dao import InvitationPagePosition


class InvitationCursor(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid", frozen=True)

    version: Literal[1]
    tenant_id: UUID
    search_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    created_at: AwareDatetime
    id: UUID


def decode_invitation_cursor(cursor: str, tenant_id: UUID, search: str) -> InvitationPagePosition:
    try:
        payload = b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
        position = InvitationCursor.model_validate_json(payload)
    except (Base64Error, ValueError) as exc:
        raise HTTPException(status_code=400, detail="Invalid cursor") from exc
    if position.tenant_id != tenant_id or position.search_digest != sha256(search.encode()).hexdigest():
        raise HTTPException(status_code=400, detail="Cursor does not match tenant or search")
    return InvitationPagePosition(position.created_at, position.id)


def encode_invitation_cursor(tenant_id: UUID, search: str, position: InvitationPagePosition) -> str:
    payload = InvitationCursor(
        version=1,
        tenant_id=tenant_id,
        search_digest=sha256(search.encode()).hexdigest(),
        created_at=position.created_at,
        id=position.id,
    )
    return urlsafe_b64encode(payload.model_dump_json().encode()).decode().rstrip("=")
