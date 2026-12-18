"""Short locked SMTP administration transactions, separated from network delivery.

A save or test never waits on DNS or SMTP inside a transaction. It reads the stored state without locks and resolves
the host; only then does it take the tenant and user locks. Under them every decision made on that earlier read (the
administrator's authority, the saved settings, the recipient, the host and port that were resolved and the public-only
policy) is made again, and a request the locked state no longer supports is refused. The audit commits with the write,
and a test email is sent after that commit.
"""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import replace
from uuid import UUID

from fastapi import HTTPException

from app.core.acl_locks import lock_tenants, lock_user
from app.core.domain.users import UserRole
from app.core.json_types import JsonObject, json_object_from
from app.core.outbound_policy import OutboundPolicyError, resolve_public_addresses
from app.core.security import raise_if_password_change_required
from app.core.stored_credentials import StoredCredentialError
from app.dao.tenant_dao import tenant_dao
from app.dao.tenant_email_dao import tenant_email_dao
from app.dao.user_dao import user_dao
from app.db.session import connection_ctx
from app.records.tenant import TenantRecord
from app.records.user import UserRecord
from app.schemas.tenant_email import TenantEmailOut, TenantEmailSettings, TenantEmailUpdate
from app.services.admin_audit import field_change, write_admin_audit
from app.services.email_config import (
    SystemEmailConfig,
    load_settings,
    resolve_with_source,
    stored_settings,
    transport,
)

type HostCheck = tuple[str, int]


def own_tenant(actor: UserRecord, selected: UUID | None) -> UUID:
    raise_if_password_change_required(actor)
    if (
        actor.role not in (UserRole.ORG_ADMIN, UserRole.PLATFORM_ADMIN)
        or not actor.is_genesis
        or actor.tenant_id is None
    ):
        raise HTTPException(403, "Organization genesis administrator required")
    if selected is not None and selected != actor.tenant_id:
        raise HTTPException(403, "SMTP configuration belongs only to your own organization")
    return actor.tenant_id


async def fresh_actor(actor: UserRecord) -> UserRecord:
    fresh = await user_dao.get_with_identity(actor.id, fresh=True)
    if fresh is None or not fresh.is_active or (fresh.identity is not None and not fresh.identity.is_active):
        raise HTTPException(403, "Administrator is inactive")
    raise_if_password_change_required(fresh)
    return fresh


async def authorized_actor(actor: UserRecord, tenant_id: UUID) -> UserRecord:
    """The administrator as stored now, still the genesis administrator of `tenant_id`; takes no lock."""
    fresh = await fresh_actor(actor)
    own_tenant(fresh, tenant_id)
    return fresh


@asynccontextmanager
async def locked_actor(actor: UserRecord, tenant_id: UUID) -> AsyncGenerator[tuple[UserRecord, TenantRecord]]:
    """One short transaction under the tenant and user locks; never wait on DNS or SMTP inside it."""
    async with connection_ctx() as db:
        await lock_tenants(db, (tenant_id, actor.tenant_id))
        await lock_user(db, actor.id, actor.tenant_id)
        fresh = await authorized_actor(actor, tenant_id)
        tenant = await tenant_dao.get(tenant_id)
        if tenant is None:
            raise HTTPException(404, "Organization not found")
        yield fresh, tenant


def redacted(settings: TenantEmailSettings) -> TenantEmailOut:
    return TenantEmailOut.model_validate(
        {**settings.model_dump(exclude={"password", "public_only"}), "has_password": bool(settings.password)}
    )


async def get_config(actor: UserRecord, selected: UUID | None) -> TenantEmailOut:
    tenant_id = own_tenant(actor, selected)
    _ = await authorized_actor(actor, tenant_id)
    if await tenant_dao.get(tenant_id) is None:
        raise HTTPException(404, "Organization not found")
    try:
        settings = load_settings(await tenant_email_dao.get(tenant_id))
    except StoredCredentialError:
        metadata = await tenant_email_dao.get_metadata(tenant_id)
        settings = load_settings(metadata)
        return redacted(settings).model_copy(
            update={"has_password": bool(metadata.get("password")), "effective_source": "none"}
        )
    _config, source = await resolve_with_source(tenant_id)
    return redacted(settings).model_copy(update={"effective_source": source})


async def saved_value(tenant_id: UUID) -> JsonObject:
    """The saved configuration; a credential that cannot be opened leaves its metadata, so a save can replace it."""
    try:
        return await tenant_email_dao.get(tenant_id)
    except StoredCredentialError:
        return await tenant_email_dao.get_metadata(tenant_id)


def public_check(host: str, port: int, *, required: bool) -> HostCheck | None:
    """The host and port the public-only policy has to resolve, or `None` when there is nothing to resolve."""
    return (host, port) if required and host else None


async def validate_host(check: HostCheck | None) -> HostCheck | None:
    """Resolve `check` outside any transaction and refuse it unless every answer is public; return what was resolved."""
    if check is not None:
        try:
            await resolve_public_addresses(*check)
        except OutboundPolicyError:
            raise HTTPException(422, "SMTP host must resolve only to public network addresses") from None
    return check


def require_checked(required: HostCheck | None, checked: HostCheck | None) -> None:
    """Refuse a decision that needs a host and port other than the ones resolved before the locks were taken."""
    if required is not None and required != checked:
        raise HTTPException(
            409, "The SMTP settings changed while the host was being checked. Review them and try again."
        )


def keeps_public_only(fresh: UserRecord, data: TenantEmailUpdate, before: JsonObject) -> bool:
    """Whether a save leaves the host under the public-only policy: always for an organization administrator, and for
    a platform administrator only while the saved host is unchanged and was already public-only.
    """
    return fresh.role != UserRole.PLATFORM_ADMIN or (
        bool(before.get("public_only", True)) and data.smtp_host == before.get("smtp_host")
    )


async def put_config(actor: UserRecord, selected: UUID | None, data: TenantEmailUpdate) -> TenantEmailOut:
    tenant_id = own_tenant(actor, selected)
    current = await authorized_actor(actor, tenant_id)
    public_only = keeps_public_only(current, data, await saved_value(tenant_id))
    checked = await validate_host(public_check(data.smtp_host, data.smtp_port, required=public_only))
    async with locked_actor(actor, tenant_id) as (fresh, _tenant):
        before = await saved_value(tenant_id)
        public_only = keeps_public_only(fresh, data, before)
        require_checked(public_check(data.smtp_host, data.smtp_port, required=public_only), checked)
        value = stored_settings(data, before, public_only=public_only)
        settings = load_settings(value)
        await tenant_email_dao.put(tenant_id, value)
        await write_admin_audit(
            actor=fresh,
            action="tenant_email.update",
            target_type="tenant_email",
            target_id=tenant_id,
            tenant_id=tenant_id,
            changes={
                "configuration": field_change(
                    json_object_from(redacted(load_settings(before)).model_dump()),
                    json_object_from(redacted(settings).model_dump()),
                )
            },
        )
    return await get_config(actor, tenant_id)


async def delete_config(actor: UserRecord, selected: UUID | None) -> None:
    tenant_id = own_tenant(actor, selected)
    async with locked_actor(actor, tenant_id) as (fresh, _tenant):
        await tenant_email_dao.delete(tenant_id)
        await write_admin_audit(
            actor=fresh,
            action="tenant_email.delete",
            target_type="tenant_email",
            target_id=tenant_id,
            tenant_id=tenant_id,
            changes={},
        )


async def saved_test(tenant_id: UUID, fresh: UserRecord) -> tuple[SystemEmailConfig, str]:
    """The saved transport, even when disabled, and the administrator address a test goes to."""
    settings = load_settings(await tenant_email_dao.get(tenant_id))
    config = transport(settings, include_disabled=True)
    if config is None:
        raise HTTPException(400, "Save the organization's SMTP host and sender before testing")
    recipient = fresh.email
    if recipient is None or recipient == "":
        raise HTTPException(400, "Your administrator account needs an email address")
    return config, recipient


async def test_config(actor: UserRecord, selected: UUID | None) -> None:
    from app.services.system_email_service import send_smtp_test

    tenant_id = own_tenant(actor, selected)
    current = await authorized_actor(actor, tenant_id)
    config, _recipient = await saved_test(tenant_id, current)
    checked = await validate_host(
        public_check(config.smtp_host, config.smtp_port, required=current.role != UserRole.PLATFORM_ADMIN)
    )
    async with locked_actor(actor, tenant_id) as (fresh, _tenant):
        config, recipient = await saved_test(tenant_id, fresh)
        organization_admin = fresh.role != UserRole.PLATFORM_ADMIN
        require_checked(public_check(config.smtp_host, config.smtp_port, required=organization_admin), checked)
        if organization_admin:
            config = replace(config, public_only=True)
        await write_admin_audit(
            actor=fresh,
            action="tenant_email.test",
            target_type="tenant_email",
            target_id=tenant_id,
            tenant_id=tenant_id,
            changes={},
        )
    await send_smtp_test(config, recipient, "MaraClaw SMTP test", "Your saved SMTP configuration works.")
