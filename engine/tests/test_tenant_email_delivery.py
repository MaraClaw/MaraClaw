import asyncio
import smtplib
import threading
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email import message_from_string
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from tests.tenant_email_fixtures import SMTPAdmin, smtp_admin

from app.core.domain.users import UserRole
from app.core.email import SMTPHandoff

__all__ = ["smtp_admin"]

from app.api import enterprise, notification
from app.records.identity import IdentityRecord
from app.records.invitation_delivery import InvitationDeliveryAttempt, InvitationDeliveryOwner, NewInvitationDelivery
from app.records.user import UserRecord
from app.schemas.tenant_email import TenantEmailUpdate
from app.services import email_config, invitation_email_worker as worker, notification_service, system_email_service


def use_tenant_smtp(smtp_admin: SMTPAdmin) -> None:
    smtp_admin.saved[smtp_admin.tenant_id] = email_config.stored_settings(
        TenantEmailUpdate(enabled=True, smtp_host="tenant.example.com", from_address="tenant@example.com"),
        {},
        public_only=True,
    )


def attempt_for(item: NewInvitationDelivery) -> InvitationDeliveryAttempt:
    """The attempt a worker would claim for a queued invitation."""
    owner = InvitationDeliveryOwner(
        invitation_id=uuid4(), attempt=1, claim_token=uuid4(), lease_expires_at=datetime.now(UTC) + timedelta(minutes=3)
    )
    return InvitationDeliveryAttempt(
        owner=owner,
        tenant_id=item.tenant_id,
        company_name="Company",
        code=item.code,
        to_email=item.invited_email,
        expires_at=item.expires_at,
        inviter_display_name="Admin",
        inviter_email="admin@example.com",
        public_base_url=item.public_base_url,
    )


@dataclass
class Ledger:
    """The worker's queue, recording every write instead of reaching PostgreSQL."""

    calls: list[object] = field(default_factory=list)
    claim_limits: list[int] = field(default_factory=list)

    async def claim_due(self, *, limit: int, lease_seconds: int, max_attempts: int, now: datetime) -> list[object]:
        self.claim_limits.append(limit)
        return []

    async def begin_handoff(self, owner: InvitationDeliveryOwner, *, now: datetime) -> str:
        self.calls.append("begin_handoff")
        return "handed_off"

    async def settle(self, owner: InvitationDeliveryOwner, status: str, *, error: str | None, now: datetime) -> bool:
        self.calls.append(("settle", status, error))
        return True

    async def retry(self, owner: InvitationDeliveryOwner, *, error: str, available_at: datetime, now: datetime) -> bool:
        self.calls.append(("retry", error))
        return True


async def test_invitation_preflight_and_queued_delivery_use_same_organization(smtp_admin: SMTPAdmin, monkeypatch):
    # Given separate organization and platform transports, the real invitation route and the worker's delivery.
    use_tenant_smtp(smtp_admin)
    smtp_admin.configure_maraclaw()
    resolve = AsyncMock(wraps=email_config.resolve_email_config_async)
    send = Mock()
    issue_many = AsyncMock()
    ledger = Ledger()
    monkeypatch.setattr(system_email_service, "resolve_email_config_async", resolve)
    monkeypatch.setattr(system_email_service, "_send_email_with_config_sync", send)
    monkeypatch.setattr(worker, "render_email_template", AsyncMock(return_value=("Invitation", "Body")))
    monkeypatch.setattr(worker, "deliveries", ledger)
    monkeypatch.setattr(enterprise, "optional_connection_ctx", lambda: nullcontext())
    monkeypatch.setattr(enterprise.invitation_delivery_dao, "issue_many", issue_many)
    monkeypatch.setattr(
        enterprise.platform_service, "get_public_base_url", AsyncMock(return_value="https://app.example.com")
    )
    # When an invitation is submitted through HTTP and the worker delivers what the request queued.
    async with AsyncClient(transport=ASGITransport(app=smtp_admin.app), base_url="http://test") as client:
        result = await client.post("/api/enterprise/invite-users", json={"emails": ["invitee@example.com"]})
    [batch] = issue_many.await_args_list
    [queued] = batch.args[0]
    await worker.deliver(attempt_for(queued))
    # Then both preflight and actual delivery select only the requesting tenant, and the send is recorded as sent.
    assert result.status_code == 200
    assert [call.args for call in resolve.await_args_list] == [(smtp_admin.tenant_id,), (smtp_admin.tenant_id,)]
    assert send.call_args.args[0].smtp_host == "tenant.example.com"
    assert send.call_args.args[1] == "invitee@example.com"
    assert ledger.calls == ["begin_handoff", ("settle", "sent", None)]


async def test_a_cancelled_invitation_send_keeps_its_thread_counted_and_records_no_outcome(
    smtp_admin: SMTPAdmin, monkeypatch: pytest.MonkeyPatch
):
    # Given tenant SMTP whose message is held inside its thread once its payload began, and a recording queue.
    use_tenant_smtp(smtp_admin)
    loop = asyncio.get_running_loop()
    entered, release = asyncio.Event(), threading.Event()
    texts: list[str] = []

    def held(**kwargs: object) -> None:
        handoff, message = kwargs["handoff"], kwargs["msg_string"]
        assert isinstance(handoff, SMTPHandoff)
        assert isinstance(message, str)
        parts = [part.get_payload(decode=True) for part in message_from_string(message).walk()]
        texts.append("".join(part.decode() for part in parts if isinstance(part, bytes)))
        handoff.payload_started = True
        _ = loop.call_soon_threadsafe(entered.set)
        assert release.wait(timeout=10)
        handoff.accepted = True

    ledger = Ledger()
    monkeypatch.setattr(system_email_service, "send_smtp_email", held)
    monkeypatch.setattr(worker, "deliveries", ledger)
    attempt = attempt_for(
        NewInvitationDelivery(
            code="ORIGINAL-CODE",
            tenant_id=smtp_admin.tenant_id,
            invited_email="invitee@example.com",
            expires_at=datetime.now(UTC) + timedelta(hours=1),
            created_by=smtp_admin.actor.id,
            public_base_url="https://app.example.com",
        )
    )

    # When the delivery is cancelled while SMTP holds the message, and another pass starts meanwhile.
    sending = asyncio.create_task(worker.deliver(attempt))
    await asyncio.wait_for(entered.wait(), 5)
    _ = sending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await sending
    restart = asyncio.create_task(system_email_service.wait_for_abandoned_sends())
    await worker.run_pass()
    await asyncio.sleep(0)

    # Then the caller left at once, its running thread still fills one batch slot and the restart wait, and nothing
    # was settled: the handed-off attempt is left for its lapsed lease to settle uncertain, never to resend.
    assert worker.SENDS.running == 1
    assert ledger.claim_limits == [worker.BATCH_SIZE - 1]
    assert not restart.done()
    assert ledger.calls == ["begin_handoff"]
    assert len(texts) == 1
    assert "https://app.example.com/transfer#code=ORIGINAL-CODE\n" in texts[0]
    # And once the thread returns, its slot and the restart wait are free, and still nothing was settled.
    release.set()
    await asyncio.wait_for(restart, 5)
    assert worker.SENDS.running == 0
    assert ledger.calls == ["begin_handoff"]


@pytest.mark.parametrize(
    ("phase", "failure", "kind", "error"),
    [
        ("connecting", ConnectionRefusedError("private"), "transient", "ConnectionRefusedError"),
        (
            "connecting",
            smtplib.SMTPRecipientsRefused({"to@example.com": (550, b"private")}),
            "permanent",
            "recipient_refused",
        ),
        ("payload", smtplib.SMTPDataError(451, b"private"), "transient", "smtp_451"),
        ("payload", smtplib.SMTPDataError(554, b"private"), "permanent", "smtp_554"),
        ("payload", smtplib.SMTPServerDisconnected("private"), "uncertain", "SMTPServerDisconnected"),
        ("payload", TimeoutError("private"), "uncertain", "TimeoutError"),
        ("accepted", smtplib.SMTPResponseException(500, b"private"), "sent", None),
        ("accepted", None, "sent", None),
    ],
)
async def test_a_handoff_separates_retryable_refusal_terminal_rejection_and_a_lost_verdict(
    monkeypatch: pytest.MonkeyPatch, phase: str, failure: Exception | None, kind: str, error: str | None
):
    # Given a resolved transport whose send gets as far as `phase` and then raises `failure`.
    def smtp(**kwargs: object) -> None:
        handoff = kwargs["handoff"]
        assert isinstance(handoff, SMTPHandoff)
        handoff.payload_started = phase != "connecting"
        handoff.accepted = phase == "accepted"
        if failure is not None:
            raise failure

    monkeypatch.setattr(system_email_service, "send_smtp_email", smtp)
    config = system_email_service.SystemEmailConfig(
        "tenant@example.com", "Company", "tenant.example.com", 587, "", "", False, 15
    )
    message = system_email_service.OutgoingEmail(
        "to@example.com", "Subject", "Body", message_id="<handoff@example.com>"
    )

    # When the message is handed off.
    outcome = await system_email_service.attempt_handoff(config, message, system_email_service.SendThreads())

    # Then only a lost verdict after the payload left is uncertain, and no error code carries the relay's text.
    assert (outcome.kind, outcome.error) == (kind, error)


async def test_an_organization_without_smtp_defers_its_invitation_without_a_handoff(
    smtp_admin: SMTPAdmin, monkeypatch: pytest.MonkeyPatch
):
    # Given a queued invitation of an organization whose SMTP was removed after issuing, and a recording queue.
    ledger = Ledger()
    monkeypatch.setattr(worker, "deliveries", ledger)
    monkeypatch.setattr(system_email_service, "send_smtp_email", lambda **_kwargs: pytest.fail("SMTP without config"))
    queued = NewInvitationDelivery(
        code="CODE",
        tenant_id=smtp_admin.tenant_id,
        invited_email="invitee@example.com",
        expires_at=datetime.now(UTC) + timedelta(hours=1),
        created_by=smtp_admin.actor.id,
        public_base_url="https://app.example.com",
    )

    # When the worker delivers it.
    await worker.deliver(attempt_for(queued))

    # Then it waits for a retry and was never marked as handed off, so it can never be mistaken for an uncertain send.
    assert ledger.calls == [("retry", "not_configured")]


async def test_delete_stops_tenant_delivery_even_with_working_platform(smtp_admin: SMTPAdmin, monkeypatch):
    # Given usable tenant SMTP and a separate usable MaraClaw transport.
    smtp_admin.saved[smtp_admin.tenant_id] = email_config.stored_settings(
        TenantEmailUpdate(enabled=True, smtp_host="tenant.example.com", from_address="tenant@example.com"),
        {},
        public_only=True,
    )
    smtp_admin.configure_maraclaw()
    send = Mock()
    monkeypatch.setattr(system_email_service, "_send_email_with_config_sync", send)
    # When its genesis admin deletes the tenant configuration.
    async with AsyncClient(transport=ASGITransport(app=smtp_admin.app), base_url="http://test") as client:
        response = await client.delete("/api/enterprise/tenant-email")
    # Then subsequent tenant mail has no transport rather than a platform fallback.
    outcome = await system_email_service.attempt_email(
        "recipient@example.com", "Subject", "Body", message_id="<deleted@example.com>", tenant_id=smtp_admin.tenant_id
    )
    assert response.status_code == 204
    assert outcome.kind == "not_configured"
    send.assert_not_called()


async def test_delivery_failure_never_retries_with_platform(smtp_admin: SMTPAdmin, monkeypatch):
    # Given tenant delivery that fails after transport selection.
    smtp_admin.saved[smtp_admin.tenant_id] = email_config.stored_settings(
        TenantEmailUpdate(enabled=True, smtp_host="tenant.example.com", from_address="tenant@example.com"),
        {},
        public_only=True,
    )
    smtp_admin.configure_maraclaw()
    send = Mock(side_effect=smtplib.SMTPDataError(550, b"rejected"))
    monkeypatch.setattr(system_email_service, "_send_email_with_config_sync", send)
    # When the worker attempts this organization's email.
    outcome = await system_email_service.attempt_email(
        "recipient@example.com", "Subject", "Body", message_id="<failed@example.com>", tenant_id=smtp_admin.tenant_id
    )
    # Then the failure is classified without another SMTP attempt.
    assert outcome.kind == "permanent"
    assert send.call_count == 1
    assert send.call_args.args[0].smtp_host == "tenant.example.com"


@pytest.mark.parametrize("configured", [False, True])
async def test_platform_genesis_broadcast_requires_own_maraclaw_smtp(smtp_admin: SMTPAdmin, monkeypatch, configured):
    # Given a MaraClaw genesis PA and optionally configured organization SMTP.
    mara = next(row for row in smtp_admin.tenants.values() if row.slug == "maraclaw")
    smtp_admin.actor.tenant_id = mara.id
    smtp_admin.actor.role = UserRole.PLATFORM_ADMIN
    if configured:
        smtp_admin.configure_maraclaw()
    recipient = UserRecord(
        id=uuid4(), tenant_id=mara.id, identity=IdentityRecord(id=uuid4(), email="member@example.com")
    )
    enqueue = AsyncMock(return_value=1)
    notify = AsyncMock()
    monkeypatch.setattr(notification, "connection_ctx", lambda: nullcontext())
    monkeypatch.setattr(notification, "flush_request_transaction", AsyncMock())
    monkeypatch.setattr(notification.user_dao, "list_active_for_tenant", AsyncMock(return_value=[recipient]))
    monkeypatch.setattr(notification.agent_dao, "list_for_tenant", AsyncMock(return_value=[]))
    monkeypatch.setattr(notification_service, "send_notification", notify)
    monkeypatch.setattr(notification.broadcast_email_dao, "enqueue_many", enqueue)
    monkeypatch.setattr(notification.broadcast_history_dao, "publish", AsyncMock())
    # When the platform genesis submits an email broadcast through HTTP.
    async with AsyncClient(transport=ASGITransport(app=smtp_admin.app), base_url="http://test") as client:
        response = await client.post(
            "/api/notifications/broadcast", json={"title": "News", "body": "Body", "send_email": True}
        )
    # Then a saved MaraClaw transport is required and the queue retains its tenant scope.
    assert response.status_code == (200 if configured else 400)
    if configured:
        assert enqueue.await_args is not None
        assert enqueue.await_args.args[0][0].tenant_id == mara.id
    else:
        enqueue.assert_not_awaited()
        notify.assert_not_awaited()
