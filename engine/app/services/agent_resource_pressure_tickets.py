"""Shared, single-use credentials for the pressure CSV download; never store a CSV or a session JWT."""

import hashlib
import secrets
import time
from typing import ClassVar, Final
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from redis.exceptions import RedisError

from app.config import get_settings
from app.core.events import get_redis
from app.core.security import load_user_principal_with_generations, require_identity
from app.dao.agent_resource_pressure_episode_dao import EpisodeFilters
from app.records.user import UserRecord
from app.schemas.agent_resource_pressure import ResourcePressureExportOut

TICKET_TTL_SECONDS: Final = 60


class PressureTicketBinding(BaseModel):
    """The administrator, both revocation generations of their session and the filters, as of the Export click."""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid", frozen=True)

    user_id: UUID
    identity_id: UUID
    actor_tenant_id: UUID | None
    filters: EpisodeFilters
    auth_deadline: int
    auth_generation: int = Field(strict=True, ge=0)
    membership_generation: int = Field(strict=True, ge=0)


def ticket_key(ticket: str) -> str:
    return f"{get_settings().REDIS_KEY_PREFIX}:resource-pressure-ticket:{hashlib.sha256(ticket.encode()).hexdigest()}"


async def issue(binding: PressureTicketBinding) -> ResourcePressureExportOut:
    """Store ``binding`` for a minute under the hash of a fresh ticket; Redis is the only place it lives."""
    ticket = secrets.token_urlsafe(32)
    try:
        redis = await get_redis()
        stored = await redis.set(ticket_key(ticket), binding.model_dump_json(), nx=True, ex=TICKET_TTL_SECONDS)
    except RedisError as exc:
        raise HTTPException(503, "Download authentication unavailable") from exc
    if not bool(stored):
        raise HTTPException(503, "Download authentication unavailable")
    return ResourcePressureExportOut(ticket=ticket, expires_in=TICKET_TTL_SECONDS)


async def redeem(ticket: str) -> PressureTicketBinding:
    """Take the binding out of Redis in one atomic read-and-delete, so exactly one caller, on any worker, gets it."""
    try:
        redis = await get_redis()
        value = await redis.getdel(ticket_key(ticket))
    except RedisError as exc:
        raise HTTPException(503, "Download authentication unavailable") from exc
    if value is None:
        raise HTTPException(400, "Invalid download ticket")
    try:
        return PressureTicketBinding.model_validate_json(value)
    except ValidationError as exc:
        raise HTTPException(400, "Invalid download ticket") from exc


async def authorize(binding: PressureTicketBinding) -> UserRecord:
    """Check the administrator against the database now; the ticket is already spent whatever this decides.

    The principal, its identity and both generations come from one fresh statement, so a logout everywhere, a
    deactivation, a password change in force, a removed membership or a lost platform-admin role ends the download.
    """
    if time.time() >= binding.auth_deadline:
        raise HTTPException(401, "Authentication expired")
    user = await load_user_principal_with_generations(
        binding.user_id, auth=binding.auth_generation, membership=binding.membership_generation
    )
    if require_identity(user).id != binding.identity_id:
        raise HTTPException(401, "Identity unavailable")
    if user.tenant_id != binding.actor_tenant_id:
        raise HTTPException(403, "Membership changed")
    if not user.is_platform_admin:
        raise HTTPException(403, "Platform admin access required")
    return user
