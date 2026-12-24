"""Registration service for user account creation with SSO support.

This module handles user registration including:
- Email domain-based tenant detection
- SSO-based registration flow
- Duplicate identity detection
"""

import re
import uuid
from typing import NotRequired, TypedDict

from app.core.acl_locks import lock_tenants
from app.core.domain.users import UserRole
from app.core.json_types import JsonObject, object_attr
from app.core.security import hash_password_async
from app.dao import (
    identity_dao,
    identity_provider_dao,
    org_member_dao,
    participant_dao,
    tenant_dao,
    user_dao,
)
from app.db.session import optional_connection_ctx
from app.records.identity import IdentityProviderRecord, IdentityRecord
from app.records.org import OrgMemberRecord
from app.records.tenant import TenantRecord
from app.records.user import UserRecord
from app.schemas.seed_registration_contracts import DuplicateIdentityConflict, DuplicateIdentityResult
from app.services.company_capacity import require_account_slot
from app.services.sso_service import sso_service
from app.services.system_email_service import SystemEmailConfig, resolve_email_config_async


class SSOUserInfo(TypedDict):
    name: NotRequired[str | None]
    email: NotRequired[str | None]
    avatar_url: NotRequired[str | None]
    mobile: NotRequired[str | None]
    phone: NotRequired[str | None]
    union_id: NotRequired[str]
    unionId: NotRequired[str]
    open_id: NotRequired[str]
    raw_data: NotRequired[JsonObject]


class RegistrationService:
    """Service for handling user registration flows."""

    # ── IdentityRecord provider ────────────────────────────────────────────────────

    async def ensure_identity_provider(
        self,
        provider_type: str,
        tenant_id: uuid.UUID | None,
        *,
        name: str | None = None,
        sso_login_enabled: bool = False,
    ) -> IdentityProviderRecord:
        """Get or create an identity provider record for a tenant."""
        return await identity_provider_dao.get_or_create(
            provider_type,
            tenant_id,
            name=name,
            sso_login_enabled=sso_login_enabled,
        )

    # ── TenantRecord detection ─────────────────────────────────────────────────────

    async def detect_tenant_by_email(self, email: str) -> TenantRecord | None:
        """Detect tenant based on a claimed email domain (not SSO host)."""
        from app.services.org_membership import lookup_tenant_by_email_domain

        return await lookup_tenant_by_email_domain(email)

    # ── Duplicate check ──────────────────────────────────────────────────────

    async def check_duplicate_identity(
        self,
        email: str | None = None,
        mobile: str | None = None,
    ) -> DuplicateIdentityResult:
        """Check for existing identities that might conflict.

        Returns:
            Dict with ``has_conflict`` bool and ``conflicts`` list.
        """
        conflicts: list[DuplicateIdentityConflict] = []

        if email not in (None, "") and await identity_dao.get_by_email(email):
            conflicts.append(
                {
                    "type": "email",
                    "scope": "global",
                    "message": "Email already registered",
                }
            )

        if mobile not in (None, ""):
            normalized = re.sub(r"[\s\-\+]", "", mobile)
            if await identity_dao.get_by_phone(normalized):
                conflicts.append(
                    {
                        "type": "mobile",
                        "scope": "global",
                        "message": "Mobile already registered",
                    }
                )

        return {"has_conflict": len(conflicts) > 0, "conflicts": conflicts}

    # ── IdentityRecord find / create ───────────────────────────────────────────────

    async def find_or_create_identity(
        self,
        email: str | None = None,
        phone: str | None = None,
        password: str | None = None,
        is_platform_admin: bool = False,
        email_config: SystemEmailConfig | None = None,
        password_hash: str | None = None,
    ) -> IdentityRecord:
        """Find an existing identity or create a new one.

        Security note: only email and phone are authoritative identity claims.
        """
        identity: IdentityRecord | None = None

        # Match by email (primary ownership claim)
        if email not in (None, ""):
            identity = await identity_dao.get_by_email(email)

        # Match by phone (secondary ownership claim)
        if not identity and phone not in (None, ""):
            identity = await identity_dao.get_by_phone(phone)

        if identity:
            # Auto-verify if SMTP is not configured
            if not email_config:
                email_config = await resolve_email_config_async()
            if not email_config and not identity.email_verified:
                _ = await identity_dao.update(db_obj=identity, obj_in={"email_verified": True})
            return identity

        # Determine verified status
        if not email_config:
            email_config = await resolve_email_config_async()
        is_verified = not email_config  # Auto-verify only when no SMTP configured

        # Hash password if not pre-hashed
        if password_hash in (None, "") and password not in (None, ""):
            password_hash = await hash_password_async(password)

        return await identity_dao.create_identity(
            email=email,
            phone=phone,
            password_hash=password_hash,
            is_platform_admin=is_platform_admin,
            email_verified=is_verified,
            must_change_password=False,
        )

    # ── UserRecord create ──────────────────────────────────────────────────────────

    async def create_user_with_identity(
        self,
        identity: IdentityRecord,
        display_name: str | None = None,
        role: UserRole = UserRole.MEMBER,
        tenant_id: uuid.UUID | None = None,
        registration_source: str = "web",
        email_config: SystemEmailConfig | None = None,
    ) -> UserRecord:
        """Create a new tenant-specific user linked to an identity."""
        name = display_name or identity.email or "User"

        if not email_config:
            email_config = await resolve_email_config_async()

        is_active = identity.email_verified
        if not email_config:
            is_active = True  # Auto-activate when no SMTP configured
        is_active = is_active or identity.is_platform_admin

        quota: dict[str, str | int] = {}
        if tenant_id is not None:
            tenant = await tenant_dao.get(tenant_id)
            if tenant is not None:
                quota = {
                    "quota_message_limit": tenant.default_message_limit,
                    "quota_message_period": tenant.default_message_period,
                    "quota_max_agents": tenant.default_max_agents,
                    "quota_agent_ttl_hours": tenant.default_agent_ttl_hours,
                }

        async with optional_connection_ctx() as db:
            if db is not None:
                await lock_tenants(db, (tenant_id,))
                if is_active and role != UserRole.PLATFORM_ADMIN:
                    await require_account_slot(db, tenant_id)
            user = await user_dao.create(
                obj_in={
                    "identity_id": identity.id,
                    "tenant_id": tenant_id,
                    "display_name": name,
                    "role": role,
                    "registration_source": registration_source,
                    "is_active": is_active,
                    **quota,
                }
            )
            user.identity = identity
            await self.bind_org_member(user)
            _ = await participant_dao.create_for_user(
                user.id,
                display_name=user.display_name,
                avatar_url=user.avatar_url,
            )
            return user

    # ── SSO flows ────────────────────────────────────────────────────────────

    async def handle_sso_registration(
        self,
        provider_type: str,
        provider_user_id: str,
        user_info: SSOUserInfo,
        existing_user: UserRecord | None = None,
    ) -> tuple[UserRecord, bool]:
        """Handle SSO-based registration flow."""
        email = user_info.get("email", "")
        tenant_id = None
        sso_tenant_id: str | None = None
        if email not in (None, ""):
            from app.services.org_membership import place_new_registration

            placement = await place_new_registration(email=email)
            tenant_id = placement.tenant_id
            if placement.suggested is not None:
                sso_tenant_id = str(placement.suggested.id)
            elif placement.tenant_id is not None:
                sso_tenant_id = str(placement.tenant_id)

        lookup_provider_user_id = user_info.get("union_id") or user_info.get("unionId") or provider_user_id
        existing = await sso_service.resolve_user_identity(
            lookup_provider_user_id,
            provider_type,
            tenant_id=sso_tenant_id,
            identity_data=dict(user_info),
        )
        if existing:
            return existing, False

        if existing_user:
            _ = await sso_service.link_identity(
                str(existing_user.id),
                provider_type,
                lookup_provider_user_id,
                dict(user_info),
                tenant_id=str(existing_user.tenant_id) if existing_user.tenant_id else sso_tenant_id,
            )
            return existing_user, False

        # Create new IdentityRecord + UserRecord
        identity = await self.find_or_create_identity(
            email=email,
            phone=user_info.get("mobile") or user_info.get("phone"),
        )

        existing_users = await user_dao.get_by_identity_id(identity.id, include_identity=True)
        for candidate in existing_users:
            if getattr(candidate, "role", None) == UserRole.PLATFORM_ADMIN:
                continue
            return candidate, False

        user = await self.create_user_with_identity(
            identity=identity,
            display_name=user_info.get("name") or email or "User",
            registration_source=provider_type,
            tenant_id=tenant_id,
        )

        return user, True

    # ── TenantRecord for registration ──────────────────────────────────────────────

    async def get_tenant_for_registration(
        self,
        email: str | None = None,
        invitation_code: str | None = None,
    ) -> tuple[TenantRecord | None, str | None]:
        """Determine tenant for new user registration.

        Invite codes attach immediately. Every other new member joins KABERs
        (the default end-user Org). Claimed domains can be joined later via transfer.
        """
        from app.services.org_membership import DefaultOrgUnavailableError, InvitationError, resolve_registration_org

        try:
            resolution = await resolve_registration_org(email=email, invitation_code=invitation_code)
        except InvitationError as exc:
            return None, str(exc)
        except DefaultOrgUnavailableError as exc:
            return None, str(exc)
        return resolution.fallback, None

    # ── OrgMember binding ────────────────────────────────────────────────────

    async def bind_org_member(self, user: UserRecord) -> None:
        """Find and bind OrgMember to user based on email/phone and tenant_id."""
        async with optional_connection_ctx() as db:
            if db is not None:
                await lock_tenants(db, (user.tenant_id,))
            await self._bind_org_member_locked(user)

    async def _bind_org_member_locked(self, user: UserRecord) -> None:
        if not user.tenant_id:
            return

        member = await self._find_unbound_org_member_by_contact(user)
        if member:
            fields: dict[str, object] = {"user_id": user.id}
            if user.email not in (None, "") and member.email != user.email:
                fields["email"] = user.email
            if user.primary_mobile not in (None, "") and member.phone != user.primary_mobile:
                fields["phone"] = user.primary_mobile
            member = await org_member_dao.update_fields(member.id, fields) or member

            # Keep identity contact in sync when org directory is authoritative.
            identity_updates: dict[str, str] = {}
            if user.email in (None, "") and member.email not in (None, ""):
                identity_updates["email"] = member.email
                user.email = member.email
            if user.primary_mobile in (None, "") and member.phone not in (None, ""):
                identity_updates["phone"] = member.phone
                user.primary_mobile = member.phone
            if identity_updates and user.identity is not None:
                _ = await identity_dao.update(db_obj=user.identity, obj_in=identity_updates)

            await self._run_okr_member_hook(member.id, user.tenant_id)

        _ = await self.ensure_web_org_member(user)

    async def _find_unbound_org_member_by_contact(self, user: UserRecord) -> OrgMemberRecord | None:
        if user.tenant_id is None:
            return None
        if user.email not in (None, ""):
            member = await org_member_dao.find_unbound_by_email(user.email, user.tenant_id)
            if member:
                return member
        if user.primary_mobile not in (None, ""):
            return await org_member_dao.find_unbound_by_phone(user.primary_mobile, user.tenant_id)
        return None

    async def _run_okr_member_hook(self, member_id: uuid.UUID, tenant_id: uuid.UUID | None) -> None:
        """OKR membership hook using DAOs."""
        if tenant_id is None:
            return
        from app.services.okr_agent_hook import hook_new_org_member

        await hook_new_org_member(member_id, tenant_id)

    async def ensure_web_org_member(self, user: UserRecord) -> OrgMemberRecord | None:
        """Ensure the user has a dedicated platform OrgMember record in their tenant."""
        async with optional_connection_ctx() as db:
            if db is not None:
                await lock_tenants(db, (user.tenant_id,))
            return await self._ensure_web_org_member_locked(user)

    async def _ensure_web_org_member_locked(self, user: UserRecord) -> OrgMemberRecord | None:
        if not user.tenant_id:
            return None

        web_provider = await self.ensure_identity_provider("web", user.tenant_id, name="Platform")
        if web_provider.name == "Web":
            web_provider = await identity_provider_dao.update(db_obj=web_provider, obj_in={"name": "Platform"})

        member = await org_member_dao.get_by_user_and_provider(user.id, user.tenant_id, web_provider.id)
        if not member and user.email not in (None, ""):
            member = await org_member_dao.find_unbound_by_email_and_provider(
                user.email, user.tenant_id, web_provider.id
            )
        if not member and user.primary_mobile not in (None, ""):
            member = await org_member_dao.find_unbound_by_phone_and_provider(
                user.primary_mobile, user.tenant_id, web_provider.id
            )

        created = False
        linked_existing = False
        if member:
            linked_existing = member.user_id is None
            wanted: dict[str, object] = {
                "user_id": user.id,
                "name": user.display_name or member.name or "User",
                "email": user.email,
                "phone": user.primary_mobile,
            }
            title = member.title
            if title in (None, "", "Web User"):
                wanted["title"] = "Platform User"
            fields = {column: value for column, value in wanted.items() if object_attr(member, column) != value}
            if fields:
                member = await org_member_dao.update_fields(member.id, fields) or member
        else:
            member = await org_member_dao.create(
                obj_in={
                    "name": user.display_name or "User",
                    "email": user.email,
                    "phone": user.primary_mobile,
                    "provider_id": web_provider.id,
                    "title": "Platform User",
                    "tenant_id": user.tenant_id,
                    "user_id": user.id,
                    "status": "active",
                }
            )
            created = True

        if created or linked_existing:
            await self._run_okr_member_hook(member.id, user.tenant_id)

        return member

    async def sync_org_member_contact_from_user(
        self,
        user: UserRecord,
        *,
        sync_email: bool = False,
        sync_phone: bool = False,
    ) -> None:
        """Sync email/phone from user to linked OrgMember (user is source of truth)."""
        if not user.tenant_id or not (sync_email or sync_phone):
            return

        web_provider = await self.ensure_identity_provider("web", user.tenant_id, name="Platform")
        if web_provider.name == "Web":
            web_provider = await identity_provider_dao.update(db_obj=web_provider, obj_in={"name": "Platform"})

        members = await org_member_dao.get_by_user_and_tenant_and_provider(user.id, user.tenant_id, web_provider.id)
        if not members:
            return

        for member in members:
            fields: dict[str, object] = {}
            if sync_email and member.email != user.email:
                fields["email"] = user.email
            if sync_phone and member.phone != user.primary_mobile:
                fields["phone"] = user.primary_mobile
            if fields:
                _ = await org_member_dao.update_fields(member.id, fields)


# Global registration service
registration_service = RegistrationService()
