import re
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from tests.tenant_email_fixtures import SMTPAdmin, smtp_admin

__all__ = ["smtp_admin"]

from app.api import enterprise
from app.api.enterprise import InvitationCodeCreate
from app.db.errors import DbError
from app.records.invitation import InvitationCodeRecord
from app.records.invitation_delivery import InvitationDeliveryAttempt, InvitationDeliveryOwner, NewInvitationDelivery
from app.schemas.schemas import UserInviteRequest
from app.schemas.tenant_email import TenantEmailUpdate
from app.services import email_config, invitation_email_worker, system_email_service
from app.services.invitation_codes import invitation_status, normalize_invite_email

NOW = datetime(2026, 10, 24, 12, 0, tzinfo=UTC)


def queued_attempt(**changes: object) -> InvitationDeliveryAttempt:
    owner = InvitationDeliveryOwner(
        invitation_id=uuid4(), attempt=1, claim_token=uuid4(), lease_expires_at=NOW + timedelta(minutes=3)
    )
    attempt = InvitationDeliveryAttempt(
        owner=owner,
        tenant_id=uuid4(),
        company_name="Acme",
        code="CODE-123",
        to_email="invitee@example.com",
        expires_at=datetime(2026, 11, 7, 9, 30, tzinfo=UTC),
        inviter_display_name="Ada Admin",
        inviter_email="ada@example.com",
        public_base_url="https://app.example.com",
    )
    return replace(attempt, **changes)


@pytest.fixture
def invite_route(smtp_admin: SMTPAdmin, monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """The real invite route over tenant SMTP whose queue writes are recorded and whose SMTP must stay unused."""
    smtp_admin.saved[smtp_admin.tenant_id] = email_config.stored_settings(
        TenantEmailUpdate(enabled=True, smtp_host="tenant.example.com", from_address="tenant@example.com"),
        {},
        public_only=True,
    )
    issue_many = AsyncMock()
    monkeypatch.setattr(enterprise.invitation_delivery_dao, "issue_many", issue_many)
    monkeypatch.setattr(enterprise, "optional_connection_ctx", lambda: nullcontext())
    monkeypatch.setattr(system_email_service, "send_smtp_email", lambda **_kwargs: pytest.fail("SMTP on the request"))
    monkeypatch.setattr(
        enterprise.platform_service, "get_public_base_url", AsyncMock(return_value="https://app.example.com")
    )
    return issue_many


async def test_emailed_invitations_are_queued_with_their_code_and_public_base_and_nothing_is_sent(
    smtp_admin: SMTPAdmin, invite_route: AsyncMock
):
    # When the admin issues emailed invitations through the real HTTP route.
    async with AsyncClient(transport=ASGITransport(app=smtp_admin.app), base_url="http://test") as client:
        response = await client.post(
            "/api/enterprise/invite-users", json={"emails": ["Invitee@Example.com", "second@example.com"]}
        )

    # Then each normalized address is queued with its own code, the expiry and the public base, and the response
    # counts queued work without claiming delivery.
    assert response.status_code == 200, response.text
    assert response.json() == {"invited": 2, "message": "Invitations queued for delivery"}
    [batch] = invite_route.await_args_list
    queued = batch.args[0]
    assert all(isinstance(item, NewInvitationDelivery) for item in queued)
    assert [(item.invited_email, item.tenant_id, item.created_by, item.public_base_url) for item in queued] == [
        (email, smtp_admin.tenant_id, smtp_admin.actor.id, "https://app.example.com")
        for email in ("invitee@example.com", "second@example.com")
    ]
    assert len({item.code for item in queued}) == 2
    assert all(335.9 < (item.expires_at - datetime.now(UTC)).total_seconds() / 3600 <= 336 for item in queued)


async def test_a_failed_issue_fails_the_request_and_sends_nothing(smtp_admin: SMTPAdmin, invite_route: AsyncMock):
    # Given a queue write that fails.
    invite_route.side_effect = DbError("insert failed")

    # When the admin invites two people.
    async with AsyncClient(transport=ASGITransport(app=smtp_admin.app), base_url="http://test") as client:
        with pytest.raises(DbError, match="insert failed"):
            _ = await client.post(
                "/api/enterprise/invite-users", json={"emails": ["one@example.com", "two@example.com"]}
            )

    # Then the failure of the one write reached the caller instead of being skipped.
    invite_route.assert_awaited_once()


async def test_a_request_takes_at_most_100_addresses(smtp_admin: SMTPAdmin, invite_route: AsyncMock):
    emails = [f"person-{number}@example.com" for number in range(101)]

    async with AsyncClient(transport=ASGITransport(app=smtp_admin.app), base_url="http://test") as client:
        # When one request lists 101 addresses.
        refused = await client.post("/api/enterprise/invite-users", json={"emails": emails})

        # Then it is refused before anything is queued.
        assert refused.status_code == 422, refused.text
        invite_route.assert_not_awaited()

        # And 100 addresses are queued by one write.
        accepted = await client.post("/api/enterprise/invite-users", json={"emails": emails[:100]})

    assert accepted.status_code == 200, accepted.text
    [batch] = invite_route.await_args_list
    assert len(batch.args[0]) == 100


async def test_queued_invitation_link_keeps_the_code_in_the_transfer_fragment():
    # When the worker builds the message of a queued invitation.
    subject, body = await invitation_email_worker.invitation_message(queued_attempt())

    # Then opening the URL uses the code-aware transfer flow on the original public base, without a query.
    [url] = re.findall(r"https://\S+", body)
    link = urlsplit(url)
    assert (link.scheme, link.netloc, link.path, link.query) == ("https", "app.example.com", "/transfer", "")
    assert link.fragment == "code=CODE-123"
    assert subject == "Ada Admin invited you to join Acme on MaraClaw"


@pytest.mark.parametrize(
    ("display_name", "email", "inviter"),
    [("Ada Admin", "ada@example.com", "Ada Admin"), ("", "ada@example.com", "ada@example.com"), (None, None, "Admin")],
)
async def test_the_inviter_falls_back_to_their_address_and_then_to_admin(
    display_name: str | None, email: str | None, inviter: str
):
    attempt = queued_attempt(inviter_display_name=display_name, inviter_email=email)

    subject, _body = await invitation_email_worker.invitation_message(attempt)

    assert subject == f"{inviter} invited you to join Acme on MaraClaw"


@pytest.mark.parametrize("ttl", [0, -1, 337])
def test_ttl_outside_one_to_336_hours_is_rejected(ttl: int):
    with pytest.raises(ValidationError):
        _ = InvitationCodeCreate(email="a@example.com", ttl_hours=ttl)
    with pytest.raises(ValidationError):
        _ = UserInviteRequest(emails=["a@example.com"], ttl_hours=ttl)


def test_ttl_defaults_to_the_14_day_maximum():
    assert InvitationCodeCreate(email="a@example.com").ttl_hours == 336
    assert UserInviteRequest(emails=["a@example.com"]).ttl_hours == 336


@pytest.mark.parametrize("email", [None, "", "   ", "nope"])
def test_generated_codes_need_a_valid_recipient(email: str | None):
    with pytest.raises(ValidationError):
        _ = InvitationCodeCreate.model_validate({"email": email})
    with pytest.raises(ValidationError):
        _ = InvitationCodeCreate.model_validate({})


def test_generated_codes_are_single_use():
    with pytest.raises(ValidationError):
        _ = InvitationCodeCreate(email="a@example.com", max_uses=2)


@pytest.mark.parametrize("emails", [[""], ["nope"]])
def test_emailed_invitations_need_valid_recipients(emails: list[str]):
    with pytest.raises(ValidationError):
        _ = UserInviteRequest(emails=emails)


def test_recipient_normalization_is_case_and_whitespace_insensitive():
    assert normalize_invite_email("  New.Hire@Example.COM ") == "new.hire@example.com"
    assert normalize_invite_email("   ") is None


@pytest.mark.parametrize(
    ("fields", "status"),
    [
        ({}, "active"),
        ({"used_count": 1}, "used"),
        ({"is_active": False}, "revoked"),
        ({"is_active": False, "used_count": 1}, "revoked"),
        ({"expires_at": NOW - timedelta(seconds=1)}, "expired"),
        ({"expires_at": NOW}, "expired"),
        ({"used_count": 1, "expires_at": NOW - timedelta(days=1)}, "used"),
    ],
)
def test_status_is_derived_from_lifecycle_state(fields: dict[str, object], status: str):
    base = InvitationCodeRecord(
        id=uuid4(), code="c", expires_at=NOW + timedelta(hours=1), invited_email="a@example.com"
    )
    invitation = replace(base, **fields)
    assert invitation_status(invitation, NOW) == status


def test_invitation_template_variables_are_all_declared():
    template = system_email_service.DEFAULT_EMAIL_TEMPLATES["company_invitation"]
    used = set(re.findall(r"{{(\w+)}}", template["subject"] + template["body"]))
    assert used <= set(system_email_service.EMAIL_TEMPLATE_VARIABLES["company_invitation"])
    assert {"invite_code", "expires_at"} <= used


@pytest.mark.parametrize("custom", [False, True])
async def test_invitation_email_always_carries_code_and_expiry(monkeypatch: pytest.MonkeyPatch, custom: bool):
    # Given a custom template that knows nothing about the new variables, or the default template.
    captured: dict[str, str] = {}

    async def render(key: str, variables: dict[str, str]) -> tuple[str, str]:
        captured.update(variables)
        return ("Subject", "Join us: " + variables["invite_url"] if custom else "Code {{x}}")

    monkeypatch.setattr(invitation_email_worker, "render_email_template", render)

    # When the queued invitation's message is built.
    _subject, body = await invitation_email_worker.invitation_message(queued_attempt())

    # Then the template receives the code and expiry, and the body states the expiry either way.
    assert (captured["invite_code"], captured["expires_at"]) == ("CODE-123", "2026-11-07 09:30 UTC")
    assert captured["invite_url"] == "https://app.example.com/transfer#code=CODE-123"
    assert "2026-11-07 09:30 UTC" in body
