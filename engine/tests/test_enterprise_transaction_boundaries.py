from __future__ import annotations

import asyncio
import uuid
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, HTTPException, Request
from httpx import ASGITransport, AsyncClient
from tests.test_enterprise_llm import _model
from tests.transaction_pool_fakes import CountingPool

from app.api import enterprise
from app.core.domain.users import UserRole
from app.db import session
from app.db.connection import DbConnection
from app.records.identity import IdentityRecord
from app.records.user import UserRecord
from app.schemas.schemas import LLMModelCreate, LLMModelUpdate
from refresh_attempt_fakes import AUTHORITY_CHANGES, Database, FencedProvider, database, kit, provider
from subscription_renewal_fakes import Kit, clock, stored_row

if TYPE_CHECKING:
    from tests.enterprise_audit_fakes import AuditDatabase

pytest_plugins = ("tests.enterprise_audit_fakes",)
__all__ = ["clock", "database", "kit", "provider"]


@pytest.fixture
def owned_pool(monkeypatch):
    pool = CountingPool()
    monkeypatch.setattr(session, "get_pool", lambda: pool)
    monkeypatch.setattr(DbConnection, "execute", AsyncMock())
    monkeypatch.setattr(DbConnection, "fetchone", AsyncMock(return_value={"is_active": True}))
    return pool


async def test_model_creation_and_default_assignment_share_owned_transaction(monkeypatch, owned_pool):
    model = _model()
    user = UserRecord(id=model.id, tenant_id=model.tenant_id, role=UserRole.ORG_ADMIN)
    observed = []

    async def create(**kwargs):
        observed.append(session.get_connection())
        return model

    async def fail_assignment(**kwargs):
        observed.append(session.get_connection())
        raise RuntimeError("assignment failed")

    monkeypatch.setattr(enterprise.llm_model_dao, "create", create)
    monkeypatch.setattr(enterprise.tenant_dao, "get", AsyncMock(return_value=SimpleNamespace(default_model_id=None)))
    monkeypatch.setattr(enterprise.tenant_dao, "update", fail_assignment)
    with pytest.raises(RuntimeError, match="assignment failed"):
        await enterprise.add_llm_model(
            LLMModelCreate(
                provider="grok", model="grok", api_key="secret", label="", temperature=0.2, reasoning_effort=None
            ),
            None,
            user,
        )
    assert observed[0] is not None
    assert observed[0] is observed[1]
    assert owned_pool.raw.commits == 0
    assert owned_pool.raw.rollbacks == 1


@pytest.mark.parametrize("failure", ["none", "outer", "audit"])
@pytest.mark.parametrize("operation", ["create", "update", "delete", "set_default", "set_fallback"])
async def test_model_mutation_and_audit_share_transaction_and_recover_savepoint(
    audit_db: AuditDatabase, failure: str, operation: str
) -> None:
    # Given
    audit_db.reject_audit = failure == "audit"
    before = deepcopy(audit_db.rows)
    # When
    with pytest.raises(RuntimeError, match="later mutation failed") if failure == "outer" else nullcontext():
        async with session.connection_ctx():
            if operation == "create":
                await enterprise.add_llm_model(
                    LLMModelCreate(
                        provider="anthropic",
                        model="new-model",
                        api_key="new-secret",
                        label="New",
                        temperature=0.2,
                        reasoning_effort=None,
                    ),
                    None,
                    audit_db.actor,
                )
            elif operation == "update":
                await enterprise.update_llm_model(
                    audit_db.model.id,
                    LLMModelUpdate(label="Renamed", temperature=None, reasoning_effort=None),
                    audit_db.actor,
                )
            elif operation == "delete":
                await enterprise.remove_llm_model(audit_db.model.id, False, audit_db.actor)
            else:
                assignment = {
                    "set_default": enterprise.set_default_llm_model,
                    "set_fallback": enterprise.set_fallback_llm_model,
                }[operation]
                await assignment(audit_db.model.id, audit_db.actor)
            assert audit_db.commits == 0
            assert len(audit_db.events) == (0 if failure == "audit" else 1)
            if failure == "outer":
                raise RuntimeError("later mutation failed")
    # Then
    assert audit_db.pool.checkouts == audit_db.pool.releases == 1
    if failure == "outer":
        assert audit_db.commits == 0
        assert audit_db.rollbacks == 1
        assert audit_db.rows == before
        assert audit_db.events == []
    else:
        assert audit_db.commits == 1
        assert audit_db.rollbacks == 0
        assert any(audit_db.rows[table] != before[table] for table in ("llm_models", "tenants"))
        assert len(audit_db.events) == (0 if failure == "audit" else 1)
    assert "SAVEPOINT admin_audit_write" in audit_db.statements
    assert ("ROLLBACK TO SAVEPOINT admin_audit_write" in audit_db.statements) == (failure == "audit")
    assert "RELEASE SAVEPOINT admin_audit_write" in audit_db.statements


async def test_admin_refresh_rechecks_revoked_actor_even_when_credentials_changed(
    kit: Kit, provider: FencedProvider, database: Database
) -> None:
    # Given an admin whose refresh is at the provider.
    model = database.add(stored_row(kit))
    user = provider.admin_for(model)
    provider.gate = asyncio.Event()
    task = asyncio.create_task(kit.admin_refresh()(user, model.id))
    await asyncio.wait_for(provider.entered.wait(), 2)

    # When the admin is revoked and the row changes before the provider answers.
    provider.change_authority(is_active=False)
    database.rows[model.id] = replace(model, label="changed")
    provider.gate.set()

    # Then the recheck refuses the write, nothing was saved, and no connection was held during the provider call.
    with pytest.raises(HTTPException) as exc:
        await task
    assert exc.value.status_code in {401, 403}
    assert provider.writes == []
    assert [(call.checkouts, call.transaction) for call in provider.during_call] == [(0, False)]


def _actor(model):
    identity = IdentityRecord(id=uuid.uuid4())
    return UserRecord(
        id=uuid.uuid4(), tenant_id=model.tenant_id, role=UserRole.ORG_ADMIN, identity_id=identity.id, identity=identity
    )


@pytest.mark.parametrize("change", [*AUTHORITY_CHANGES, "model", "credential"])
async def test_refresh_rejects_changed_authority_or_snapshot(
    kit: Kit, provider: FencedProvider, database: Database, owned_pool: CountingPool, change: str
) -> None:
    # Given an admin whose refresh is at the provider.
    model = database.add(stored_row(kit))
    user = provider.admin_for(model)
    provider.gate = asyncio.Event()
    task = asyncio.create_task(kit.admin_refresh()(user, model.id))
    await asyncio.wait_for(provider.entered.wait(), 2)

    # When their authority or the row changes before the provider answers.
    if change == "model":
        database.rows[model.id] = replace(model, base_url="https://changed.invalid")
    elif change == "credential":
        database.rows[model.id] = replace(model, refresh_token_encrypted="newer-refresh")
    else:
        provider.revoke(change)
    provider.gate.set()

    # Then the write is refused (a changed authority is a 403, a changed row a 409), nothing was saved and no
    # connection was held during the provider call.
    with pytest.raises(HTTPException) as exc:
        await task
    assert exc.value.status_code == (409 if change in {"model", "credential"} else 403)
    assert provider.writes == []
    assert owned_pool.active == 0
    assert [(call.checkouts, call.transaction) for call in provider.during_call] == [(0, False)]


@pytest.mark.parametrize("failure", ["error", "cancel"])
async def test_probe_remote_failure_or_cancel_releases_checkout(monkeypatch, owned_pool, failure):
    model = _model()
    user = _actor(model)
    monkeypatch.setattr(enterprise.llm_model_dao, "get", AsyncMock(return_value=model))
    monkeypatch.setattr(enterprise.user_dao, "get_with_identity", AsyncMock(return_value=user))

    async def complete(**kwargs):
        assert session.get_connection() is None
        assert owned_pool.active == 0
        async with session.connection_ctx():
            pass
        if failure == "cancel":
            raise asyncio.CancelledError
        raise RuntimeError("probe failed")

    monkeypatch.setattr(enterprise, "create_llm_client", lambda **kwargs: SimpleNamespace(complete=complete))
    request = enterprise.LLMTestRequest(provider=model.provider, model=model.model, model_id=str(model.id))
    if failure == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await enterprise.probe_llm_model(request, user)
    else:
        result = await enterprise.probe_llm_model(request, user)
        assert result["success"] is False
    assert owned_pool.active == 0


async def test_probe_drops_spaces_pasted_around_the_typed_key_as_a_saved_key_is_read(monkeypatch, owned_pool):
    user = _actor(_model())
    monkeypatch.setattr(enterprise.user_dao, "get_with_identity", AsyncMock(return_value=user))
    keys = []

    def client(**kwargs):
        keys.append(kwargs["api_key"])
        return SimpleNamespace(complete=AsyncMock(return_value=SimpleNamespace(content="ok")))

    monkeypatch.setattr(enterprise, "create_llm_client", client)
    request = enterprise.LLMTestRequest(provider="openai", model="model", api_key=" typed-\nkey \n")
    result = await enterprise.probe_llm_model(request, user)
    assert (result["success"], keys) == (True, ["typed-key"])


async def test_probe_rejects_authority_revoked_during_completion(monkeypatch, owned_pool):
    model = _model()
    user = _actor(model)
    monkeypatch.setattr(enterprise.llm_model_dao, "get", AsyncMock(return_value=model))
    monkeypatch.setattr(enterprise.user_dao, "get_with_identity", AsyncMock(return_value=replace(user, role="member")))

    async def complete(**kwargs):
        assert session.get_connection() is None
        assert owned_pool.active == 0
        return SimpleNamespace(content="ok")

    monkeypatch.setattr(enterprise, "create_llm_client", lambda **kwargs: SimpleNamespace(complete=complete))
    with pytest.raises(HTTPException) as exc:
        await enterprise.probe_llm_model(
            enterprise.LLMTestRequest(provider=model.provider, model=model.model, model_id=str(model.id)), user
        )
    assert exc.value.status_code == 403


async def test_invitation_batch_failure_discards_email_effects(monkeypatch, owned_pool):
    model = _model()
    user = _actor(model)
    monkeypatch.setattr(enterprise.tenant_dao, "get", AsyncMock(return_value=SimpleNamespace(name="Company")))
    monkeypatch.setattr(enterprise, "_ensure_invitation_email_enabled", AsyncMock())
    monkeypatch.setattr(
        enterprise.platform_service, "get_public_base_url", AsyncMock(return_value="https://app.invalid")
    )
    batches = []

    async def issue_many(items):
        batches.append((session.get_connection(), len(items)))
        raise RuntimeError("invitation batch failed")

    monkeypatch.setattr(enterprise.invitation_delivery_dao, "issue_many", issue_many)
    with pytest.raises(RuntimeError, match="invitation batch"):
        await enterprise.invite_users(
            Request({"type": "http"}),
            enterprise.UserInviteRequest(emails=["one@example.com", "two@example.com"]),
            user,
        )
    [(connection, size)] = batches
    assert connection is not None
    assert size == 2
    assert owned_pool.raw.rollbacks == 1


async def test_isolated_http_probe_uses_no_request_wide_checkout(monkeypatch, owned_pool):
    model = _model()
    user = _actor(model)
    app = FastAPI()
    app.include_router(enterprise.router)
    app.dependency_overrides[enterprise.get_current_admin] = lambda: user
    monkeypatch.setattr(enterprise.llm_model_dao, "get", AsyncMock(return_value=model))
    monkeypatch.setattr(enterprise.user_dao, "get_with_identity", AsyncMock(return_value=user))

    async def complete(**kwargs):
        assert session.get_connection() is None
        assert owned_pool.active == 0
        return SimpleNamespace(content="ok")

    monkeypatch.setattr(enterprise, "create_llm_client", lambda **kwargs: SimpleNamespace(complete=complete))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/enterprise/llm-test",
            json={
                "provider": model.provider,
                "model": model.model,
                "model_id": str(model.id),
            },
        )
        assert response.status_code == 200
        assert response.json()["reply"] == "ok"
        invalid = await client.post("/enterprise/llm-test", json={})
        assert invalid.status_code == 422
