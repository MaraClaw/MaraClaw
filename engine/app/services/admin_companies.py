"""Platform-admin company lists (batched stats, picker options, signed keyset pages) and agent section visibility.

Authorization belongs to the caller and must precede cursor decoding.
"""

import uuid
from base64 import b64decode, urlsafe_b64encode
from binascii import Error as Base64Error
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from hmac import compare_digest, digest
from typing import ClassVar, Final, Literal

from fastapi import HTTPException
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from app.config import get_settings
from app.core.domain.agent_sections import AGENT_SECTION_IDS, canonical_agent_sections
from app.dao.tenant_dao import TenantUsageStats, tenant_dao
from app.records.tenant import TenantRecord
from app.schemas.admin_companies import (
    CompanyAgentSections,
    CompanyOption,
    CompanyOptionPageOut,
    CompanyPageOut,
    CompanyStats,
)

MAX_CURSOR_LENGTH: Final = 1024
MAX_SEARCH_LENGTH: Final = 200
DEFAULT_PAGE_SIZE: Final = 50
MAX_PAGE_SIZE: Final = 200
_NO_STATS = TenantUsageStats()


class _CompanyCursor(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, extra="forbid")

    version: int = Field(strict=True, ge=1, le=1)
    created_at: AwareDatetime
    id: uuid.UUID
    signature: str = Field(pattern=r"^[0-9a-f]{64}$")


def _cursor_signature(created_at: datetime, row_id: uuid.UUID) -> str:
    payload = f"admin-companies-v1:{created_at.isoformat()}:{row_id}".encode()
    return digest(get_settings().JWT_SECRET_KEY.encode(), payload, "sha256").hex()


def _encode_cursor(tenant: TenantRecord) -> str:
    if tenant.created_at is None:
        raise ValueError("tenants.created_at is NOT NULL")
    boundary = _CompanyCursor(
        version=1,
        created_at=tenant.created_at,
        id=tenant.id,
        signature=_cursor_signature(tenant.created_at, tenant.id),
    )
    return urlsafe_b64encode(boundary.model_dump_json().encode()).decode().rstrip("=")


def _decode_cursor(value: str) -> _CompanyCursor:
    if not value or len(value) > MAX_CURSOR_LENGTH:
        raise HTTPException(status_code=400, detail="Invalid cursor")
    try:
        raw = b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
        cursor = _CompanyCursor.model_validate_json(raw, strict=True)
    except (Base64Error, ValueError) as exc:
        raise HTTPException(status_code=400, detail="Invalid cursor") from exc
    if not compare_digest(cursor.signature, _cursor_signature(cursor.created_at, cursor.id)):
        raise HTTPException(status_code=400, detail="Invalid cursor")
    return cursor


def _search_text(q: str | None) -> str:
    query = (q or "").strip()
    if len(query) > MAX_SEARCH_LENGTH:
        raise HTTPException(status_code=400, detail="Search is too long")
    return query


class _CompanyRuntimeCursor(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, extra="forbid")

    version: Literal[1]
    purpose: Literal["company-runtime"]
    company_id: uuid.UUID
    agent_id: uuid.UUID
    signature: str = Field(pattern=r"^[0-9a-f]{64}$")


def _runtime_cursor_signature(company_id: uuid.UUID, agent_id: uuid.UUID) -> str:
    payload = f"admin-company-runtime-v1:{company_id}:{agent_id}".encode()
    return digest(get_settings().JWT_SECRET_KEY.encode(), payload, "sha256").hex()


def encode_runtime_cursor(company_id: uuid.UUID, agent_id: uuid.UUID) -> str:
    boundary = _CompanyRuntimeCursor(
        version=1,
        purpose="company-runtime",
        company_id=company_id,
        agent_id=agent_id,
        signature=_runtime_cursor_signature(company_id, agent_id),
    )
    return urlsafe_b64encode(boundary.model_dump_json().encode()).decode().rstrip("=")


def decode_runtime_cursor(value: str, company_id: uuid.UUID) -> uuid.UUID:
    """Reject foreign-purpose, foreign-company and forged boundaries before any inventory read."""
    if not value or len(value) > MAX_CURSOR_LENGTH:
        raise HTTPException(status_code=400, detail="Invalid cursor")
    try:
        raw = b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
        cursor = _CompanyRuntimeCursor.model_validate_json(raw, strict=True)
    except (Base64Error, ValueError) as exc:
        raise HTTPException(status_code=400, detail="Invalid cursor") from exc
    if cursor.company_id != company_id or not compare_digest(
        cursor.signature, _runtime_cursor_signature(cursor.company_id, cursor.agent_id)
    ):
        raise HTTPException(status_code=400, detail="Invalid cursor")
    return cursor.agent_id


def _with_stats(tenant: TenantRecord, stats: TenantUsageStats) -> CompanyStats:
    return CompanyStats(
        id=tenant.id,
        name=tenant.name,
        slug=tenant.slug,
        is_active=tenant.is_active,
        sso_enabled=tenant.sso_enabled,
        sso_domain=tenant.sso_domain,
        is_system=tenant.is_system,
        is_default_end_user_org=tenant.is_default_end_user_org,
        created_at=tenant.created_at,
        user_count=stats.user_count,
        active_user_count=stats.active_user_count,
        inactive_user_count=max(stats.user_count - stats.active_user_count, 0),
        agent_count=stats.agent_count,
        agent_running_count=stats.agent_running_count,
        total_tokens=stats.total_tokens,
        cache_read_tokens_total=stats.cache_read_tokens_total,
        org_admin_email=stats.org_admin_email,
        org_admin_avatar_url=stats.org_admin_avatar_url,
        tier=tenant.tier,
        phone=tenant.phone,
    )


async def _stats_rows(tenants: Sequence[TenantRecord]) -> list[CompanyStats]:
    usage = await tenant_dao.usage_stats([tenant.id for tenant in tenants])
    return [_with_stats(tenant, usage.get(tenant.id, _NO_STATS)) for tenant in tenants]


async def list_company_stats(q: str | None) -> list[CompanyStats]:
    """Legacy unpaged list: newest first, or ranked top 50 when ``q`` is given."""
    query = _search_text(q)
    tenants = await (tenant_dao.search_by_name(query) if query else tenant_dao.list_ordered_by_created_at(desc=True))
    return await _stats_rows(tenants)


async def _select_company_page(
    q: str | None, cursor: str | None, limit: int
) -> tuple[Sequence[TenantRecord], str | None]:
    """Keyset page on ``created_at DESC, id DESC``; ``q`` returns a ranked top 50 with no cursor."""
    query = _search_text(q)
    if query:
        if cursor is not None:
            raise HTTPException(status_code=400, detail="Cursor cannot be combined with search")
        return await tenant_dao.search_by_name(query), None
    page_size = min(max(limit, 1), MAX_PAGE_SIZE)
    position = _decode_cursor(cursor) if cursor is not None else None
    rows = await tenant_dao.list_page(
        limit=page_size, before=(position.created_at, position.id) if position is not None else None
    )
    page = rows[:page_size]
    return page, _encode_cursor(page[-1]) if len(rows) > page_size else None


async def list_company_page(q: str | None, cursor: str | None, limit: int) -> CompanyPageOut:
    """Company page with batched stats."""
    tenants, next_cursor = await _select_company_page(q, cursor, limit)
    return CompanyPageOut(items=await _stats_rows(tenants), next_cursor=next_cursor)


async def list_company_options(q: str | None, cursor: str | None, limit: int) -> CompanyOptionPageOut:
    """The same page as :func:`list_company_page`, without stats, for pickers."""
    tenants, next_cursor = await _select_company_page(q, cursor, limit)
    return CompanyOptionPageOut(
        items=[CompanyOption.model_validate(tenant, from_attributes=True) for tenant in tenants],
        next_cursor=next_cursor,
    )


async def get_company_stats(company_id: uuid.UUID) -> CompanyStats | None:
    tenant = await tenant_dao.get(company_id)
    if tenant is None:
        return None
    return (await _stats_rows([tenant]))[0]


@dataclass(frozen=True, slots=True)
class AgentSectionsUpdate:
    """Outcome of replacing a company's hidden agent sections."""

    previous: list[str]
    current: CompanyAgentSections


def _agent_sections(hidden: Sequence[str]) -> CompanyAgentSections:
    return CompanyAgentSections(sections=list(AGENT_SECTION_IDS), hidden_sections=list(hidden))


def _validated_hidden_sections(requested: Sequence[str]) -> list[str]:
    unknown = sorted({section for section in requested if section not in AGENT_SECTION_IDS})
    if unknown:
        raise HTTPException(status_code=422, detail=f"Unknown agent sections: {', '.join(unknown[:10])}")
    hidden = canonical_agent_sections(requested)
    if len(hidden) == len(AGENT_SECTION_IDS):
        raise HTTPException(status_code=422, detail="At least one agent section must stay visible")
    return hidden


async def get_company_agent_sections(company_id: uuid.UUID) -> CompanyAgentSections | None:
    tenant = await tenant_dao.get(company_id)
    if tenant is None:
        return None
    return _agent_sections(tenant.hidden_agent_sections)


async def set_company_agent_sections(company_id: uuid.UUID, requested: Sequence[str]) -> AgentSectionsUpdate | None:
    """Replace the hidden list (stored in ``im_config``); ``None`` when the company does not exist."""
    hidden = _validated_hidden_sections(requested)
    tenant = await tenant_dao.get(company_id)
    if tenant is None:
        return None
    previous = tenant.hidden_agent_sections
    config: dict[str, object] = dict(tenant.im_config or {})
    config["hidden_agent_sections"] = hidden
    updated = await tenant_dao.update(db_obj=tenant, obj_in={"im_config": config})
    return AgentSectionsUpdate(previous=previous, current=_agent_sections(updated.hidden_agent_sections))
