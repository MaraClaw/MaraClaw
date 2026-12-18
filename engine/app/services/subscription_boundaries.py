from uuid import UUID

from fastapi import HTTPException

from app.core.security import raise_if_password_change_required
from app.dao.llm_dao import llm_model_dao
from app.dao.user_dao import user_dao
from app.db.session import get_connection
from app.records.llm import LLMModelRecord, RefreshFence, SubscriptionRenewalCandidate
from app.records.user import UserRecord
from app.services.enterprise_llm import assert_can_manage_model, assert_llm_pool_admin

_MODEL_CHANGED = "Model changed during subscription request; retry"


class SubscriptionRefreshError(HTTPException):
    """A refresh the stored login or the identity provider refused (409); ``terminal`` says retrying cannot fix it.

    Terminal: the provider reports the grant invalid, revoked or expired, or the row has no refresh token, so only a
    new sign-in helps. Any other failure of the refresh (the "Model changed" 409 included) is not an instance of
    this class or has ``terminal`` false: it may succeed on the next attempt, unless ``outcome_unknown``: the provider
    answered without settling the refresh, so its single-use refresh token may be spent and the next caller is told to
    connect again.
    """

    terminal: bool
    outcome_unknown: bool

    def __init__(self, detail: str, *, terminal: bool, outcome_unknown: bool = False) -> None:
        super().__init__(status_code=409, detail=detail)
        self.terminal = terminal
        self.outcome_unknown = outcome_unknown


async def fresh_subscription_actor(user: UserRecord) -> UserRecord:
    db = get_connection()
    if db is None:
        return user
    if user.tenant_id is not None:
        await active_subscription_tenant(user.tenant_id)
    await db.execute("SELECT id FROM users WHERE id = %(id)s FOR UPDATE", {"id": user.id})
    fresh = await user_dao.get_with_identity(user.id, fresh=True)
    if (
        fresh is None
        or not fresh.is_active
        or fresh.tenant_id != user.tenant_id
        or fresh.identity_id != user.identity_id
    ):
        raise HTTPException(status_code=403, detail="Administrator authority changed")
    if fresh.identity_id is not None:
        await db.execute("SELECT id FROM identities WHERE id = %(id)s FOR UPDATE", {"id": fresh.identity_id})
        fresh = await user_dao.get_with_identity(user.id, fresh=True)
    if (
        fresh is None
        or not fresh.is_active
        or fresh.tenant_id != user.tenant_id
        or fresh.identity_id != user.identity_id
        or fresh.identity is None
        or not fresh.identity.is_active
    ):
        raise HTTPException(status_code=403, detail="Identity is inactive")
    raise_if_password_change_required(fresh)
    assert_llm_pool_admin(fresh)
    return fresh


async def fresh_subscription_owner(actor_id: UUID, identity_id: UUID, tenant_id: UUID | None) -> UserRecord:
    """Reload a recorded actor where no session exists (the OAuth browser callback), then run every actor check."""
    owner = await user_dao.get_with_identity(actor_id, fresh=True)
    if owner is None or (owner.identity_id, owner.tenant_id) != (identity_id, tenant_id):
        raise HTTPException(status_code=403, detail="Administrator authority changed")
    return await fresh_subscription_actor(owner)


async def active_subscription_tenant(tenant_id: UUID) -> None:
    db = get_connection()
    if db is None:
        return
    tenant = await db.fetchone("SELECT is_active FROM tenants WHERE id = %(id)s FOR UPDATE", {"id": tenant_id})
    if tenant is None or not tenant["is_active"]:
        raise HTTPException(status_code=403, detail="Company is inactive")


def same_company_provider(current: LLMModelRecord, snapshot: LLMModelRecord | SubscriptionRenewalCandidate) -> bool:
    """Whether ``current`` is still the row of the company and the provider ``snapshot`` was taken for."""
    return (current.tenant_id, current.auth_kind) == (snapshot.tenant_id, snapshot.auth_kind)


async def locked_subscription_model(snapshot: LLMModelRecord, actor: UserRecord | None = None) -> LLMModelRecord:
    """The row as it is now, read under the company lock, its own row lock and the actor's fresh authority.

    Whether it changed since ``snapshot`` is the caller's to decide, except that a row which has become another
    company's or another provider's is refused (409): a request made for ``snapshot`` is never carried out on it.
    Without a database the snapshot is the answer.
    """
    db = get_connection()
    if db is None:
        return snapshot
    if actor is not None:
        actor = await fresh_subscription_actor(actor)
    if snapshot.tenant_id is not None and (actor is None or snapshot.tenant_id != actor.tenant_id):
        await active_subscription_tenant(snapshot.tenant_id)
    await db.execute("SELECT id FROM llm_models WHERE id = %(id)s FOR UPDATE", {"id": snapshot.id})
    current = await llm_model_dao.get(snapshot.id)
    if current is None:
        raise HTTPException(status_code=404, detail="Model not found")
    if actor is not None:
        assert_can_manage_model(actor, current)
    if not same_company_provider(current, snapshot):
        raise HTTPException(status_code=409, detail=_MODEL_CHANGED)
    return current


async def unchanged_subscription_model(snapshot: LLMModelRecord, actor: UserRecord | None = None) -> LLMModelRecord:
    current = await locked_subscription_model(snapshot, actor)
    if current != snapshot:
        raise HTTPException(status_code=409, detail=_MODEL_CHANGED)
    return current


async def end_subscription_refresh(model_id: UUID, fence: RefreshFence | None) -> None:
    """End the row's refresh attempt in the transaction that rewrites its tokens, so both commit or neither does.

    A refresh settles the claim it holds and is refused (409, the write rolls back) when that claim is no longer on
    record; a new sign-in has no claim and ends whatever attempt the row has, an unresolved one included.
    """
    if get_connection() is None:
        return
    if fence is None:
        await llm_model_dao.supersede_refresh(model_id)
    elif not await llm_model_dao.end_refresh(fence):
        raise HTTPException(status_code=409, detail=_MODEL_CHANGED)
