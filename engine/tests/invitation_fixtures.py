import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.parser import BytesParser
from uuid import UUID, uuid4

from app.core.json_types import datetime_from_row, int_from_row, str_from_row, str_from_row_opt
from app.core.security import create_access_token
from app.dao.identity_dao import identity_dao
from app.dao.invitation_delivery_dao import invitation_delivery_dao
from app.dao.tenant_email_dao import tenant_email_dao
from app.dao.user_dao import user_dao
from app.db.session import connection_ctx
from app.records.company_admission import AdmissionMethod
from app.records.company_transfer import TransferChoice
from app.records.invitation_delivery import NewInvitationDelivery
from app.records.user import UserRecord
from app.schemas.tenant_email import TenantEmailUpdate
from app.services import email_config
from app.services.company_transfer_requests import TransferDestination, TransferSelection, submit_transfer
from company_admission_fixtures import AdmissionScenario
from password_fixtures import SEEDED_PASSWORD_HASH
from smtp_capture_server import Session

GENERIC_REJECTION = {"detail": "Invitation is invalid or no longer available"}
PUBLIC_BASE = "https://app.example.com"


@dataclass(frozen=True)
class Delivery:
    """One queued invitation email as stored, keyed by its recipient in `deliveries`."""

    code: str
    status: str
    attempts: int
    last_error: str | None
    handed_off_at: datetime | None
    available_at: datetime | None


async def put_code(
    scenario: AdmissionScenario,
    code: str,
    *,
    hours: float = 1,
    invited_email: str = "applicant@acme.test",
    max_uses: int = 1,
    used_count: int = 0,
    is_active: bool = True,
    tenant_id: UUID | None = None,
    created_at: datetime | None = None,
) -> UUID:
    """Insert one code and return its id; ``created_at`` defaults to the database clock."""
    code_id = uuid4()
    await scenario.db.execute(
        "INSERT INTO invitation_codes (id,code,tenant_id,max_uses,used_count,is_active,invited_email,expires_at,"
        "created_at) VALUES (%(id)s,%(code)s,%(tenant)s,%(max)s,%(used)s,%(active)s,%(email)s,%(expires)s,"
        "COALESCE(%(created)s, now()))",
        {
            "id": code_id,
            "code": code,
            "tenant": tenant_id or scenario.target_id,
            "max": max_uses,
            "used": used_count,
            "active": is_active,
            "email": invited_email,
            "expires": datetime.now(UTC) + timedelta(hours=hours),
            "created": created_at,
        },
    )
    return code_id


async def use_relay(scenario: AdmissionScenario, port: int) -> None:
    """Point the target company's own SMTP at a plain loopback relay."""
    update = TenantEmailUpdate(
        enabled=True, smtp_host="127.0.0.1", smtp_port=port, smtp_ssl=False, from_address="relay@example.com"
    )
    await tenant_email_dao.put(scenario.target_id, email_config.stored_settings(update, {}, public_only=False))


async def queue_invitation(scenario: AdmissionScenario, email: str, *, hours: float = 1) -> str:
    """Issue one emailed invitation of the target company the way the invite route does; return its code."""
    code = f"Q-{uuid4().hex[:24]}"
    async with connection_ctx():
        await invitation_delivery_dao.issue_many(
            [
                NewInvitationDelivery(
                    code=code,
                    tenant_id=scenario.target_id,
                    invited_email=email,
                    expires_at=datetime.now(UTC) + timedelta(hours=hours),
                    created_by=scenario.genesis.id,
                    public_base_url=PUBLIC_BASE,
                )
            ]
        )
    return code


async def deliveries(scenario: AdmissionScenario) -> dict[str, Delivery]:
    rows = await scenario.db.fetchall(
        "SELECT c.invited_email, c.code, d.status, d.attempts, d.last_error, d.handed_off_at, d.available_at "
        "FROM invitation_email_deliveries d JOIN invitation_codes c ON c.id = d.invitation_id"
    )
    return {
        str_from_row(row["invited_email"]): Delivery(
            code=str_from_row(row["code"]),
            status=str_from_row(row["status"]),
            attempts=int_from_row(row["attempts"]),
            last_error=str_from_row_opt(row["last_error"]),
            handed_off_at=datetime_from_row(row["handed_off_at"]),
            available_at=datetime_from_row(row["available_at"]),
        )
        for row in rows
    }


def sent_link(session: Session) -> tuple[str, str]:
    """The recipient one captured message was accepted for, and the only link its text carries."""
    message = BytesParser().parsebytes(session.message_bytes())
    payloads = [part.get_payload(decode=True) for part in message.walk() if part.get_content_type() == "text/plain"]
    text = "".join(payload.decode() for payload in payloads if isinstance(payload, bytes))
    [link] = re.findall(r"https://\S+", text)
    assert isinstance(link, str)
    return session.accepted[0], link


async def make_due(scenario: AdmissionScenario) -> None:
    """Let every waiting retry and every live lease lapse, as if time had passed."""
    await scenario.db.execute(
        "UPDATE invitation_email_deliveries SET available_at = now() - interval '1 second', "
        "lease_expires_at = CASE WHEN lease_expires_at IS NULL THEN NULL ELSE now() - interval '1 second' END "
        "WHERE status = 'pending'"
    )


async def new_member(
    scenario: AdmissionScenario, name: str, tenant_id: UUID | None = None, email: str | None = None
) -> UserRecord:
    identity = await identity_dao.create(
        obj_in={
            "email": email or f"{name}@acme.test",
            "email_verified": True,
            "password_hash": SEEDED_PASSWORD_HASH,
        }
    )
    user = await user_dao.create(
        obj_in={"identity_id": identity.id, "tenant_id": tenant_id or scenario.source_id, "display_name": name}
    )
    user.identity = identity
    scenario.tokens[user.id] = await create_access_token(str(user.id), user.role)
    return user


async def unassign(scenario: AdmissionScenario, user: UserRecord | None = None) -> None:
    """Make a newcomer tenantless in SQL, cached sessions and the fixture's principal."""
    member = user or scenario.applicant
    updated = await user_dao.update(db_obj=member, obj_in={"tenant_id": None})
    member.tenant_id = updated.tenant_id


async def join(scenario: AdmissionScenario, code: str, user: UserRecord | None = None):
    return await scenario.client.post(
        "/api/tenants/join",
        json={"invitation_code": code},
        headers=scenario.headers(user or scenario.applicant),
    )


async def used_count(scenario: AdmissionScenario, code: str = "JOIN") -> int:
    return int_from_row(
        await scenario.db.fetchval("SELECT used_count FROM invitation_codes WHERE code=%(c)s", {"c": code})
    )


async def pending_domain_transfer(scenario: AdmissionScenario, choice: TransferChoice):
    """A transfer awaiting manual approval. No HTTP route creates one any more; approving it stays supported."""
    async with connection_ctx():
        return await submit_transfer(
            await scenario.current_applicant(),
            TransferDestination(scenario.target_id, AdmissionMethod.VERIFIED_DOMAIN),
            TransferSelection(choice, choice == TransferChoice.FREE),
        )
