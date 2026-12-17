"""LLM pool authorization, serialization, and tenant-model checks."""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator, Iterable, Mapping
from contextlib import asynccontextmanager

from fastapi import HTTPException, status

from app.core.acl_locks import lock_tenants
from app.core.domain.users import UserRole
from app.core.logging import logger
from app.dao.agent_dao import agent_dao
from app.dao.llm_dao import llm_model_dao
from app.dao.tenant_dao import tenant_dao
from app.db.session import optional_connection_ctx, run_after_commit
from app.records.agent import AgentRecord
from app.records.llm import LLMModelRecord
from app.records.tenant import TenantRecord
from app.records.user import UserRecord
from app.schemas.schemas import LLMModelOut
from app.services.llm import get_model_api_key


def is_platform_admin(user: UserRecord) -> bool:
    """True for tenant-role or identity-level platform admins."""
    return user.role == UserRole.PLATFORM_ADMIN or (user.identity is not None and user.identity.is_platform_admin)


def is_llm_pool_admin(user: UserRecord) -> bool:
    """Org admins and platform admins may configure the company LLM pool."""
    return is_platform_admin(user) or user.role == UserRole.ORG_ADMIN


def assert_llm_pool_admin(user: UserRecord) -> None:
    """Reject members and agent admins from provider configuration."""
    if not is_llm_pool_admin(user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only an organization admin can configure LLM providers",
        )


def resolve_llm_pool_tenant_id(user: UserRecord, requested: str | None) -> uuid.UUID | None:
    """Resolve the tenant whose model pool the caller may see or mutate.

    Platform admins may pass any ``tenant_id`` or omit it (all / global).
    Everyone else is locked to their own company. Members without a tenant
    get ``None`` so callers can return an empty list instead of every row.
    """
    if requested not in (None, ""):
        try:
            tid = uuid.UUID(requested)
        except ValueError:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid tenant_id") from None
        if not is_platform_admin(user) and str(user.tenant_id) != requested:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Cannot access another company's models",
            )
        return tid

    return user.tenant_id


def require_llm_pool_tenant_id(user: UserRecord, requested: str | None) -> uuid.UUID:
    """Resolve the company for a pool write. Platform admins must pass one."""
    assert_llm_pool_admin(user)
    if is_platform_admin(user) and requested in (None, ""):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Select a company to add a model",
        )
    tid = resolve_llm_pool_tenant_id(user, requested)
    if tid is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="No company is assigned")
    return tid


def assert_can_manage_model(user: UserRecord, model: LLMModelRecord) -> None:
    """Org admins may only mutate models that belong to their company."""
    assert_llm_pool_admin(user)
    if is_platform_admin(user):
        return
    if model.tenant_id is None or model.tenant_id != user.tenant_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cannot manage another company's models",
        )


def serialize_llm_model(
    model: LLMModelRecord,
    *,
    is_admin: bool,
    default_model_id: uuid.UUID | None,
    fallback_model_id: uuid.UUID | None = None,
) -> LLMModelOut:
    """Build an API payload. Members never receive keys or endpoints."""
    out = LLMModelOut.model_validate(model)
    out.is_default = default_model_id is not None and model.id == default_model_id
    out.is_fallback = fallback_model_id is not None and model.id == fallback_model_id
    if is_admin:
        if is_subscription_row(model):
            out.api_key_masked = ""
            return out
        try:
            key = get_model_api_key(model)
        except ValueError:
            key = ""
        out.api_key_masked = f"****{key[-4:]}" if len(key) > 4 else "****"
        return out
    out.api_key_masked = ""
    out.base_url = None
    out.request_timeout = None
    out.max_tokens_per_day = None
    return out


def model_usable_in_tenant(model: LLMModelRecord, tenant_id: uuid.UUID | None) -> bool:
    """True only when ``model`` is an enabled row owned by ``tenant_id``.

    Global (``tenant_id is None``) and other-company rows are never usable by
    members or agents. End users inherit only their org's pool.
    """
    if not model.enabled or tenant_id is None or model.tenant_id is None:
        return False
    return model.tenant_id == tenant_id


def owned_model_or_none(model: LLMModelRecord | None, tenant_id: uuid.UUID | None) -> LLMModelRecord | None:
    """Return ``model`` when it belongs to ``tenant_id``, otherwise ``None``."""
    if model is None or not model_usable_in_tenant(model, tenant_id):
        return None
    return model


_GROK_FAMILY = frozenset({"grok", "xai", "x-ai", "x_ai"})
_OPENAI_FAMILY = frozenset({"openai", "openai-response", "openai_response"})
_SUBSCRIPTION_KINDS = frozenset({"grok_subscription", "chatgpt_subscription"})


def is_grok_family(model: LLMModelRecord | None) -> bool:
    provider = (getattr(model, "provider", None) or "").strip().lower()
    return provider in _GROK_FAMILY


def is_openai_family(model: LLMModelRecord | None) -> bool:
    provider = (getattr(model, "provider", None) or "").strip().lower()
    return provider in _OPENAI_FAMILY


def is_grok_api_key_row(model: LLMModelRecord | None) -> bool:
    """True for a company Grok/xAI console-key row (not SuperGrok OAuth)."""
    if model is None or not is_grok_family(model):
        return False
    return bool((getattr(model, "auth_kind", None) or "api_key") != "grok_subscription")


def is_openai_api_key_row(model: LLMModelRecord | None) -> bool:
    """True for a company OpenAI console-key row (not ChatGPT OAuth)."""
    if model is None or not is_openai_family(model):
        return False
    return bool((getattr(model, "auth_kind", None) or "api_key") != "chatgpt_subscription")


def is_subscription_row(model: LLMModelRecord | None) -> bool:
    return (getattr(model, "auth_kind", None) or "") in _SUBSCRIPTION_KINDS


def subscription_replaces_api_key(subscription: LLMModelRecord, current: LLMModelRecord | None) -> bool:
    """True when a just-connected subscription should take over this API-key default."""
    kind = getattr(subscription, "auth_kind", "") or ""
    if kind == "grok_subscription":
        return current is None or is_grok_api_key_row(current)
    if kind == "chatgpt_subscription":
        return current is None or is_openai_api_key_row(current)
    return False


def is_replaceable_api_key_row(model: LLMModelRecord | None) -> bool:
    return is_grok_api_key_row(model) or is_openai_api_key_row(model)


def company_provider_rows(rows: Iterable[LLMModelRecord], tenant_id: uuid.UUID | None) -> tuple[LLMModelRecord, ...]:
    """The company catalog: the enabled API-key rows of ``tenant_id`` that hold a stored key, in id order.

    Every guest of the company carries these rows' provider keys and endpoints for the providers no assigned row and no
    OAuth sign-in already owns (``AgentManager._effective_catalog``), so a switch between such providers never changes
    the guest's ``env`` or ``models.providers``. A subscription row is an OAuth profile file, not a key.
    """
    return tuple(
        sorted(
            (
                row
                for row in rows
                if model_usable_in_tenant(row, tenant_id) and not is_subscription_row(row) and row.api_key_encrypted
            ),
            key=lambda row: str(row.id),
        )
    )


async def company_provider_catalog(tenant_id: uuid.UUID | None) -> tuple[LLMModelRecord, ...]:
    """``company_provider_rows`` read fresh from the database; a row whose stored key cannot be read is left out."""
    if tenant_id is None:
        return ()
    return company_provider_rows(await llm_model_dao.list_enabled_readable(tenant_id=tenant_id), tenant_id)


def assert_distinct_model_slots(
    primary_id: uuid.UUID | None,
    fallback_id: uuid.UUID | None,
) -> None:
    """Reject overlapping primary / fallback assignments."""
    filled = [mid for mid in (primary_id, fallback_id) if mid is not None]
    if len(filled) != len(set(filled)):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Primary and fallback models must be different",
        )


async def lock_company_slots(tenant_id: uuid.UUID) -> None:
    """Lock the company's tenant row in the caller's transaction, ahead of any model or agent row lock.

    Slot writers and subscription refreshes take the tenant row first and the model and agent rows after it; a writer
    that touches those rows first can deadlock with them.
    """
    async with optional_connection_ctx() as db:
        if db is not None:
            await lock_tenants(db, (tenant_id,))


@asynccontextmanager
async def company_slots_mutation(tenant_id: uuid.UUID) -> AsyncGenerator[TenantRecord | None]:
    """Lock the company's tenant row, then yield the tenant read from the database after the lock.

    Reading, validating, the tenant write and the agent mirror of one slot change share this transaction, even for a
    caller with no surrounding connection context. The read skips the shared Redis tenant snapshot, which can still
    hold the previous slots right after a writer commits. Take it before any agent row lock and before inserting any
    row that references the tenant; never from the enqueue path.
    """
    async with optional_connection_ctx():
        await lock_company_slots(tenant_id)
        yield await tenant_dao.get(tenant_id, fresh=True)


async def apply_company_slots(tenant: TenantRecord, updates: Mapping[str, uuid.UUID | None]) -> TenantRecord:
    """Write ``updates`` onto the locked tenant, then both final slots onto every agent of the company.

    Only agents whose slots differ are written; pinned, empty and stale slots all follow the company. Call it inside
    :func:`company_slots_mutation`. The guest rewrite stays in the post-commit ``schedule_company_models_push``.
    """
    updated = await tenant_dao.update(db_obj=tenant, obj_in=updates)
    changed = await agent_dao.mirror_company_models(
        tenant_id=tenant.id,
        primary_model_id=updates.get("default_model_id", tenant.default_model_id),
        fallback_model_id=updates.get("default_fallback_model_id", tenant.default_fallback_model_id),
    )
    logger.info("[company_slots] tenant {}: {} agent(s) now follow the company slots", tenant.id, changed)
    return updated


def primary_slot_updates(model: LLMModelRecord, tenant: TenantRecord) -> dict[str, uuid.UUID | None]:
    """Make ``model`` the company primary; a fallback on the same row is cleared in the same update."""
    updates: dict[str, uuid.UUID | None] = {"default_model_id": model.id}
    if tenant.default_fallback_model_id == model.id:
        updates["default_fallback_model_id"] = None
    return updates


async def _activation_slot_updates(model: LLMModelRecord, tenant: TenantRecord) -> dict[str, uuid.UUID | None]:
    """Slot changes a just-connected pool row earns: a free or replaceable primary, else a free fallback."""
    if tenant.default_model_id is None:
        return primary_slot_updates(model, tenant)
    current_default = await llm_model_dao.get(tenant.default_model_id)
    if is_subscription_row(model) and subscription_replaces_api_key(model, current_default):
        return primary_slot_updates(model, tenant)
    if tenant.default_fallback_model_id is None and tenant.default_model_id != model.id:
        return {"default_fallback_model_id": model.id}
    return {}


async def activate_pool_model_for_tenant(model: LLMModelRecord) -> None:
    """Give a connected pool row the company primary or a free fallback and mirror the slots onto every agent."""
    from app.services.openclaw_company_models import schedule_company_models_push
    from app.services.openclaw_hot_cache import drop_model_caches

    run_after_commit(drop_model_caches)
    if model.tenant_id is not None:
        schedule_company_models_push(model.tenant_id)
    if model.tenant_id is None or not model.enabled:
        return
    async with company_slots_mutation(model.tenant_id) as tenant:
        if tenant is None:
            return
        updates = await _activation_slot_updates(model, tenant)
        if updates:
            await apply_company_slots(tenant, updates)


async def _first_usable_tenant_model(tenant_id: uuid.UUID) -> LLMModelRecord | None:
    rows = await llm_model_dao.list_for_tenant(tenant_id)
    owned = [row for row in rows if model_usable_in_tenant(row, tenant_id)]
    if not owned:
        return None
    for row in owned:
        if is_subscription_row(row):
            return row
    return owned[0]


def _slot_replacement(
    assigned_id: uuid.UUID | None,
    owned: LLMModelRecord | None,
    company: LLMModelRecord | None,
) -> uuid.UUID | object | None:
    """Return a new slot id, or ``_UNCHANGED`` when the current assignment is valid."""
    if owned is not None:
        return _UNCHANGED
    if company is not None:
        return company.id
    if assigned_id is not None:
        return None
    return _UNCHANGED


_UNCHANGED = object()


async def ensure_agent_company_models(agent: AgentRecord) -> AgentRecord:
    """Keep agent slots on this company's pool; replace foreign or empty slots."""
    raw_tenant = getattr(agent, "tenant_id", None)
    if not isinstance(raw_tenant, uuid.UUID):
        return agent
    tenant_id = raw_tenant
    tenant = await tenant_dao.get(tenant_id)
    if tenant is None:
        return agent

    wanted = [
        getattr(agent, "primary_model_id", None),
        getattr(agent, "fallback_model_id", None),
        tenant.default_model_id,
        getattr(tenant, "default_fallback_model_id", None),
    ]
    loaded = {row.id: row for row in await llm_model_dao.get_many([mid for mid in wanted if mid])}

    def owned(mid: uuid.UUID | None) -> LLMModelRecord | None:
        return owned_model_or_none(loaded.get(mid) if mid else None, tenant_id)

    tenant_primary = owned(tenant.default_model_id)
    if tenant_primary is None or is_replaceable_api_key_row(tenant_primary):
        grok_sub = await llm_model_dao.get_subscription_for_tenant(tenant_id, auth_kind="grok_subscription")
        chatgpt_sub = await llm_model_dao.get_subscription_for_tenant(tenant_id, auth_kind="chatgpt_subscription")
        picked = None
        if is_grok_api_key_row(tenant_primary) and grok_sub is not None:
            picked = grok_sub
        elif is_openai_api_key_row(tenant_primary) and chatgpt_sub is not None:
            picked = chatgpt_sub
        elif tenant_primary is None:
            picked = grok_sub or chatgpt_sub
        if picked is not None and model_usable_in_tenant(picked, tenant_id):
            loaded[picked.id] = picked
            tenant_primary = picked
            if tenant.default_model_id != picked.id:
                _ = await tenant_dao.update(db_obj=tenant, obj_in={"default_model_id": picked.id})
                _ = await agent_dao.assign_primary_where_null(tenant_id=tenant_id, model_id=picked.id)
    if tenant_primary is None:
        picked = await _first_usable_tenant_model(tenant_id)
        if picked is not None:
            tenant_primary = picked
            loaded[picked.id] = picked
            if tenant.default_model_id != picked.id:
                _ = await tenant_dao.update(db_obj=tenant, obj_in={"default_model_id": picked.id})
                _ = await agent_dao.assign_primary_where_null(tenant_id=tenant_id, model_id=picked.id)

    tenant_fallback = owned(getattr(tenant, "default_fallback_model_id", None))
    updates: dict[str, uuid.UUID | None] = {}
    agent_primary = owned(agent.primary_model_id)
    if (
        is_replaceable_api_key_row(agent_primary)
        and tenant_primary is not None
        and is_subscription_row(tenant_primary)
        and subscription_replaces_api_key(tenant_primary, agent_primary)
    ):
        updates["primary_model_id"] = tenant_primary.id
    else:
        primary_next = _slot_replacement(getattr(agent, "primary_model_id", None), agent_primary, tenant_primary)
        if primary_next is not _UNCHANGED:
            updates["primary_model_id"] = primary_next if isinstance(primary_next, uuid.UUID) else None
    fallback_next = _slot_replacement(
        getattr(agent, "fallback_model_id", None),
        owned(getattr(agent, "fallback_model_id", None)),
        tenant_fallback,
    )
    if fallback_next is not _UNCHANGED:
        updates["fallback_model_id"] = fallback_next if isinstance(fallback_next, uuid.UUID) else None
    if not updates:
        return agent
    return await agent_dao.update(db_obj=agent, obj_in=updates)


async def assert_models_in_tenant_pool(
    tenant_id: uuid.UUID | None,
    *model_ids: uuid.UUID | None,
) -> None:
    """Reject agent model assignments that are missing, disabled, or off-tenant."""
    wanted = [mid for mid in model_ids if mid is not None]
    if not wanted:
        return
    loaded = {row.id: row for row in await llm_model_dao.get_many(wanted)}
    for mid in wanted:
        model = loaded.get(mid)
        if model is None or not model_usable_in_tenant(model, tenant_id):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Model is not available to this company",
            )
