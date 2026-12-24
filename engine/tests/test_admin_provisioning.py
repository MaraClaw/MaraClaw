"""Genesis-only rules for creating additional platform and org admins."""

from __future__ import annotations

import uuid
from dataclasses import replace
from typing import TypedDict
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from tests.membership_generation_fixtures import recording_user_writes

from app.api import admin as admin_api, tenants as tenants_api, users as users_api
from app.core.domain.agents import AgentStatus
from app.core.domain.users import UserRole
from app.records.agent import AgentRecord
from app.records.identity import IdentityRecord
from app.records.organization_plan import OrganizationPlanId
from app.records.tenant import TenantRecord
from app.records.user import UserRecord
from app.services import admin_provisioning as provisioning
from app.services.tenant_provisioning import AdminEmailTakenError


def _user(
    *,
    role: str,
    user_id: uuid.UUID | None = None,
    tenant_id: uuid.UUID | None = None,
    identity: IdentityRecord | None = None,
    is_active: bool = True,
    email: str | None = None,
    is_genesis: bool = False,
) -> UserRecord:
    if email is not None:
        identity = IdentityRecord(id=uuid.uuid4(), email=email)
    return UserRecord(
        id=user_id or uuid.uuid4(),
        identity_id=identity.id if identity else None,
        role=UserRole(role),
        tenant_id=tenant_id,
        identity=identity,
        display_name="Admin",
        is_active=is_active,
        is_genesis=is_genesis,
    )


@pytest.mark.asyncio
async def test_is_genesis_platform_admin_uses_persisted_flag():
    genesis_id = uuid.uuid4()
    assert (
        await provisioning.is_genesis_platform_admin(_user(role="platform_admin", user_id=genesis_id, is_genesis=True))
        is True
    )
    assert await provisioning.is_genesis_platform_admin(_user(role="platform_admin")) is False
    assert await provisioning.is_genesis_platform_admin(_user(role="org_admin", is_genesis=True)) is False


@pytest.mark.asyncio
async def test_is_genesis_org_admin_uses_persisted_flag():
    tenant_id = uuid.uuid4()
    genesis_id = uuid.uuid4()
    assert (
        await provisioning.is_genesis_org_admin(
            _user(role="org_admin", user_id=genesis_id, tenant_id=tenant_id, is_genesis=True)
        )
        is True
    )
    assert await provisioning.is_genesis_org_admin(_user(role="org_admin", tenant_id=tenant_id)) is False
    assert await provisioning.is_genesis_org_admin(_user(role="org_admin", tenant_id=None, is_genesis=True)) is False


@pytest.mark.asyncio
async def test_create_platform_admin_rejects_non_genesis(monkeypatch):
    monkeypatch.setattr(admin_api, "is_genesis_platform_admin", AsyncMock(return_value=False))
    with pytest.raises(HTTPException) as exc:
        await admin_api.create_platform_admin(
            admin_api.PlatformAdminCreateRequest(admin_email="pa@example.com", admin_password="temp-password"),
            current_user=_user(role="platform_admin"),
        )
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_create_platform_admin_provisions(monkeypatch):
    new_id = uuid.uuid4()
    monkeypatch.setattr(admin_api, "is_genesis_platform_admin", AsyncMock(return_value=True))
    monkeypatch.setattr(
        admin_api,
        "create_additional_platform_admin",
        AsyncMock(
            return_value=provisioning.ProvisionedAdmin(
                user=_user(role="platform_admin", user_id=new_id), admin_email="pa@example.com"
            )
        ),
    )
    result = await admin_api.create_platform_admin(
        admin_api.PlatformAdminCreateRequest(admin_email="pa@example.com", admin_password="temp-password"),
        current_user=_user(role="platform_admin"),
    )
    assert result.user_id == new_id
    assert result.must_change_password is True
    assert result.admin_email == "pa@example.com"


@pytest.mark.asyncio
async def test_create_org_admin_rejects_non_genesis(monkeypatch):
    monkeypatch.setattr(users_api, "is_genesis_org_admin", AsyncMock(return_value=False))
    with pytest.raises(HTTPException) as exc:
        await users_api.create_org_admin(
            users_api.OrgAdminCreateRequest(admin_email="oa@example.com", admin_password="temp-password"),
            current_user=_user(role="org_admin", tenant_id=uuid.uuid4()),
        )
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_create_org_admin_provisions(monkeypatch):
    tenant_id = uuid.uuid4()
    new_id = uuid.uuid4()
    monkeypatch.setattr(users_api, "is_genesis_org_admin", AsyncMock(return_value=True))
    monkeypatch.setattr(
        users_api,
        "create_additional_org_admin",
        AsyncMock(
            return_value=provisioning.ProvisionedAdmin(
                user=_user(role="org_admin", user_id=new_id, tenant_id=tenant_id),
                admin_email="oa@example.com",
            )
        ),
    )
    result = await users_api.create_org_admin(
        users_api.OrgAdminCreateRequest(admin_email="oa@example.com", admin_password="temp-password"),
        current_user=_user(role="org_admin", tenant_id=tenant_id),
    )
    assert result.user_id == new_id
    assert result.tenant_id == tenant_id
    assert result.must_change_password is True


@pytest.mark.asyncio
async def test_update_role_blocks_non_genesis_from_minting_org_admin():
    tenant_id = uuid.uuid4()
    target = _user(role="member", tenant_id=tenant_id)
    with pytest.raises(provisioning.AdminGuardError) as exc:
        await provisioning.apply_user_role_change(
            actor=_user(role="org_admin", tenant_id=tenant_id),
            target=target,
            new_role=UserRole.ORG_ADMIN,
        )
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_update_role_blocks_platform_admin_from_minting_org_admin():
    tenant_id = uuid.uuid4()
    target = _user(role="member", tenant_id=tenant_id)
    with pytest.raises(provisioning.AdminGuardError) as exc:
        await provisioning.apply_user_role_change(
            actor=_user(role="platform_admin", is_genesis=True),
            target=target,
            new_role=UserRole.ORG_ADMIN,
        )
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_update_role_genesis_org_admin_can_promote(monkeypatch):
    tenant_id = uuid.uuid4()
    target = _user(role="member", tenant_id=tenant_id)
    promoted = _user(role="org_admin", tenant_id=tenant_id)
    monkeypatch.setattr(provisioning.user_dao, "update", AsyncMock(return_value=promoted))
    monkeypatch.setattr(provisioning, "write_admin_audit", AsyncMock())
    with patch.object(
        provisioning,
        "connection_ctx",
        return_value=MagicMock(__aenter__=AsyncMock(return_value=None), __aexit__=AsyncMock(return_value=None)),
    ):
        result = await provisioning.apply_user_role_change(
            actor=_user(role="org_admin", tenant_id=tenant_id, is_genesis=True),
            target=target,
            new_role=UserRole.ORG_ADMIN,
        )
    assert result.role == "org_admin"


@pytest.mark.asyncio
async def test_assign_user_rejects_org_admin_role():
    with pytest.raises(HTTPException) as exc:
        await tenants_api.assign_user_to_tenant(
            uuid.uuid4(),
            uuid.uuid4(),
            role="org_admin",
            current_user=_user(role="platform_admin"),
        )
    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_create_additional_platform_admin_write_kwargs(monkeypatch):
    identity = IdentityRecord(id=uuid.uuid4())
    user = _user(role="platform_admin")
    create_identity = AsyncMock(return_value=identity)
    create_user = AsyncMock(return_value=user)
    monkeypatch.setattr(provisioning.identity_dao, "get_by_email", AsyncMock(return_value=None))
    monkeypatch.setattr(provisioning, "hash_password_async", AsyncMock(return_value="hashed"))
    monkeypatch.setattr(provisioning.identity_dao, "create_identity", create_identity)
    monkeypatch.setattr(provisioning.user_dao, "create", create_user)
    monkeypatch.setattr(provisioning.participant_dao, "create_for_user", AsyncMock())

    with patch.object(
        provisioning,
        "connection_ctx",
        return_value=MagicMock(__aenter__=AsyncMock(return_value=None), __aexit__=AsyncMock(return_value=None)),
    ):
        result = await provisioning.create_additional_platform_admin(
            admin_email="PA@Example.com",
            admin_password="temp-password",
            admin_display_name="Second PA",
        )

    assert result.admin_email == "pa@example.com"
    assert create_identity.await_args is not None
    assert create_user.await_args is not None
    assert create_identity.await_args.kwargs["is_platform_admin"] is True
    assert create_identity.await_args.kwargs["must_change_password"] is True
    assert create_user.await_args.kwargs["obj_in"]["role"] == "platform_admin"
    assert create_user.await_args.kwargs["obj_in"]["tenant_id"] is None
    assert create_user.await_args.kwargs["obj_in"]["is_genesis"] is False


@pytest.mark.asyncio
async def test_create_additional_org_admin_rejects_taken_email(monkeypatch):
    monkeypatch.setattr(
        provisioning.identity_dao, "get_by_email", AsyncMock(return_value=IdentityRecord(id=uuid.uuid4()))
    )
    with pytest.raises(AdminEmailTakenError):
        await provisioning.create_additional_org_admin(
            tenant_id=uuid.uuid4(),
            admin_email="taken@example.com",
            admin_password="temp-password",
        )


@pytest.mark.asyncio
async def test_set_peer_admin_active_rejects_non_genesis_platform(monkeypatch):
    actor = _user(role="platform_admin")
    target = _user(role="platform_admin")
    monkeypatch.setattr(provisioning, "is_genesis_platform_admin", AsyncMock(return_value=False))
    with pytest.raises(provisioning.AdminActivationError) as exc:
        await provisioning.set_peer_admin_active(actor=actor, target=target, is_active=False)
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_set_peer_admin_active_rejects_self():
    user = _user(role="platform_admin")
    with pytest.raises(provisioning.AdminActivationError) as exc:
        await provisioning.set_peer_admin_active(actor=user, target=user, is_active=False)
    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_set_peer_admin_active_deactivates_other_platform_admin(monkeypatch):
    genesis = _user(role="platform_admin")
    target = _user(role="platform_admin", is_active=True)

    async def _is_genesis(user: UserRecord) -> bool:
        return user.id == genesis.id

    monkeypatch.setattr(provisioning, "is_genesis_platform_admin", _is_genesis)
    monkeypatch.setattr(
        provisioning.user_dao,
        "deactivate_unless_last_active",
        AsyncMock(return_value=replace(target, is_active=False)),
    )
    write_admin_audit = AsyncMock()
    monkeypatch.setattr(provisioning, "write_admin_audit", write_admin_audit)

    with patch.object(
        provisioning,
        "connection_ctx",
        return_value=MagicMock(__aenter__=AsyncMock(return_value=None), __aexit__=AsyncMock(return_value=None)),
    ):
        updated = await provisioning.set_peer_admin_active(actor=genesis, target=target, is_active=False)
    assert updated.is_active is False
    write_admin_audit.assert_awaited_once()
    assert write_admin_audit.await_args is not None
    assert write_admin_audit.await_args.kwargs["action"] == "user_deactivate"
    assert "is_active" in write_admin_audit.await_args.kwargs["changes"]


@pytest.mark.asyncio
async def test_set_peer_admin_active_rejects_genesis_org_target(monkeypatch):
    tenant_id = uuid.uuid4()
    genesis = _user(role="org_admin", tenant_id=tenant_id)
    target = _user(role="org_admin", tenant_id=tenant_id)

    async def _is_genesis(user: UserRecord) -> bool:
        return True

    monkeypatch.setattr(provisioning, "is_genesis_org_admin", _is_genesis)
    with pytest.raises(provisioning.AdminActivationError) as exc:
        await provisioning.set_peer_admin_active(actor=genesis, target=target, is_active=False)
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_write_admin_audit_persists_actor_and_changes(monkeypatch):
    from app.services import admin_audit

    class AuditPayload(TypedDict):
        actor_id: uuid.UUID
        actor_role: str
        actor_email: str | None
        action: str
        changes: dict[str, dict[str, bool]]
        ip_address: str | None

    writes: list[AuditPayload] = []

    def record_write(*, obj_in: AuditPayload) -> None:
        writes.append(obj_in)

    create = AsyncMock(side_effect=record_write)
    monkeypatch.setattr(admin_audit.admin_audit_log_dao, "create", create)
    actor = _user(role="platform_admin", email="genesis@example.com")
    target_id = uuid.uuid4()
    await admin_audit.write_admin_audit(
        actor=actor,
        action="user_deactivate",
        target_type="user",
        target_id=target_id,
        changes={"is_active": admin_audit.field_change(True, False)},
        ip_address="127.0.0.1",
    )
    assert create.await_args is not None
    payload = writes[-1]
    assert payload["actor_id"] == actor.id
    assert payload["actor_role"] == "platform_admin"
    assert payload["actor_email"] == "genesis@example.com"
    assert payload["action"] == "user_deactivate"
    assert payload["changes"]["is_active"] == {"before": True, "after": False}
    assert payload["ip_address"] == "127.0.0.1"


@pytest.mark.asyncio
async def test_apply_user_role_change_refuses_genesis_demotion():
    genesis = _user(role="platform_admin", is_genesis=True)
    with pytest.raises(provisioning.AdminGuardError) as exc:
        await provisioning.apply_user_role_change(
            actor=_user(role="platform_admin", is_genesis=True),
            target=genesis,
            new_role=UserRole.MEMBER,
        )
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_apply_user_role_change_refuses_last_active_demotion(monkeypatch):
    target = _user(role="platform_admin", is_active=True)
    monkeypatch.setattr(provisioning.user_dao, "count_active_by_role", AsyncMock(return_value=1))
    with pytest.raises(provisioning.AdminGuardError) as exc:
        await provisioning.apply_user_role_change(
            actor=_user(role="platform_admin", is_genesis=True),
            target=target,
            new_role=UserRole.MEMBER,
        )
    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_apply_user_assignment_refuses_genesis_and_clears_platform_flag(monkeypatch):
    tenant_id = uuid.uuid4()
    genesis = _user(role="platform_admin", is_genesis=True)
    with pytest.raises(provisioning.AdminGuardError) as exc:
        await provisioning.apply_user_assignment(
            actor=_user(role="platform_admin", is_genesis=True),
            target=genesis,
            tenant_id=tenant_id,
            role=UserRole.MEMBER,
        )
    assert exc.value.status_code == 403

    identity = IdentityRecord(id=uuid.uuid4(), is_platform_admin=True)
    peer = _user(role="platform_admin", identity=identity, is_active=True, tenant_id=tenant_id)
    monkeypatch.setattr(provisioning.user_dao, "get_with_identity", AsyncMock(return_value=peer))
    monkeypatch.setattr("app.core.acl_locks.lock_tenants", AsyncMock())
    monkeypatch.setattr("app.core.acl_locks.lock_user", AsyncMock())
    monkeypatch.setattr(provisioning.user_dao, "count_active_by_role", AsyncMock(return_value=2))
    update_identity = AsyncMock()
    monkeypatch.setattr(provisioning.identity_dao, "update", update_identity)

    class AssignmentUpdate(TypedDict):
        tenant_id: uuid.UUID
        role: UserRole
        is_genesis: bool

    def update_assignment(*, db_obj: UserRecord, obj_in: AssignmentUpdate) -> UserRecord:
        return replace(db_obj, **obj_in)

    monkeypatch.setattr(
        provisioning.user_dao,
        "update",
        AsyncMock(side_effect=update_assignment),
    )
    monkeypatch.setattr(provisioning, "write_admin_audit", AsyncMock())
    with patch.object(
        provisioning,
        "connection_ctx",
        return_value=MagicMock(__aenter__=AsyncMock(return_value=None), __aexit__=AsyncMock(return_value=None)),
    ):
        updated = await provisioning.apply_user_assignment(
            actor=_user(role="platform_admin", is_genesis=True),
            target=peer,
            tenant_id=tenant_id,
            role=UserRole.MEMBER,
        )
    assert updated.role == "member"
    update_identity.assert_awaited_once()
    assert update_identity.await_args is not None
    assert update_identity.await_args.kwargs["obj_in"]["is_platform_admin"] is False


def test_join_refuses_genesis_and_platform_admin_rewrite():
    with pytest.raises(provisioning.AdminGuardError) as exc:
        provisioning.assert_join_may_rewrite_membership(_user(role="platform_admin", is_genesis=True))
    assert exc.value.status_code == 403
    with pytest.raises(provisioning.AdminGuardError) as exc:
        provisioning.assert_join_may_rewrite_membership(_user(role="platform_admin"))
    assert exc.value.status_code == 403
    provisioning.assert_join_may_rewrite_membership(_user(role="member", tenant_id=None))


@pytest.mark.asyncio
async def test_create_additional_org_admin_unique_violation(monkeypatch):
    from app.db.errors import UniqueViolationError

    tenant = TenantRecord(
        id=uuid.uuid4(),
        name="Acme",
        slug="acme",
        tier=OrganizationPlanId.PRO,
        default_message_limit=50,
        default_message_period="permanent",
        default_max_agents=2,
        default_agent_ttl_hours=0,
    )
    monkeypatch.setattr(provisioning.identity_dao, "get_by_email", AsyncMock(return_value=None))
    monkeypatch.setattr(provisioning, "hash_password_async", AsyncMock(return_value="h"))
    monkeypatch.setattr(provisioning.tenant_dao, "get", AsyncMock(return_value=tenant))
    monkeypatch.setattr(
        provisioning.identity_dao, "create_identity", AsyncMock(side_effect=UniqueViolationError("dup"))
    )
    with (
        patch.object(
            provisioning,
            "connection_ctx",
            return_value=MagicMock(__aenter__=AsyncMock(return_value=None), __aexit__=AsyncMock(return_value=None)),
        ),
        pytest.raises(AdminEmailTakenError),
    ):
        await provisioning.create_additional_org_admin(
            tenant_id=tenant.id, admin_email="oa@acme.com", admin_password="secret1"
        )


@pytest.mark.asyncio
async def test_apply_user_assignment_blocks_last_active_org_admin(monkeypatch):
    target = _user(role="org_admin", tenant_id=uuid.uuid4(), is_active=True)
    monkeypatch.setattr(provisioning.user_dao, "count_active_by_role", AsyncMock(return_value=1))
    with pytest.raises(provisioning.AdminGuardError) as exc:
        await provisioning.apply_user_assignment(
            actor=_user(role="platform_admin"),
            target=target,
            tenant_id=uuid.uuid4(),
            role=UserRole.MEMBER,
        )
    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_set_peer_admin_active_rejects_genesis_platform_target(monkeypatch):
    genesis = _user(role="platform_admin")
    target = _user(role="platform_admin")
    monkeypatch.setattr(provisioning, "is_genesis_platform_admin", AsyncMock(return_value=True))
    with pytest.raises(provisioning.AdminActivationError) as exc:
        await provisioning.set_peer_admin_active(actor=genesis, target=target, is_active=False)
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_set_peer_admin_active_rejects_non_platform_target(monkeypatch):
    genesis = _user(role="platform_admin")
    monkeypatch.setattr(provisioning, "is_genesis_platform_admin", AsyncMock(return_value=True))
    with pytest.raises(provisioning.AdminActivationError) as exc:
        await provisioning.set_peer_admin_active(actor=genesis, target=_user(role="org_admin"), is_active=False)
    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_set_end_user_active_org_admin_toggles_member(monkeypatch):
    tenant_id = uuid.uuid4()
    actor = _user(role="org_admin", tenant_id=tenant_id)
    target = _user(role="member", tenant_id=tenant_id, is_active=True)
    agent = AgentRecord(
        id=uuid.uuid4(),
        container_id="abc123",
        name="Daisy",
        creator_id=target.id,
        tenant_id=tenant_id,
        status=AgentStatus.STOPPED,
    )
    monkeypatch.setattr(
        provisioning.user_dao,
        "update",
        AsyncMock(return_value=_user(role="member", tenant_id=tenant_id, is_active=False, user_id=target.id)),
    )
    disable_agents = AsyncMock(return_value=[agent])
    disable_triggers = AsyncMock(return_value=1)
    disable_schedules = AsyncMock(return_value=1)
    stop_container = AsyncMock(return_value=True)
    monkeypatch.setattr(provisioning.agent_dao, "disable_for_creator", disable_agents)
    monkeypatch.setattr(provisioning.agent_dao, "get", AsyncMock(return_value=replace(agent)))
    monkeypatch.setattr(provisioning.agent_trigger_dao, "disable_for_creator", disable_triggers)
    monkeypatch.setattr(provisioning.agent_schedule_dao, "disable_for_creator", disable_schedules)
    monkeypatch.setattr("app.services.agent_manager.agent_manager.stop_container", stop_container)
    with (
        patch(
            "app.services.admin_provisioning.connection_ctx",
            return_value=MagicMock(__aenter__=AsyncMock(), __aexit__=AsyncMock(return_value=False)),
        ),
        patch("app.services.admin_provisioning.write_admin_audit", AsyncMock()),
    ):
        updated = await provisioning.set_end_user_active(actor=actor, target=target, is_active=False)
    from app.api.background_tasks import _tasks

    if _tasks:
        import asyncio

        await asyncio.gather(*tuple(_tasks))
    assert updated.is_active is False
    disable_agents.assert_awaited_once_with(target.id, tenant_id=tenant_id)
    disable_triggers.assert_awaited_once_with(target.id, tenant_id=tenant_id)
    disable_schedules.assert_awaited_once_with(target.id, tenant_id=tenant_id)
    stop_container.assert_awaited_once_with(agent)


@pytest.mark.asyncio
async def test_set_end_user_active_platform_admin_cross_tenant(monkeypatch):
    actor = _user(role="platform_admin")
    target = _user(role="agent_admin", tenant_id=uuid.uuid4(), is_active=True)
    monkeypatch.setattr(
        provisioning.user_dao,
        "update",
        AsyncMock(
            return_value=_user(role="agent_admin", tenant_id=target.tenant_id, is_active=False, user_id=target.id)
        ),
    )
    monkeypatch.setattr(provisioning.agent_dao, "disable_for_creator", AsyncMock(return_value=[]))
    monkeypatch.setattr(provisioning.agent_trigger_dao, "disable_for_creator", AsyncMock(return_value=0))
    monkeypatch.setattr(provisioning.agent_schedule_dao, "disable_for_creator", AsyncMock(return_value=0))
    with (
        patch(
            "app.services.admin_provisioning.connection_ctx",
            return_value=MagicMock(__aenter__=AsyncMock(), __aexit__=AsyncMock(return_value=False)),
        ),
        patch("app.services.admin_provisioning.write_admin_audit", AsyncMock()),
    ):
        updated = await provisioning.set_end_user_active(actor=actor, target=target, is_active=False)
    assert updated.is_active is False


@pytest.mark.asyncio
async def test_set_end_user_active_is_noop_when_already_set(monkeypatch):
    tenant_id = uuid.uuid4()
    actor = _user(role="org_admin", tenant_id=tenant_id)
    target = _user(role="member", tenant_id=tenant_id, is_active=False)
    clear = AsyncMock(return_value=target)
    monkeypatch.setattr(provisioning.user_dao, "clear_suspension_mark", clear, raising=False)
    with patch.object(
        provisioning,
        "connection_ctx",
        return_value=MagicMock(__aenter__=AsyncMock(return_value=None), __aexit__=AsyncMock(return_value=False)),
    ):
        updated = await provisioning.set_end_user_active(actor=actor, target=target, is_active=False)
    assert updated is target
    clear.assert_awaited_once_with(target)


async def test_repeated_peer_admin_deactivation_clears_suspension_mark(monkeypatch):
    from app.core.domain.users import UserRole
    from app.records.user import UserRecord

    tenant_id = uuid.uuid4()
    actor = UserRecord(id=uuid.uuid4(), role=UserRole.ORG_ADMIN, tenant_id=tenant_id, is_genesis=True)
    target = UserRecord(id=uuid.uuid4(), role=UserRole.ORG_ADMIN, tenant_id=tenant_id, is_active=False)
    clear = AsyncMock(return_value=target)
    monkeypatch.setattr(provisioning.user_dao, "clear_suspension_mark", clear, raising=False)

    with patch.object(
        provisioning,
        "connection_ctx",
        return_value=MagicMock(__aenter__=AsyncMock(return_value=None), __aexit__=AsyncMock(return_value=False)),
    ):
        updated = await provisioning.set_peer_admin_active(actor=actor, target=target, is_active=False)

    assert updated is target
    clear.assert_awaited_once_with(target)


@pytest.mark.asyncio
async def test_set_end_user_active_rejects_self():
    user = _user(role="member")
    with pytest.raises(provisioning.AdminActivationError):
        await provisioning.set_end_user_active(actor=user, target=user, is_active=False)


@pytest.mark.asyncio
async def test_set_end_user_active_rejects_org_admin_target():
    tenant_id = uuid.uuid4()
    actor = _user(role="org_admin", tenant_id=tenant_id)
    target = _user(role="org_admin", tenant_id=tenant_id)
    with pytest.raises(provisioning.AdminActivationError) as exc:
        await provisioning.set_end_user_active(actor=actor, target=target, is_active=False)
    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_set_end_user_active_rejects_other_company():
    actor = _user(role="org_admin", tenant_id=uuid.uuid4())
    target = _user(role="member", tenant_id=uuid.uuid4())
    with pytest.raises(provisioning.AdminActivationError) as exc:
        await provisioning.set_end_user_active(actor=actor, target=target, is_active=False)
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_set_end_user_active_rejects_org_admin_without_company():
    actor = _user(role="org_admin", tenant_id=None)
    target = _user(role="member", tenant_id=uuid.uuid4())
    with pytest.raises(provisioning.AdminActivationError) as exc:
        await provisioning.set_end_user_active(actor=actor, target=target, is_active=False)
    assert exc.value.status_code == 403


async def test_set_peer_admin_active_activates_inactive_platform_admin(monkeypatch):
    genesis = _user(role="platform_admin")
    target = _user(role="platform_admin", is_active=False)

    async def _is_genesis(user: UserRecord) -> bool:
        return user.id == genesis.id

    monkeypatch.setattr(provisioning, "is_genesis_platform_admin", _is_genesis)
    monkeypatch.setattr(
        provisioning.user_dao,
        "update",
        AsyncMock(return_value=replace(target, is_active=True)),
    )
    monkeypatch.setattr(provisioning.agent_dao, "list_for_creator", AsyncMock(return_value=[]))
    write_admin_audit = AsyncMock()
    monkeypatch.setattr(provisioning, "write_admin_audit", write_admin_audit)
    with patch.object(
        provisioning,
        "connection_ctx",
        return_value=MagicMock(__aenter__=AsyncMock(return_value=None), __aexit__=AsyncMock(return_value=None)),
    ):
        updated = await provisioning.set_peer_admin_active(actor=genesis, target=target, is_active=True)
    assert updated.is_active is True
    assert write_admin_audit.await_args is not None
    assert write_admin_audit.await_args.kwargs["action"] == "user_activate"


_BUMP = "membership_generation = membership_generation + "


def _membership(*, role: UserRole, tenant_id: uuid.UUID, is_active: bool, is_genesis: bool = False) -> UserRecord:
    return UserRecord(
        id=uuid.uuid4(),
        identity_id=uuid.uuid4(),
        tenant_id=tenant_id,
        role=role,
        is_active=is_active,
        is_genesis=is_genesis,
    )


@pytest.fixture
def quiet_side_effects(monkeypatch):
    for dao, name in (
        (provisioning.agent_dao, "disable_for_creator"),
        (provisioning.agent_dao, "list_for_creator"),
        (provisioning.agent_trigger_dao, "disable_for_creator"),
        (provisioning.agent_schedule_dao, "disable_for_creator"),
    ):
        monkeypatch.setattr(dao, name, AsyncMock(return_value=[]))
    monkeypatch.setattr(provisioning, "write_admin_audit", AsyncMock())


@pytest.mark.parametrize("role", [UserRole.MEMBER, UserRole.ORG_ADMIN])
@pytest.mark.parametrize("is_active", [False, True])
async def test_individual_retry_uses_locked_state_after_company_transition(
    monkeypatch, quiet_side_effects, role, is_active
):
    tenant_id = uuid.uuid4()
    actor = _membership(role=UserRole.ORG_ADMIN, tenant_id=tenant_id, is_active=True, is_genesis=True)
    snapshot = _membership(role=role, tenant_id=tenant_id, is_active=is_active)
    current = replace(snapshot, is_active=not is_active)
    clear = AsyncMock(return_value=current)
    update = AsyncMock(return_value=replace(current, is_active=is_active))
    deactivate = AsyncMock(return_value=replace(current, is_active=False))
    monkeypatch.setattr(provisioning.user_dao, "clear_suspension_mark", clear)
    monkeypatch.setattr(provisioning.user_dao, "update", update)
    monkeypatch.setattr(provisioning.user_dao, "deactivate_unless_last_active", deactivate)
    action = provisioning.set_peer_admin_active if role == UserRole.ORG_ADMIN else provisioning.set_end_user_active
    with patch.object(
        provisioning,
        "connection_ctx",
        return_value=MagicMock(__aenter__=AsyncMock(return_value=None), __aexit__=AsyncMock(return_value=False)),
    ):
        updated = await action(actor=actor, target=snapshot, is_active=is_active)

    assert updated.is_active is is_active
    clear.assert_awaited_once_with(snapshot)
    if role == UserRole.ORG_ADMIN and not is_active:
        deactivate.assert_awaited_once_with(current.id, role=current.role, tenant_id=tenant_id)
    else:
        update.assert_awaited_once_with(db_obj=current, obj_in={"is_active": is_active})


@pytest.mark.parametrize("is_active", [False, True], ids=["deactivate", "activate"])
async def test_end_user_toggle_writes_the_generation_with_is_active_and_touches_no_identity_counter(
    monkeypatch, quiet_side_effects, is_active
):
    # Given an org admin toggling a member through the real UserDAO writer.
    tenant_id = uuid.uuid4()
    actor = _membership(role=UserRole.ORG_ADMIN, tenant_id=tenant_id, is_active=True)
    target = _membership(role=UserRole.MEMBER, tenant_id=tenant_id, is_active=not is_active)
    with recording_user_writes(monkeypatch, target) as raw:
        # When the admin deactivates or activates the member.
        updated = await provisioning.set_end_user_active(actor=actor, target=target, is_active=is_active)
    # Then one UPDATE carries is_active and the guarded advance, so activation can never advance it.
    assert updated.is_active is is_active
    [(query, params)] = raw.updates_to("users")
    assert "is_active = %(is_active)s" in query
    assert _BUMP in query
    assert params["is_active"] is is_active
    assert [executed for executed, _ in raw.executed if "membership_generation" in executed] == [query]
    assert not raw.updates_to("identities")
    assert not any("auth_generation" in executed for executed, _ in raw.executed)


async def test_peer_admin_deactivation_advances_the_generation_in_the_guard_update(monkeypatch, quiet_side_effects):
    # Given the genesis org admin removing another org admin of the company.
    tenant_id = uuid.uuid4()
    genesis = _membership(role=UserRole.ORG_ADMIN, tenant_id=tenant_id, is_active=True, is_genesis=True)
    peer = _membership(role=UserRole.ORG_ADMIN, tenant_id=tenant_id, is_active=True)
    with recording_user_writes(monkeypatch, peer) as raw:
        # When the guard deactivates the peer.
        updated = await provisioning.set_peer_admin_active(actor=genesis, target=peer, is_active=False)
    # Then the same UPDATE clears is_active and advances the generation, and no identity counter moves.
    assert updated.is_active is False
    [(query, _params)] = raw.updates_to("users")
    assert "SET is_active = FALSE" in query
    assert _BUMP in query
    assert not raw.updates_to("identities")
    assert not any("auth_generation" in executed for executed, _ in raw.executed)


async def test_peer_admin_activation_does_not_mention_the_generation_outside_the_guarded_expression(
    monkeypatch, quiet_side_effects
):
    # Given the genesis org admin restoring a deactivated org admin.
    tenant_id = uuid.uuid4()
    genesis = _membership(role=UserRole.ORG_ADMIN, tenant_id=tenant_id, is_active=True, is_genesis=True)
    peer = _membership(role=UserRole.ORG_ADMIN, tenant_id=tenant_id, is_active=False)
    with recording_user_writes(monkeypatch, peer) as raw:
        # When the peer is activated.
        updated = await provisioning.set_peer_admin_active(actor=genesis, target=peer, is_active=True)
    # Then the single UPDATE can only advance for an old-active, new-inactive transition, which this is not.
    assert updated.is_active is True
    [(query, params)] = raw.updates_to("users")
    assert params["is_active"] is True
    assert "CASE WHEN is_active AND NOT %(is_active)s THEN 1 ELSE 0 END" in query
