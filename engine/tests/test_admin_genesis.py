"""Tests for genesis platform admin + org admin administration rules."""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Annotated, Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import Depends, FastAPI, HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from starlette.requests import Request
from tests.membership_generation_fixtures import pin_membership_generation
from tests.transaction_pool_fakes import CountingPool

from app.api import admin as admin_api, auth as auth_api
from app.core import security as security_mod
from app.core.domain.users import UserRole
from app.core.json_types import object_mapping_from
from app.core.security import decode_access_token, get_current_user, hash_password, verify_password
from app.db import session
from app.records.identity import IdentityRecord
from app.records.organization_plan import OrganizationPlanId
from app.records.user import UserRecord
from app.schemas.schemas import TokenResponse
from app.services import system_org_seeder as org_seeder, tenant_provisioning

PHONE = "+84912345678"


def _dummy_request() -> Request:
    return Request(
        {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/",
            "raw_path": b"/",
            "query_string": b"",
            "headers": [],
            "client": ("127.0.0.1", 1),
            "server": ("127.0.0.1", 8000),
        }
    )


_NOW = datetime.now(UTC)
_DEFAULT_TEST_PASSWORD = "initial-password"
_MARACLAW_ID = uuid.uuid4()


def _patch_maraclaw(monkeypatch, seeder, *, tenant_id=None):
    tid = tenant_id or _MARACLAW_ID
    tenant = SimpleNamespace(id=tid, slug="maraclaw", name="MaraClaw", is_active=True)
    monkeypatch.setattr(seeder.tenant_dao, "get_by_slug", AsyncMock(return_value=tenant))
    monkeypatch.setattr(
        "app.services.registration_service.registration_service.bind_org_member",
        AsyncMock(),
    )
    return tenant


@pytest.fixture(autouse=True)
def seed_lock(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    from app.services import platform_admin_seeder

    lock = AsyncMock()
    monkeypatch.setattr(platform_admin_seeder, "_lock_seed", lock)
    return lock


def _identity_record(
    *,
    email="admin@example.com",
    password=_DEFAULT_TEST_PASSWORD,
    must_change_password=True,
    is_platform_admin=True,
    is_active=True,
):
    return IdentityRecord(
        id=uuid.uuid4(),
        email=email,
        phone=None,
        password_hash=hash_password(password),
        is_active=is_active,
        email_verified=True,
        is_platform_admin=is_platform_admin,
        must_change_password=must_change_password,
        created_at=_NOW,
        updated_at=_NOW,
    )


def _user_record(identity: IdentityRecord, *, role="platform_admin", tenant_id=None, is_genesis=None):
    return UserRecord(
        id=uuid.uuid4(),
        identity_id=identity.id,
        tenant_id=tenant_id,
        display_name="Admin",
        role=UserRole(role),
        is_active=True,
        registration_source="bootstrap",
        created_at=_NOW,
        is_genesis=role == "platform_admin" if is_genesis is None else is_genesis,
        identity=identity,
    )


def _identity_ns(
    *,
    email="admin@example.com",
    password=_DEFAULT_TEST_PASSWORD,
    must_change_password=True,
    is_platform_admin=True,
):
    return SimpleNamespace(
        id=uuid.uuid4(),
        email=email,
        phone=None,
        password_hash=hash_password(password),
        is_active=True,
        email_verified=True,
        is_platform_admin=is_platform_admin,
        must_change_password=must_change_password,
        created_at=_NOW,
        updated_at=_NOW,
    )


def _user_ns(identity, *, role="platform_admin"):
    return SimpleNamespace(
        id=uuid.uuid4(),
        identity_id=identity.id,
        identity=identity,
        role=role,
        tenant_id=uuid.uuid4(),
        display_name="Admin",
        avatar_url=None,
        email=identity.email,
        is_active=True,
        is_platform_admin=identity.is_platform_admin,
        must_change_password=identity.must_change_password,
        email_verified=True,
        created_at=_NOW,
        registration_source="bootstrap",
        title=None,
        primary_mobile=None,
    )


@pytest.mark.asyncio
async def test_login_returns_must_change_password(monkeypatch):
    identity = _identity_ns(must_change_password=True)
    user = _user_ns(identity)
    tenant = SimpleNamespace(id=user.tenant_id, is_active=True, name="Default")

    monkeypatch.setattr("app.dao.identity_dao.get_by_login_identifier", AsyncMock(return_value=identity))
    monkeypatch.setattr("app.dao.user_dao.get_by_identity_id", AsyncMock(return_value=[user]))
    monkeypatch.setattr(security_mod.user_dao, "get", AsyncMock(return_value=user))
    monkeypatch.setattr(security_mod.identity_dao, "get_auth_generation", AsyncMock(return_value=7))
    pin_membership_generation(monkeypatch)
    monkeypatch.setattr("app.dao.tenant_dao.get", AsyncMock(return_value=tenant))

    data: Any = SimpleNamespace(
        login_identifier=identity.email,
        password="initial-password",
        tenant_id=None,
    )
    result = await auth_api.login(data, AsyncMock(), _dummy_request())
    assert isinstance(result, TokenResponse)
    assert result.must_change_password is True
    assert result.user is not None
    assert result.user.must_change_password is True
    assert result.access_token


@pytest.mark.asyncio
async def test_get_current_user_blocks_when_must_change_password(monkeypatch):
    identity = _identity_record(must_change_password=True)
    user = _user_record(identity)
    monkeypatch.setattr(security_mod.user_dao, "get", AsyncMock(return_value=user))
    monkeypatch.setattr(security_mod.identity_dao, "get_auth_generation", AsyncMock(return_value=7))
    pin_membership_generation(monkeypatch)
    token = await security_mod.create_access_token(str(user.id), user.role)

    monkeypatch.setattr("app.dao.user_dao.get_with_identity", AsyncMock(return_value=user))

    credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
    with pytest.raises(HTTPException) as exc:
        await security_mod.get_current_user(credentials)
    assert exc.value.status_code == 403
    detail = object_mapping_from(exc.value.detail)
    assert detail["must_change_password"] is True


@pytest.mark.asyncio
async def test_get_authenticated_user_allows_must_change_password(monkeypatch):
    identity = _identity_record(must_change_password=True)
    user = _user_record(identity)
    monkeypatch.setattr(security_mod.user_dao, "get", AsyncMock(return_value=user))
    monkeypatch.setattr(security_mod.identity_dao, "get_auth_generation", AsyncMock(return_value=7))
    pin_membership_generation(monkeypatch)
    token = await security_mod.create_access_token(str(user.id), user.role)

    monkeypatch.setattr("app.dao.user_dao.get_with_identity", AsyncMock(return_value=user))

    credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
    got = await security_mod.get_authenticated_user(credentials)
    assert got.id == user.id


@pytest.mark.asyncio
async def test_load_user_from_access_token_enforces_password_change(monkeypatch):
    identity = _identity_record(must_change_password=True)
    user = _user_record(identity)
    monkeypatch.setattr(security_mod.user_dao, "get", AsyncMock(return_value=user))
    monkeypatch.setattr(security_mod.identity_dao, "get_auth_generation", AsyncMock(return_value=7))
    pin_membership_generation(monkeypatch)
    token = await security_mod.create_access_token(str(user.id), user.role)
    monkeypatch.setattr("app.dao.user_dao.get_with_identity", AsyncMock(return_value=user))

    with pytest.raises(HTTPException) as exc:
        await security_mod.load_user_from_access_token(token, enforce_password_change=True)
    assert exc.value.status_code == 403
    detail: Any = exc.value.detail
    assert detail["must_change_password"] is True


@pytest.mark.asyncio
async def test_change_password_clears_must_change_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given a forced-change genesis admin and persisted identity generation.
    identity = _identity_record(must_change_password=True, password="old-password")
    user = _user_record(identity)
    updated = []

    async def fake_update(*, db_obj, obj_in):
        updated.append(obj_in)
        for k, v in obj_in.items():
            setattr(db_obj, k, v)
        return db_obj

    monkeypatch.setattr("app.dao.user_dao.get_with_identity", AsyncMock(return_value=user))
    monkeypatch.setattr("app.dao.identity_dao.get", AsyncMock(return_value=identity))
    monkeypatch.setattr("app.dao.identity_dao.update", fake_update)
    bump = AsyncMock(return_value=8)
    monkeypatch.setattr(auth_api.identity_dao, "bump_auth_generation", bump)
    monkeypatch.setattr(auth_api.identity_dao, "get_auth_generation", AsyncMock(return_value=8))
    pin_membership_generation(monkeypatch)

    # When the admin replaces the initial password.
    data = auth_api.ChangePasswordRequest(old_password="old-password", new_password="new-secure-password")
    result = await auth_api.change_password(data, current_user=user)
    # Then the force-change flag clears and the caller receives the revoked generation's successor.
    assert result["ok"] is True
    assert result["must_change_password"] is False
    assert updated[0]["must_change_password"] is False
    bump.assert_awaited_once_with(identity.id)
    assert "access_token" in result
    claims = security_mod.decode_access_token(result["access_token"])
    assert (claims["sub"], claims["role"], claims["gen"]) == (str(user.id), user.role, 8)


@pytest.mark.asyncio
async def test_change_password_rejects_same_password(monkeypatch):
    identity = _identity_record(must_change_password=True, password="same-password")
    user = _user_record(identity)
    data: Any = SimpleNamespace(old_password="same-password", new_password="same-password")
    with pytest.raises(HTTPException) as exc:
        await auth_api.change_password(data, current_user=user)
    assert exc.value.status_code == 400
    assert "different" in str(exc.value.detail).lower()


@pytest.mark.asyncio
async def test_reset_password_clears_must_change_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given a forced-change identity and a valid single-use reset token.
    identity = _identity_ns(must_change_password=True)
    updated = []

    async def fake_update(*, db_obj, obj_in):
        updated.append(obj_in)
        return db_obj

    monkeypatch.setattr(
        "app.services.password_reset_service.consume_password_reset_token",
        AsyncMock(return_value={"identity_id": identity.id}),
    )
    monkeypatch.setattr("app.dao.identity_dao.get", AsyncMock(return_value=identity))
    monkeypatch.setattr("app.dao.identity_dao.update", fake_update)
    bump = AsyncMock(return_value=8)
    monkeypatch.setattr(auth_api.identity_dao, "bump_auth_generation", bump)
    mint = AsyncMock()
    monkeypatch.setattr(auth_api, "create_access_token", mint)

    # When the anonymous reset replaces the initial password.
    data = auth_api.ResetPasswordRequest(token="a" * 32, new_password="brand-new-password")
    result = await auth_api.reset_password(data)
    # Then the force-change flag clears and sessions revoke without issuing credentials.
    assert result["ok"] is True
    assert updated[0]["must_change_password"] is False
    assert "password_hash" in updated[0]
    bump.assert_awaited_once_with(identity.id)
    assert result == {"ok": True}
    mint.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_company_provisions_genesis_org_admin(monkeypatch):
    tenant_id = uuid.uuid4()
    tenant = SimpleNamespace(
        id=tenant_id,
        name="Acme",
        slug="acme-abc",
        tier=OrganizationPlanId.MAX,
        phone=PHONE,
        is_active=True,
        created_at=None,
    )
    provisioned = SimpleNamespace(
        tenant=tenant,
        org_admin=SimpleNamespace(id=uuid.uuid4(), role="org_admin"),
        admin_email="orgadmin@acme.com",
    )
    platform_user: Any = SimpleNamespace(id=uuid.uuid4(), role="platform_admin", tenant_id=None)
    create = AsyncMock(return_value=provisioned)
    audit = AsyncMock()
    monkeypatch.setattr("app.api.admin.create_tenant_with_org_admin", create)
    monkeypatch.setattr("app.api.admin.write_admin_audit", audit)

    result = await admin_api.create_company(
        admin_api.CompanyCreateRequest(
            name="Acme",
            tier=OrganizationPlanId.MAX,
            phone="+84 912 345 678",
            admin_email="orgadmin@acme.com",
            admin_password="temp-password",
            admin_display_name="Org Admin",
        ),
        current_user=platform_user,
    )

    assert result.org_admin_email == "orgadmin@acme.com"
    assert result.must_change_password is True
    assert result.company.id == tenant_id
    assert result.company.user_count == 1
    assert result.company.tier is OrganizationPlanId.MAX
    assert result.company.phone == PHONE
    create.assert_awaited_once_with(
        tier=OrganizationPlanId.MAX,
        name="Acme",
        phone=PHONE,
        admin_email="orgadmin@acme.com",
        admin_password="temp-password",
        admin_display_name="Org Admin",
    )
    assert audit.await_args is not None
    assert audit.await_args.kwargs["changes"]["tier"] == {"before": None, "after": "max"}
    assert audit.await_args.kwargs["changes"]["phone"] == {"before": None, "after": PHONE}


@pytest.mark.parametrize("fields", [{}, {"tier": "enterprise"}, {"tier": None}, {"tier": ""}])
def test_company_create_request_requires_a_known_tier(fields):
    with pytest.raises(ValidationError) as exc:
        _ = admin_api.CompanyCreateRequest.model_validate(
            {
                "name": "Acme",
                "phone": PHONE,
                "admin_email": "orgadmin@acme.com",
                "admin_password": "temp-password",
                **fields,
            }
        )
    assert [error["loc"] for error in exc.value.errors()] == [("tier",)]


@pytest.mark.parametrize("fields", [{}, {"phone": None}, {"phone": "+84123"}, {"phone": "0912345678"}])
def test_company_create_request_requires_a_valid_phone(fields):
    with pytest.raises(ValidationError) as exc:
        _ = admin_api.CompanyCreateRequest.model_validate(
            {
                "name": "Acme",
                "tier": "pro",
                "admin_email": "orgadmin@acme.com",
                "admin_password": "temp-password",
                **fields,
            }
        )
    assert [error["loc"] for error in exc.value.errors()] == [("phone",)]


@pytest.mark.asyncio
async def test_create_company_rejects_claimed_admin_domain(monkeypatch):
    from app.services.org_membership import DomainClaimedError

    monkeypatch.setattr(
        "app.api.admin.create_tenant_with_org_admin",
        AsyncMock(side_effect=DomainClaimedError("Email domain is already claimed")),
    )
    platform_user: Any = SimpleNamespace(id=uuid.uuid4(), role="platform_admin")

    with pytest.raises(HTTPException) as exc:
        await admin_api.create_company(
            admin_api.CompanyCreateRequest(
                name="Marathon",
                tier=OrganizationPlanId.PRO,
                phone=PHONE,
                admin_email="techadmin@marathon.vn",
                admin_password="temp-password",
            ),
            current_user=platform_user,
        )
    assert exc.value.status_code == 409
    assert "domain" in str(exc.value.detail).lower()


@pytest.mark.asyncio
async def test_create_company_rejects_existing_admin_email(monkeypatch):
    from app.services.tenant_provisioning import AdminEmailTakenError

    monkeypatch.setattr(
        "app.api.admin.create_tenant_with_org_admin",
        AsyncMock(side_effect=AdminEmailTakenError("taken@example.com")),
    )
    platform_user: Any = SimpleNamespace(id=uuid.uuid4(), role="platform_admin")

    with pytest.raises(HTTPException) as exc:
        await admin_api.create_company(
            admin_api.CompanyCreateRequest(
                name="Acme",
                tier=OrganizationPlanId.PRO,
                phone=PHONE,
                admin_email="taken@example.com",
                admin_password="temp-password",
            ),
            current_user=platform_user,
        )
    assert exc.value.status_code == 409


@pytest.mark.asyncio
async def test_ensure_platform_admin_creates_when_missing(monkeypatch, seed_lock):
    from app.services import platform_admin_seeder as seeder

    settings = SimpleNamespace(
        PLATFORM_ADMIN_EMAIL="platform@example.com",
        PLATFORM_ADMIN_PASSWORD="bootstrap-secret",
    )
    identity = SimpleNamespace(
        id=uuid.uuid4(),
        email="platform@example.com",
        is_platform_admin=True,
        is_active=True,
        email_verified=True,
        must_change_password=True,
    )
    user = SimpleNamespace(
        id=uuid.uuid4(),
        role="platform_admin",
        identity=identity,
        is_active=True,
        display_name="platform",
        avatar_url=None,
        tenant_id=None,
    )

    monkeypatch.setattr(seeder, "get_settings", lambda: settings)
    monkeypatch.setattr(seeder.user_dao, "genesis_platform_admin", AsyncMock(return_value=None))
    monkeypatch.setattr(seeder.user_dao, "first_by_role", AsyncMock(return_value=None))
    monkeypatch.setattr(seeder.identity_dao, "get_by_email", AsyncMock(return_value=None))
    monkeypatch.setattr(seeder, "hash_password_async", AsyncMock(return_value="hashed"))
    create_identity = AsyncMock(return_value=identity)
    monkeypatch.setattr(seeder.identity_dao, "create_identity", create_identity)
    monkeypatch.setattr(seeder.user_dao, "get_by_identity_id", AsyncMock(return_value=[]))
    create_user = AsyncMock(return_value=user)
    monkeypatch.setattr(seeder.user_dao, "create", create_user)
    monkeypatch.setattr(seeder.participant_dao, "create_for_user", AsyncMock())
    maraclaw = _patch_maraclaw(monkeypatch, seeder)

    with patch.object(seeder, "connection_ctx") as ctx:
        ctx.return_value.__aenter__ = AsyncMock(return_value=None)
        ctx.return_value.__aexit__ = AsyncMock(return_value=None)
        result = await seeder.ensure_platform_admin()

    assert result is user
    seed_lock.assert_awaited_once()
    assert create_identity.await_args is not None
    kwargs = create_identity.await_args.kwargs
    assert kwargs["email"] == "platform@example.com"
    assert kwargs["is_platform_admin"] is True
    assert kwargs["must_change_password"] is True
    assert create_user.await_args is not None
    create_user_kwargs = create_user.await_args.kwargs["obj_in"]
    assert create_user_kwargs["tenant_id"] == maraclaw.id
    assert create_user_kwargs["role"] == "platform_admin"
    assert create_user_kwargs["is_genesis"] is True


@pytest.mark.asyncio
async def test_ensure_platform_admin_fails_without_env_when_missing(monkeypatch):
    from app.services import platform_admin_seeder as seeder

    settings = SimpleNamespace(PLATFORM_ADMIN_EMAIL="", PLATFORM_ADMIN_PASSWORD="")
    monkeypatch.setattr(seeder, "get_settings", lambda: settings)
    monkeypatch.setattr(seeder.user_dao, "genesis_platform_admin", AsyncMock(return_value=None))
    monkeypatch.setattr(seeder.user_dao, "first_by_role", AsyncMock(return_value=None))

    with pytest.raises(seeder.PlatformAdminSeedError, match="not found in the database"):
        await seeder.ensure_platform_admin()


@pytest.mark.asyncio
async def test_ensure_platform_admin_existing_email_requires_password(monkeypatch):
    from app.services import platform_admin_seeder as seeder

    settings = SimpleNamespace(
        PLATFORM_ADMIN_EMAIL="platform@example.com",
        PLATFORM_ADMIN_PASSWORD="bootstrap-secret",
    )
    identity = _identity_record(
        email="platform@example.com",
        password="other-password",
        is_platform_admin=False,
        must_change_password=False,
    )
    monkeypatch.setattr(seeder, "get_settings", lambda: settings)
    monkeypatch.setattr(seeder.user_dao, "genesis_platform_admin", AsyncMock(return_value=None))
    monkeypatch.setattr(seeder.user_dao, "first_by_role", AsyncMock(return_value=None))
    monkeypatch.setattr(seeder.identity_dao, "get_by_email", AsyncMock(return_value=identity))

    with patch.object(seeder, "connection_ctx") as ctx:
        ctx.return_value.__aenter__ = AsyncMock(return_value=None)
        ctx.return_value.__aexit__ = AsyncMock(return_value=None)
        with pytest.raises(seeder.PlatformAdminSeedError) as exc:
            await seeder.ensure_platform_admin()
    assert "does not match" in str(exc.value)


@pytest.mark.asyncio
async def test_ensure_platform_admin_elevates_when_password_matches(monkeypatch):
    from app.services import platform_admin_seeder as seeder

    settings = SimpleNamespace(
        PLATFORM_ADMIN_EMAIL="platform@example.com",
        PLATFORM_ADMIN_PASSWORD="bootstrap-secret",
    )
    identity = _identity_record(
        email="platform@example.com",
        password="bootstrap-secret",
        is_platform_admin=False,
        must_change_password=False,
    )
    user = _user_record(identity, role="member", tenant_id=None)
    updates = []

    async def fake_identity_update(*, db_obj, obj_in):
        updates.append(obj_in)
        for k, v in obj_in.items():
            setattr(db_obj, k, v)
        return db_obj

    async def fake_user_update(*, db_obj, obj_in):
        for k, v in obj_in.items():
            setattr(db_obj, k, v)
        return db_obj

    monkeypatch.setattr(seeder, "get_settings", lambda: settings)
    monkeypatch.setattr(seeder.user_dao, "genesis_platform_admin", AsyncMock(return_value=None))
    monkeypatch.setattr(seeder.user_dao, "first_by_role", AsyncMock(return_value=None))
    monkeypatch.setattr(seeder.identity_dao, "get_by_email", AsyncMock(return_value=identity))
    monkeypatch.setattr(seeder.identity_dao, "update", fake_identity_update)
    monkeypatch.setattr(seeder.user_dao, "get_by_identity_id", AsyncMock(return_value=[user]))
    monkeypatch.setattr(seeder.user_dao, "update", fake_user_update)
    create_identity = AsyncMock()
    monkeypatch.setattr(seeder.identity_dao, "create_identity", create_identity)
    _patch_maraclaw(monkeypatch, seeder)

    with patch.object(seeder, "connection_ctx") as ctx:
        ctx.return_value.__aenter__ = AsyncMock(return_value=None)
        ctx.return_value.__aexit__ = AsyncMock(return_value=None)
        result = await seeder.ensure_platform_admin()

    assert result.role == "platform_admin"
    assert updates
    assert updates[0]["is_platform_admin"] is True
    assert updates[0]["must_change_password"] is True
    create_identity.assert_not_awaited()


@pytest.mark.asyncio
async def test_login_identifier_lookup_is_email_case_insensitive():
    import inspect

    from app.dao.identity_dao import IdentityDAO

    source = inspect.getsource(IdentityDAO.get_by_login_identifier)
    assert "lower(email)" in source


@pytest.mark.asyncio
async def test_ensure_platform_admin_skips_when_admin_exists(monkeypatch):
    from app.services import platform_admin_seeder as seeder

    settings = SimpleNamespace(PLATFORM_ADMIN_EMAIL="x@y.com", PLATFORM_ADMIN_PASSWORD="secret")
    identity = _identity_record()
    admin = _user_record(identity)
    warned = []
    monkeypatch.setattr(seeder, "get_settings", lambda: settings)
    monkeypatch.setattr(seeder.user_dao, "genesis_platform_admin", AsyncMock(return_value=admin))
    monkeypatch.setattr(seeder.user_dao, "get_with_identity", AsyncMock(return_value=admin))
    get_by_email = AsyncMock()
    monkeypatch.setattr(seeder.identity_dao, "get_by_email", get_by_email)
    monkeypatch.setattr(seeder.user_dao, "get_by_identity_id", AsyncMock(return_value=[admin]))

    async def fake_update(*, db_obj, obj_in):
        for k, v in obj_in.items():
            setattr(db_obj, k, v)
        return db_obj

    monkeypatch.setattr(seeder.user_dao, "update", fake_update)
    monkeypatch.setattr(seeder.logger, "warning", lambda *args, **kwargs: warned.append(args))
    _patch_maraclaw(monkeypatch, seeder)

    result = await seeder.ensure_platform_admin()
    assert result is admin
    assert result.tenant_id == _MARACLAW_ID
    get_by_email.assert_not_awaited()
    assert warned
    assert "does not match genesis platform admin" in warned[0][0]
    assert str(admin.id) in str(warned)
    assert [address for address in ("x@y.com", str(identity.email)) if address in str(warned)] == []


@pytest.mark.asyncio
async def test_ensure_platform_admin_adopts_the_genesis_a_peer_committed_while_it_queued_for_the_lock(
    monkeypatch, seed_lock
):
    from app.services import platform_admin_seeder as seeder

    # Given no genesis before the seed lock and the peer's committed one once the lock is held.
    settings = SimpleNamespace(PLATFORM_ADMIN_EMAIL="admin@example.com", PLATFORM_ADMIN_PASSWORD="bootstrap-secret")
    admin = _user_record(_identity_record())
    order = []
    seed_lock.side_effect = lambda _db: order.append("lock")

    async def genesis_platform_admin():
        order.append("read")
        return admin if "lock" in order else None

    monkeypatch.setattr(seeder, "get_settings", lambda: settings)
    monkeypatch.setattr(seeder.user_dao, "genesis_platform_admin", genesis_platform_admin)
    monkeypatch.setattr(seeder.user_dao, "get_with_identity", AsyncMock(return_value=admin))
    monkeypatch.setattr(seeder.user_dao, "get_by_identity_id", AsyncMock(return_value=[admin]))
    monkeypatch.setattr(seeder.user_dao, "update", AsyncMock(return_value=admin))
    create_identity = AsyncMock()
    monkeypatch.setattr(seeder.identity_dao, "create_identity", create_identity)
    _patch_maraclaw(monkeypatch, seeder)

    # When the replica seeds.
    with patch.object(seeder, "connection_ctx") as ctx:
        ctx.return_value.__aenter__ = AsyncMock(return_value=None)
        ctx.return_value.__aexit__ = AsyncMock(return_value=None)
        result = await seeder.ensure_platform_admin()

    # Then it read before and again after taking the lock, and created nothing.
    assert result is admin
    assert order == ["read", "lock", "read"]
    create_identity.assert_not_awaited()


@pytest.mark.asyncio
async def test_ensure_platform_admin_uses_db_credentials_without_env(monkeypatch):
    from app.services import platform_admin_seeder as seeder

    settings = SimpleNamespace(PLATFORM_ADMIN_EMAIL="", PLATFORM_ADMIN_PASSWORD="")
    identity = _identity_record()
    admin = _user_record(identity)
    monkeypatch.setattr(seeder, "get_settings", lambda: settings)
    monkeypatch.setattr(seeder.user_dao, "genesis_platform_admin", AsyncMock(return_value=admin))
    monkeypatch.setattr(seeder.user_dao, "get_with_identity", AsyncMock(return_value=admin))
    monkeypatch.setattr(seeder.user_dao, "get_by_identity_id", AsyncMock(return_value=[admin]))

    async def fake_update(*, db_obj, obj_in):
        for k, v in obj_in.items():
            setattr(db_obj, k, v)
        return db_obj

    monkeypatch.setattr(seeder.user_dao, "update", fake_update)
    _patch_maraclaw(monkeypatch, seeder)

    result = await seeder.ensure_platform_admin()
    assert result is admin
    assert result.tenant_id == _MARACLAW_ID


@pytest.mark.asyncio
async def test_ensure_platform_admin_fails_when_db_lacks_credentials_and_env_missing(monkeypatch):
    from app.services import platform_admin_seeder as seeder

    settings = SimpleNamespace(PLATFORM_ADMIN_EMAIL="", PLATFORM_ADMIN_PASSWORD="")
    identity = _identity_record()
    identity.password_hash = None
    admin = _user_record(identity)
    monkeypatch.setattr(seeder, "get_settings", lambda: settings)
    monkeypatch.setattr(seeder.user_dao, "genesis_platform_admin", AsyncMock(return_value=admin))
    monkeypatch.setattr(seeder.user_dao, "get_with_identity", AsyncMock(return_value=admin))

    with pytest.raises(seeder.PlatformAdminSeedError, match="not found in the database"):
        await seeder.ensure_platform_admin()


@pytest.mark.asyncio
async def test_ensure_platform_admin_repairs_missing_password_from_env(monkeypatch):
    from app.services import platform_admin_seeder as seeder

    settings = SimpleNamespace(
        PLATFORM_ADMIN_EMAIL="platform@example.com",
        PLATFORM_ADMIN_PASSWORD="bootstrap-secret",
    )
    identity = _identity_record(email="platform@example.com", password="bootstrap-secret")
    identity.password_hash = None
    admin = _user_record(identity)
    updates = []

    async def fake_identity_update(*, db_obj, obj_in):
        updates.append(obj_in)
        for k, v in obj_in.items():
            setattr(db_obj, k, v)
        return db_obj

    monkeypatch.setattr(seeder, "get_settings", lambda: settings)
    monkeypatch.setattr(seeder.user_dao, "genesis_platform_admin", AsyncMock(return_value=admin))
    monkeypatch.setattr(seeder.user_dao, "get_with_identity", AsyncMock(return_value=admin))
    monkeypatch.setattr(seeder, "hash_password_async", AsyncMock(return_value="hashed"))
    monkeypatch.setattr(seeder.identity_dao, "update", fake_identity_update)
    monkeypatch.setattr(seeder.user_dao, "get_by_identity_id", AsyncMock(return_value=[admin]))
    monkeypatch.setattr(seeder.user_dao, "update", AsyncMock(return_value=admin))
    _patch_maraclaw(monkeypatch, seeder)

    with patch.object(seeder, "connection_ctx") as ctx:
        ctx.return_value.__aenter__ = AsyncMock(return_value=None)
        ctx.return_value.__aexit__ = AsyncMock(return_value=None)
        result = await seeder.ensure_platform_admin()

    assert result.role == "platform_admin"
    assert updates[0]["password_hash"] == "hashed"
    assert updates[0]["must_change_password"] is True


@pytest.mark.asyncio
async def test_repair_genesis_from_env_rejects_taken_email_when_identity_missing(monkeypatch):
    from app.services import platform_admin_seeder as seeder
    from app.services.platform_admin_seeder import PlatformAdminSeedError

    genesis = _user_record(_identity_record())
    genesis.identity = None
    genesis.identity_id = None
    monkeypatch.setattr(seeder.user_dao, "get_with_identity", AsyncMock(return_value=genesis))
    monkeypatch.setattr(
        seeder.identity_dao, "get_by_email", AsyncMock(return_value=_identity_record(email="taken@x.com"))
    )
    monkeypatch.setattr(seeder, "hash_password_async", AsyncMock(return_value="hashed"))
    with pytest.raises(PlatformAdminSeedError, match="already belongs"):
        await seeder._repair_genesis_from_env(genesis, email="taken@x.com", password="secret1")


@pytest.mark.asyncio
async def test_repair_genesis_from_env_rejects_email_collision_on_empty_identity_email(monkeypatch):
    from app.services import platform_admin_seeder as seeder
    from app.services.platform_admin_seeder import PlatformAdminSeedError

    identity = _identity_record(email="")
    identity.email = ""
    genesis = _user_record(identity)
    other = _identity_record(email="platform@example.com")
    monkeypatch.setattr(seeder.user_dao, "get_with_identity", AsyncMock(return_value=genesis))
    monkeypatch.setattr(seeder.identity_dao, "get_by_email", AsyncMock(return_value=other))
    monkeypatch.setattr(seeder, "hash_password_async", AsyncMock(return_value="hashed"))
    with pytest.raises(PlatformAdminSeedError, match="already belongs"):
        await seeder._repair_genesis_from_env(genesis, email="platform@example.com", password="secret1")


@pytest.mark.asyncio
async def test_register_init_never_elevates_to_platform_admin(monkeypatch):
    captured = {}

    async def fake_find_or_create_identity(**kwargs):
        captured["identity_kwargs"] = kwargs
        return SimpleNamespace(
            id=uuid.uuid4(),
            email=kwargs["email"],
            email_verified=True,
            is_platform_admin=False,
            must_change_password=False,
        )

    async def fake_create_user(**kwargs):
        captured["user_kwargs"] = kwargs
        identity = kwargs["identity"]
        return SimpleNamespace(
            id=uuid.uuid4(),
            identity_id=identity.id,
            identity=identity,
            tenant_id=None,
            role=kwargs["role"],
            email=identity.email,
            display_name=kwargs["display_name"],
            is_active=True,
            is_platform_admin=False,
            must_change_password=False,
            email_verified=True,
            created_at=_NOW,
            avatar_url=None,
            title=None,
            primary_mobile=None,
            registration_source="web",
        )

    monkeypatch.setattr("app.dao.identity_dao.get_by_email", AsyncMock(return_value=None))
    monkeypatch.setattr("app.dao.user_dao.get_by_identity_id", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        "app.services.domain_admission_auto.stage_verified_domain_admission", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        "app.services.org_membership.place_new_registration",
        AsyncMock(return_value=SimpleNamespace(tenant_id=None, suggested=None, needs_org_confirm=False)),
    )
    monkeypatch.setattr(
        "app.services.system_email_service.resolve_email_config_async",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(auth_api, "hash_password_async", AsyncMock(return_value="hashed"))
    monkeypatch.setattr(auth_api, "create_access_token", AsyncMock(return_value="token"))
    monkeypatch.setattr(auth_api, "_send_verification_email_task", AsyncMock())

    with (
        patch("app.api.auth.connection_ctx") as ctx,
        patch(
            "app.services.registration_service.registration_service.find_or_create_identity",
            fake_find_or_create_identity,
        ),
        patch("app.services.registration_service.registration_service.create_user_with_identity", fake_create_user),
    ):
        ctx.return_value.__aenter__ = AsyncMock(return_value=None)
        ctx.return_value.__aexit__ = AsyncMock(return_value=None)

        data: Any = SimpleNamespace(
            email="new@example.com",
            password="password123",
            display_name="New User",
            target_tenant_id=None,
            invitation_code=None,
        )
        result = await auth_api.register_init(data, AsyncMock(), _dummy_request())

    assert captured["identity_kwargs"]["is_platform_admin"] is False
    assert captured["user_kwargs"]["role"] == "member"
    assert result.user.role == "member"


@pytest.mark.asyncio
async def test_raise_if_password_change_required_blocks_tenant_ops():
    identity = _identity_record(must_change_password=True)
    user = _user_record(identity)
    with pytest.raises(HTTPException) as exc:
        security_mod.raise_if_password_change_required(user)
    assert exc.value.status_code == 403


class _SeededAccounts:
    """Rows written by the default-organization seed and read back by the real auth stack."""

    def __init__(self) -> None:
        self.tenant: Any = SimpleNamespace(
            id=uuid.uuid4(),
            name="KABERs",
            slug="kabers",
            is_active=True,
            default_message_limit=50,
            default_message_period="permanent",
            default_max_agents=2,
            default_agent_ttl_hours=0,
        )
        self.identity: IdentityRecord | None = None
        self.user: UserRecord | None = None
        self.generation = 7
        self.identities_created = 0
        self.participants = AsyncMock()
        self.domain_claims = AsyncMock()

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        identities, users = security_mod.identity_dao, security_mod.user_dao
        monkeypatch.setattr(tenant_provisioning.tenant_dao, "get", AsyncMock(return_value=self.tenant))
        monkeypatch.setattr(tenant_provisioning.participant_dao, "create_for_user", self.participants)
        monkeypatch.setattr("app.services.org_membership.add_email_domain", self.domain_claims)
        monkeypatch.setattr("app.services.registration_service.registration_service.bind_org_member", AsyncMock())
        monkeypatch.setattr(identities, "get_by_email", AsyncMock(return_value=None))
        monkeypatch.setattr(identities, "create_identity", self.create_identity)
        monkeypatch.setattr(identities, "get_by_login_identifier", self.find_identity)
        monkeypatch.setattr(identities, "get", self.get_identity)
        monkeypatch.setattr(identities, "update", self.update_identity)
        monkeypatch.setattr(identities, "get_auth_generation", self.get_generation)
        monkeypatch.setattr(identities, "bump_auth_generation", self.bump_generation)
        monkeypatch.setattr(users, "create", self.create_user)
        monkeypatch.setattr(users, "genesis_org_admin_for_tenant", self.genesis_org_admin)
        monkeypatch.setattr(users, "get", self.get_user)
        monkeypatch.setattr(users, "get_with_identity", self.get_user)
        monkeypatch.setattr(users, "get_by_identity_id", self.users_for_identity)
        pin_membership_generation(monkeypatch)

    async def create_identity(self, **fields: Any) -> IdentityRecord:
        self.identities_created += 1
        self.identity = IdentityRecord(
            id=uuid.uuid4(),
            email=fields["email"],
            phone=None,
            password_hash=fields["password_hash"],
            is_active=True,
            email_verified=fields["email_verified"],
            is_platform_admin=fields["is_platform_admin"],
            must_change_password=fields["must_change_password"],
            created_at=_NOW,
            updated_at=_NOW,
        )
        return self.identity

    async def create_user(self, *, obj_in: dict[str, Any]) -> UserRecord:
        self.user = replace(UserRecord(id=uuid.uuid4(), created_at=_NOW), **obj_in)
        return self.user

    async def find_identity(self, login_identifier: str) -> IdentityRecord | None:
        found = self.identity
        return found if found is not None and found.email == login_identifier.lower() else None

    async def get_identity(self, identity_id: uuid.UUID) -> IdentityRecord | None:
        return self.identity if self.identity is not None and self.identity.id == identity_id else None

    async def update_identity(self, *, db_obj: IdentityRecord, obj_in: dict[str, Any]) -> IdentityRecord:
        for key, value in obj_in.items():
            setattr(db_obj, key, value)
        return db_obj

    async def get_generation(self, identity_id: uuid.UUID) -> int | None:
        return self.generation if self.identity is not None and self.identity.id == identity_id else None

    async def bump_generation(self, identity_id: uuid.UUID) -> int:
        self.generation += 1
        return self.generation

    async def genesis_org_admin(self, tenant_id: uuid.UUID) -> UserRecord | None:
        return self.user if self.user is not None and self.user.tenant_id == tenant_id else None

    async def get_user(self, user_id: uuid.UUID, **_: Any) -> UserRecord | None:
        return self.user if self.user is not None and self.user.id == user_id else None

    async def users_for_identity(self, identity_id: uuid.UUID, **_: Any) -> list[UserRecord]:
        return [self.user] if self.user is not None and self.user.identity_id == identity_id else []


def _default_admin_env(email: str, password: str) -> Any:
    return SimpleNamespace(KABERS_ORG_ADMIN_EMAIL=email, KABERS_ORG_ADMIN_PASSWORD=password)


async def _seed_default_org_admin(monkeypatch: pytest.MonkeyPatch) -> _SeededAccounts:
    accounts = _SeededAccounts()
    accounts.install(monkeypatch)
    pool = CountingPool()
    monkeypatch.setattr(session, "get_pool", lambda: pool)
    monkeypatch.setattr(tenant_provisioning, "require_account_slot", AsyncMock())
    monkeypatch.setattr(org_seeder, "get_settings", lambda: _default_admin_env("Owner@Example.com", "initial-secret"))
    await org_seeder._ensure_default_org_admin(accounts.tenant)
    return accounts


def _auth_app() -> FastAPI:
    app = FastAPI()
    app.include_router(auth_api.router, prefix="/api")

    @app.get("/api/protected")
    async def protected(user: Annotated[UserRecord, Depends(get_current_user)]) -> dict[str, str]:
        return {"user_id": str(user.id)}

    return app


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
async def test_seeded_default_org_admin_is_a_forced_change_genesis_org_admin(monkeypatch):
    accounts = await _seed_default_org_admin(monkeypatch)

    assert accounts.identity is not None
    assert accounts.user is not None
    assert accounts.identity.email == "owner@example.com"
    assert accounts.identity.must_change_password is True
    assert accounts.identity.is_platform_admin is False
    assert verify_password("initial-secret", accounts.identity.password_hash or "")
    assert (accounts.user.role, accounts.user.is_genesis, accounts.user.tenant_id) == (
        UserRole.ORG_ADMIN,
        True,
        accounts.tenant.id,
    )
    accounts.participants.assert_awaited_once()
    accounts.domain_claims.assert_not_awaited()


@pytest.mark.asyncio
async def test_seeded_default_org_admin_must_replace_initial_password_before_privileged_access(monkeypatch):
    # Given the default organization's genesis admin seeded from the environment.
    accounts = await _seed_default_org_admin(monkeypatch)
    monkeypatch.setattr(auth_api, "_pending_org_fields", AsyncMock(return_value=(False, None)))

    async with AsyncClient(transport=ASGITransport(app=_auth_app()), base_url="http://test") as client:
        # When the admin signs in with the initial password.
        login = await client.post(
            "/api/auth/login", json={"login_identifier": "owner@example.com", "password": "initial-secret"}
        )
        # Then login succeeds but flags the forced change and issues a generation-bound token.
        assert login.status_code == 200
        initial = login.json()
        assert initial["must_change_password"] is True
        assert initial["user"]["must_change_password"] is True
        assert (initial["user"]["role"], initial["user"]["is_genesis"]) == ("org_admin", True)
        assert initial["user"]["tenant_id"] == str(accounts.tenant.id)
        assert decode_access_token(initial["access_token"])["gen"] == 7

        # And privileged access stays blocked until the password changes.
        blocked = await client.get("/api/protected", headers=_bearer(initial["access_token"]))
        assert blocked.status_code == 403
        assert blocked.json()["detail"]["must_change_password"] is True

        # When the admin replaces the initial password with the bootstrap token.
        changed = await client.put(
            "/api/auth/me/password",
            headers=_bearer(initial["access_token"]),
            json={"old_password": "initial-secret", "new_password": "replacement-secret"},
        )
        # Then the flag clears and the generation moves to a replacement token.
        assert changed.status_code == 200
        replaced = changed.json()
        assert replaced["ok"] is True
        assert replaced["must_change_password"] is False
        assert decode_access_token(replaced["access_token"])["gen"] == 8
        assert accounts.identity is not None
        assert accounts.identity.must_change_password is False

        # And only the replacement token reaches privileged routes.
        allowed = await client.get("/api/protected", headers=_bearer(replaced["access_token"]))
        assert allowed.status_code == 200
        assert accounts.user is not None
        assert allowed.json() == {"user_id": str(accounts.user.id)}
        revoked = await client.get("/api/protected", headers=_bearer(initial["access_token"]))
        assert revoked.status_code == 401

        # And the initial password no longer signs in while the new one does without a forced change.
        stale = await client.post(
            "/api/auth/login", json={"login_identifier": "owner@example.com", "password": "initial-secret"}
        )
        assert stale.status_code == 401
        relogin = await client.post(
            "/api/auth/login", json={"login_identifier": "owner@example.com", "password": "replacement-secret"}
        )
        assert relogin.status_code == 200
        assert relogin.json()["must_change_password"] is False


@pytest.mark.asyncio
async def test_restart_leaves_established_default_org_admin_credentials_unchanged(monkeypatch):
    accounts = await _seed_default_org_admin(monkeypatch)
    assert accounts.identity is not None
    identity, password_hash = accounts.identity, accounts.identity.password_hash
    monkeypatch.setattr(org_seeder, "get_settings", lambda: _default_admin_env("rotated@example.com", "rotated-secret"))

    await org_seeder._ensure_default_org_admin(accounts.tenant)

    assert accounts.identities_created == 1
    assert accounts.identity is identity
    assert (identity.email, identity.password_hash, identity.must_change_password) == (
        "owner@example.com",
        password_hash,
        True,
    )
