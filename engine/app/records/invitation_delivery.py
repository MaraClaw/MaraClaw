"""Queued company invitation email: what the invite request commits, and the leased attempt a worker owns."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import TypeAdapter

type SettledInvitationEmail = Literal["sent", "failed", "uncertain"]
type HandoffStart = Literal["handed_off", "retired", "lost"]


@dataclass(frozen=True, slots=True)
class NewInvitationDelivery:
    """One emailed invitation as the request issues it: the single-use code and the public base of its link."""

    code: str
    tenant_id: UUID
    invited_email: str
    expires_at: datetime
    created_by: UUID
    public_base_url: str


@dataclass(frozen=True, slots=True)
class InvitationDeliveryOwner:
    """Who holds one attempt: ``claim_token`` fences every settlement, and only until ``lease_expires_at``."""

    invitation_id: UUID
    attempt: int
    claim_token: UUID
    lease_expires_at: datetime


@dataclass(frozen=True, slots=True)
class InvitationDeliveryAttempt:
    """One claimed attempt with what its message needs, read in the claim statement."""

    owner: InvitationDeliveryOwner
    tenant_id: UUID
    company_name: str
    code: str
    to_email: str
    expires_at: datetime
    inviter_display_name: str | None
    inviter_email: str | None
    public_base_url: str

    @classmethod
    def from_row(cls, row: Mapping[str, object]) -> InvitationDeliveryAttempt:
        owner = {name: row[name] for name in ("invitation_id", "attempt", "claim_token", "lease_expires_at")}
        return _ATTEMPT.validate_python({**row, "owner": owner})


_ATTEMPT: TypeAdapter[InvitationDeliveryAttempt] = TypeAdapter(InvitationDeliveryAttempt)
