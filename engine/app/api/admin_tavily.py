"""Platform-admin add/list/remove for stored Tavily API keys."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator

from app.core.client_address import get_client_ip
from app.core.domain.users import UserRole
from app.core.security import require_role
from app.records.user import UserRecord
from app.services.admin_audit import field_change, write_admin_audit
from app.services.coded_errors import conflict
from app.services.tavily.keys import (
    DuplicateTavilyKeyError,
    DuplicateTavilyKeyLabelError,
    TavilyKeyNotFoundError,
    add_key,
    list_keys,
    public_key_view,
    remove_key,
)

router = APIRouter(prefix="/admin", tags=["admin"])


class TavilyKeyCreateRequest(BaseModel):
    label: str = Field(min_length=1, max_length=200)
    api_key: str = Field(min_length=1, max_length=512)

    @field_validator("label", "api_key", mode="before")
    @classmethod
    def strip_required(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value


class TavilyKeyOut(BaseModel):
    id: UUID
    label: str
    fingerprint: str
    position: int
    status: str
    exhausted_until: datetime | None = None
    last_used_at: datetime | None = None
    created_at: datetime | None = None


def _to_out(view: dict[str, object]) -> TavilyKeyOut:
    return TavilyKeyOut.model_validate(view)


@router.get("/tavily-keys", response_model=list[TavilyKeyOut])
async def list_tavily_keys(
    current_user: UserRecord = Depends(require_role(UserRole.PLATFORM_ADMIN)),
) -> list[TavilyKeyOut]:
    del current_user
    return [_to_out(public_key_view(record)) for record in await list_keys()]


@router.post("/tavily-keys", response_model=TavilyKeyOut, status_code=201)
async def create_tavily_key(
    data: TavilyKeyCreateRequest,
    current_user: UserRecord = Depends(require_role(UserRole.PLATFORM_ADMIN)),
    client_ip: str | None = Depends(get_client_ip),
) -> TavilyKeyOut:
    try:
        record = await add_key(label=data.label, api_key=data.api_key)
    except DuplicateTavilyKeyError as exc:
        raise conflict("tavily_key_already_stored", "This Tavily API key is already stored") from exc
    except DuplicateTavilyKeyLabelError as exc:
        raise conflict("tavily_key_label_taken", "A Tavily key with this label already exists") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    await write_admin_audit(
        actor=current_user,
        action="tavily_key_add",
        target_type="tavily_api_key",
        target_id=record.id,
        changes={"fingerprint": field_change(None, record.key_fingerprint)},
        ip_address=client_ip,
    )
    return _to_out(public_key_view(record))


@router.delete("/tavily-keys/{key_id}", response_model=TavilyKeyOut)
async def delete_tavily_key(
    key_id: UUID,
    current_user: UserRecord = Depends(require_role(UserRole.PLATFORM_ADMIN)),
    client_ip: str | None = Depends(get_client_ip),
) -> TavilyKeyOut:
    try:
        record = await remove_key(key_id)
    except TavilyKeyNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Tavily API key not found") from exc

    await write_admin_audit(
        actor=current_user,
        action="tavily_key_remove",
        target_type="tavily_api_key",
        target_id=record.id,
        changes={"fingerprint": field_change(record.key_fingerprint, None)},
        ip_address=client_ip,
    )
    return _to_out(public_key_view(record))
