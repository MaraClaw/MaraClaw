import asyncio
import smtplib
import threading
from dataclasses import replace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient, Response
from tests.tenant_email_fixtures import HeldResolver, SMTPAdmin, during_dns, smtp_admin
from tests.thread_lane_fixtures import ParkedThread

from app.core.domain.users import UserRole
from app.core.json_types import JsonObject

__all__ = ["smtp_admin"]

from app.core.email import SMTPHandoff
from app.core.thread_lanes import ThreadLane
from app.core.thread_slots import SlotsBusyError
from app.records.identity import IdentityRecord
from app.schemas.tenant_email import TenantEmailUpdate
from app.services import email_config, system_email_service, tenant_email_admin

BASE = "/api/enterprise/tenant-email"
COMPLETE = {"enabled": True, "smtp_host": "smtp.example.com", "from_address": "org@example.com"}
BUSY = "SMTP test capacity is full. Try again later."
FAILED = "SMTP test failed. Check the saved host, port, TLS mode and credentials."


@pytest.mark.parametrize(("method", "suffix"), [("GET", ""), ("PUT", ""), ("DELETE", ""), ("POST", "/test")])
@pytest.mark.parametrize(
    "condition", ["member", "foreign", "foreign_pa", "additional_oa", "additional_pa", "force_change"]
)
async def test_rbac_rejects_forbidden_requests(smtp_admin: SMTPAdmin, method: str, suffix: str, condition: str):
    # Given a forbidden principal or target selection.
    query = ""
    if condition == "member":
        smtp_admin.actor.role = UserRole.MEMBER
    elif condition in ("foreign", "foreign_pa"):
        query = f"?tenant_id={uuid4()}"
        if condition == "foreign_pa":
            smtp_admin.actor.role = UserRole.PLATFORM_ADMIN
    elif condition in ("additional_oa", "additional_pa"):
        smtp_admin.actor.is_genesis = False
        smtp_admin.actor.role = UserRole.PLATFORM_ADMIN if condition == "additional_pa" else UserRole.ORG_ADMIN
    else:
        assert smtp_admin.actor.identity is not None
        smtp_admin.actor.identity.must_change_password = True
    # When the public HTTP endpoint is called.
    async with AsyncClient(transport=ASGITransport(app=smtp_admin.app), base_url="http://test") as client:
        result = await client.request(method, BASE + suffix + query, json={} if method == "PUT" else None)
    # Then no configuration is written or test audited.
    assert result.status_code == 403
    assert smtp_admin.saved == {}
    assert smtp_admin.audits == []


async def test_get_returns_exact_empty_draft_contract(smtp_admin: SMTPAdmin):
    # Given an organization without any usable transport, when read through HTTP.
    async with AsyncClient(transport=ASGITransport(app=smtp_admin.app), base_url="http://test") as client:
        result = await client.get(BASE)
    # Then safe defaults are complete and secrets are absent.
    assert result.json() == {
        "enabled": False,
        "from_address": "",
        "from_name": "",
        "smtp_host": "",
        "smtp_port": 465,
        "smtp_username": "",
        "smtp_ssl": True,
        "smtp_timeout_seconds": 15,
        "has_password": False,
        "effective_source": "none",
    }


@pytest.mark.parametrize("system_slug", ["maraclaw", "kabers"])
@pytest.mark.parametrize("method", ["GET", "PUT", "DELETE", "POST"])
async def test_system_org_boundary(smtp_admin: SMTPAdmin, system_slug: str, method: str, monkeypatch):
    # Given the own genesis admin in either system organization.
    row = next(row for row in smtp_admin.tenants.values() if row.slug == system_slug)
    smtp_admin.actor.tenant_id = row.id
    smtp_admin.saved[row.id] = email_config.stored_settings(
        TenantEmailUpdate.model_validate({**COMPLETE, "password": "credential"}), {}, public_only=True
    )
    send = Mock()
    monkeypatch.setattr(system_email_service, "_send_email_with_config_sync", send)
    # When the OA reads, edits, deletes or tests their own settings.
    async with AsyncClient(transport=ASGITransport(app=smtp_admin.app), base_url="http://test") as client:
        result = await client.request(
            method, BASE + ("/test" if method == "POST" else ""), json={} if method == "PUT" else None
        )
    # Then neither system slug grants or removes membership-scoped privileges.
    assert result.status_code == (204 if method == "DELETE" else 200)
    assert "credential" not in result.text


@pytest.mark.parametrize("password", [None, "", "replacement"])
async def test_put_preserves_or_replaces_encrypted_password(smtp_admin: SMTPAdmin, password: str | None):
    # Given a saved secret and an omitted/null/blank/new password update.
    tenant_id = smtp_admin.tenant_id
    smtp_admin.saved[tenant_id] = email_config.stored_settings(
        TenantEmailUpdate.model_validate({**COMPLETE, "password": "original"}), {}, public_only=True
    )
    payload = {**COMPLETE, "password": password}
    # When the organization saves via HTTP.
    async with AsyncClient(transport=ASGITransport(app=smtp_admin.app), base_url="http://test") as client:
        result = await client.put(BASE, json=payload)
    # Then the credential remains encrypted and absent from response and audit.
    assert result.status_code == 200
    assert result.json()["has_password"] is True
    assert result.json()["effective_source"] == "tenant"
    assert email_config.load_settings(smtp_admin.saved[tenant_id]).password == (password or "original")
    assert smtp_admin.saved[tenant_id]["password"] not in ("original", "replacement")
    assert "password" not in result.json()
    assert "original" not in repr(smtp_admin.audits)
    assert "replacement" not in repr(smtp_admin.audits)


@pytest.mark.parametrize("method", ["GET", "PUT", "DELETE", "POST"])
@pytest.mark.parametrize("change", [{"role": "member"}, {"is_genesis": False}, {"tenant_id": uuid4()}])
async def test_all_actions_recheck_fresh_actor(smtp_admin: SMTPAdmin, method: str, change):
    # Given a principal whose authorization changed after authentication.
    smtp_admin.fresh = replace(smtp_admin.actor, **change)
    # When any operation reloads the principal.
    async with AsyncClient(transport=ASGITransport(app=smtp_admin.app), base_url="http://test") as client:
        result = await client.request(
            method, BASE + ("/test" if method == "POST" else ""), json={} if method == "PUT" else None
        )
    # Then stale privilege cannot read, write or test.
    assert result.status_code == 403
    assert smtp_admin.audits == []


async def test_own_genesis_pa_defaults_to_own_membership(smtp_admin: SMTPAdmin):
    # Given a genesis platform administrator without an explicit target.
    smtp_admin.actor.role = UserRole.PLATFORM_ADMIN
    # When their isolated SMTP settings are requested.
    async with AsyncClient(transport=ASGITransport(app=smtp_admin.app), base_url="http://test") as client:
        result = await client.get(BASE)
    # Then own-membership defaults apply to PA exactly as to OA.
    assert result.status_code == 200
    assert result.json()["effective_source"] == "none"


async def test_test_uses_disabled_saved_config_and_current_admin_only(smtp_admin: SMTPAdmin, monkeypatch):
    # Given distinct platform settings and a disabled tenant transport.
    smtp_admin.configure_maraclaw()
    smtp_admin.saved[smtp_admin.tenant_id] = email_config.stored_settings(
        TenantEmailUpdate.model_validate({**COMPLETE, "enabled": False}), {}, public_only=True
    )
    send = Mock()
    monkeypatch.setattr(system_email_service, "_send_email_with_config_sync", send)
    # When an arbitrary recipient/body is supplied to the bodyless test endpoint.
    async with AsyncClient(transport=ASGITransport(app=smtp_admin.app), base_url="http://test") as client:
        result = await client.post(
            BASE + "/test", json={"email": "victim@example.com", "smtp_host": "evil.example.com"}
        )
    # Then only the saved tenant host and current admin recipient are used.
    assert result.status_code == 200
    assert send.call_args.args[0].smtp_host == "smtp.example.com"
    assert send.call_args.args[1] == "admin@example.com"
    assert send.call_args.args[0].public_only is True


async def test_test_sends_on_the_smtp_test_lane(smtp_admin: SMTPAdmin, monkeypatch):
    # Given a saved tenant transport and a send that records the thread it runs on
    smtp_admin.saved[smtp_admin.tenant_id] = email_config.stored_settings(
        TenantEmailUpdate.model_validate(COMPLETE), {}, public_only=True
    )
    threads: list[str] = []
    monkeypatch.setattr(
        system_email_service,
        "_send_email_with_config_sync",
        lambda *_args, **_kwargs: threads.append(threading.current_thread().name),
    )
    # When the organization tests its SMTP settings.
    async with AsyncClient(transport=ASGITransport(app=smtp_admin.app), base_url="http://test") as client:
        result = await client.post(BASE + "/test")
    # Then the one send ran on a test lane thread, not a system email or shared pool one, and the answer is unchanged.
    assert result.status_code == 200
    assert result.json() == {"message": "Test email sent to your administrator email address"}
    assert [name.startswith("smtp-test-lane") for name in threads] == [True]


async def test_test_never_falls_back_to_platform(smtp_admin: SMTPAdmin, monkeypatch):
    # Given working platform SMTP but no saved tenant transport.
    smtp_admin.configure_maraclaw()
    send = Mock()
    monkeypatch.setattr(system_email_service, "_send_email_with_config_sync", send)
    # When test is requested, then return an actionable error without platform delivery.
    async with AsyncClient(transport=ASGITransport(app=smtp_admin.app), base_url="http://test") as client:
        result = await client.post(BASE + "/test")
    assert result.status_code == 400
    send.assert_not_called()


@pytest.mark.parametrize("method", ["PUT", "POST"])
async def test_non_pa_host_guard_cannot_use_pa_private_relay(smtp_admin: SMTPAdmin, method: str, monkeypatch):
    # Given a private relay previously saved by a platform administrator.
    from app.core.outbound_policy import OutboundPolicyError

    smtp_admin.saved[smtp_admin.tenant_id] = email_config.stored_settings(
        TenantEmailUpdate.model_validate(COMPLETE), {}, public_only=False
    )
    monkeypatch.setattr(
        tenant_email_admin, "resolve_public_addresses", Mock(side_effect=OutboundPolicyError("private"))
    )
    # When an OA edits or tests that config, then public-host authorization is reapplied.
    async with AsyncClient(transport=ASGITransport(app=smtp_admin.app), base_url="http://test") as client:
        result = await client.request(
            method, BASE + ("/test" if method == "POST" else ""), json=COMPLETE if method == "PUT" else None
        )
    assert result.status_code == 422
    assert smtp_admin.audits == []


def client_for(admin: SMTPAdmin) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=admin.app), base_url="http://test")


def save_transport(admin: SMTPAdmin, password: str | None = None) -> None:
    admin.saved[admin.tenant_id] = email_config.stored_settings(
        TenantEmailUpdate.model_validate({**COMPLETE, "password": password}), {}, public_only=True
    )


async def call(client: AsyncClient, method: str) -> Response:
    return await client.request(
        method, BASE + ("/test" if method == "POST" else ""), json=COMPLETE if method == "PUT" else None
    )


class Relay:
    """Stands in for the SMTP send: counts each attempt and stops it where the test says."""

    def __init__(
        self, *, payload_started: bool = False, accepted: bool = False, error: Exception | None = None
    ) -> None:
        self.attempts: int = 0
        self._payload_started, self._accepted, self._error = payload_started, accepted, error

    def __call__(self, *_args: object, handoff: SMTPHandoff, **_kwargs: object) -> None:
        self.attempts += 1
        handoff.payload_started, handoff.accepted = self._payload_started, self._accepted
        if self._error is not None:
            raise self._error


@pytest.mark.parametrize("method", ["PUT", "POST"])
async def test_a_slow_dns_lookup_holds_no_transaction(
    smtp_admin: SMTPAdmin, monkeypatch: pytest.MonkeyPatch, method: str
):
    # Given a saved transport, a send that succeeds and a lookup that stays outstanding.
    save_transport(smtp_admin)
    resolver = HeldResolver()
    monkeypatch.setattr(tenant_email_admin, "resolve_public_addresses", resolver)
    monkeypatch.setattr(system_email_service, "_send_email_with_config_sync", Mock())
    open_transactions: list[int] = []

    async def note_transactions() -> None:
        open_transactions.append(smtp_admin.connections)

    # When the organization saves or tests while the lookup is outstanding.
    async with client_for(smtp_admin) as client:
        result = await during_dns(resolver, call(client, method), note_transactions)

    # Then no transaction, so no tenant or user lock, was open during the wait, and the request still completed.
    assert open_transactions == [0]
    assert (result.status_code, resolver.asked) == (200, [("smtp.example.com", 465)])


async def test_a_slow_smtp_send_holds_no_transaction_and_follows_the_committed_audit(
    smtp_admin: SMTPAdmin, monkeypatch: pytest.MonkeyPatch
):
    # Given a saved transport and an SMTP send that parks, noting what was open and audited when it began.
    save_transport(smtp_admin)
    parked, at_send = ParkedThread(), []

    def send(*_args: object, **_kwargs: object) -> None:
        at_send.append((smtp_admin.connections, [audit["action"] for audit in smtp_admin.audits]))
        parked.run()

    monkeypatch.setattr(system_email_service, "_send_email_with_config_sync", send)

    # When the organization tests while the send is outstanding.
    async with client_for(smtp_admin) as client:
        request = asyncio.ensure_future(client.post(BASE + "/test"))
        try:
            await asyncio.wait_for(parked.entered.wait(), 5)
            open_transactions = smtp_admin.connections
        finally:
            parked.release.set()
        result = await asyncio.wait_for(request, 5)

    # Then the transaction had committed its audit and ended before the send began, and none was open during it.
    assert (open_transactions, at_send, result.status_code) == (0, [(0, ["tenant_email.test"])], 200)


@pytest.mark.parametrize("method", ["PUT", "POST"])
@pytest.mark.parametrize(
    "change",
    [{"is_active": False}, {"is_genesis": False}, {"role": UserRole.MEMBER}],
    ids=["deactivated", "not_genesis", "demoted"],
)
async def test_revocation_during_dns_commits_nothing_and_sends_nothing(
    smtp_admin: SMTPAdmin, monkeypatch: pytest.MonkeyPatch, method: str, change: dict[str, object]
):
    # Given a saved transport with a secret, and a lookup that stays outstanding.
    save_transport(smtp_admin, "secret")
    saved = dict(smtp_admin.saved[smtp_admin.tenant_id])
    resolver, send = HeldResolver(), Mock()
    monkeypatch.setattr(tenant_email_admin, "resolve_public_addresses", resolver)
    monkeypatch.setattr(system_email_service, "_send_email_with_config_sync", send)

    async def revoke() -> None:
        smtp_admin.fresh = replace(smtp_admin.actor, **change)

    # When the administrator's authority is revoked while the lookup is outstanding.
    async with client_for(smtp_admin) as client:
        result = await during_dns(resolver, call(client, method), revoke)

    # Then the stale decision is refused: nothing is written, audited or sent.
    assert result.status_code == 403
    assert (smtp_admin.saved, smtp_admin.audits) == ({smtp_admin.tenant_id: saved}, [])
    send.assert_not_called()


@pytest.mark.parametrize(
    ("change", "status"),
    [({"smtp_host": "other.example.com"}, 409), ({"smtp_port": 587}, 409), (None, 400)],
    ids=["host", "port", "deleted"],
)
async def test_a_transport_changed_during_dns_is_never_sent_to(
    smtp_admin: SMTPAdmin, monkeypatch: pytest.MonkeyPatch, change: JsonObject | None, status: int
):
    # Given a saved transport, and a lookup that stays outstanding.
    save_transport(smtp_admin)
    resolver, send = HeldResolver(), Mock()
    monkeypatch.setattr(tenant_email_admin, "resolve_public_addresses", resolver)
    monkeypatch.setattr(system_email_service, "_send_email_with_config_sync", send)

    async def alter() -> None:
        if change is None:
            _ = smtp_admin.saved.pop(smtp_admin.tenant_id)
        else:
            smtp_admin.saved[smtp_admin.tenant_id] = {**smtp_admin.saved[smtp_admin.tenant_id], **change}

    # When another administrator changes or removes the host or port while the lookup is outstanding.
    async with client_for(smtp_admin) as client:
        result = await during_dns(resolver, call(client, "POST"), alter)

    # Then the host that was checked is not the one in use, so the test is refused before any audit or send.
    assert result.status_code == status
    assert smtp_admin.audits == []
    send.assert_not_called()


@pytest.mark.parametrize("method", ["PUT", "POST"])
async def test_a_platform_administrator_demoted_before_the_locks_is_held_to_the_public_only_policy(
    smtp_admin: SMTPAdmin, monkeypatch: pytest.MonkeyPatch, method: str
):
    # Given a platform administrator, a private relay saved without the public-only policy (so no lookup was needed),
    # and the lock acquisition held back.
    smtp_admin.actor.role = UserRole.PLATFORM_ADMIN
    smtp_admin.saved[smtp_admin.tenant_id] = email_config.stored_settings(
        TenantEmailUpdate.model_validate(COMPLETE), {}, public_only=False
    )
    saved = dict(smtp_admin.saved[smtp_admin.tenant_id])
    entered, release, send = asyncio.Event(), asyncio.Event(), Mock()

    async def hold_locks(*_args: object, **_kwargs: object) -> None:
        entered.set()
        await release.wait()

    monkeypatch.setattr(tenant_email_admin, "lock_tenants", hold_locks)
    monkeypatch.setattr(system_email_service, "_send_email_with_config_sync", send)

    # When the administrator is demoted to organization administrator while the request waits for its locks.
    async with client_for(smtp_admin) as client:
        request = asyncio.ensure_future(call(client, method))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            smtp_admin.fresh = replace(smtp_admin.actor, role=UserRole.ORG_ADMIN)
        finally:
            release.set()
        result = await asyncio.wait_for(request, 5)

    # Then the host nobody resolved is refused as stale: nothing is written, audited or sent.
    assert result.status_code == 409
    assert (smtp_admin.saved, smtp_admin.audits) == ({smtp_admin.tenant_id: saved}, [])
    send.assert_not_called()


@pytest.mark.parametrize(
    ("email", "status", "sent_to", "audited"),
    [("moved@example.com", 200, ["moved@example.com"], ["tenant_email.test"]), (None, 400, [], [])],
    ids=["moved", "removed"],
)
async def test_the_recipient_is_read_again_after_dns(
    smtp_admin: SMTPAdmin,
    monkeypatch: pytest.MonkeyPatch,
    email: str | None,
    status: int,
    sent_to: list[str],
    audited: list[str],
):
    # Given a saved transport, and a lookup that stays outstanding.
    save_transport(smtp_admin)
    resolver, send = HeldResolver(), Mock()
    monkeypatch.setattr(tenant_email_admin, "resolve_public_addresses", resolver)
    monkeypatch.setattr(system_email_service, "_send_email_with_config_sync", send)

    async def change_address() -> None:
        smtp_admin.fresh = replace(smtp_admin.actor, identity=IdentityRecord(id=uuid4(), email=email))

    # When the administrator's address changes while the lookup is outstanding.
    async with client_for(smtp_admin) as client:
        result = await during_dns(resolver, call(client, "POST"), change_address)

    # Then the committed address receives the test, or no test is sent when it is gone.
    assert result.status_code == status
    assert [attempt.args[1] for attempt in send.call_args_list] == sent_to
    assert [audit["action"] for audit in smtp_admin.audits] == audited


async def test_a_password_rotated_during_dns_is_the_one_a_save_keeps(
    smtp_admin: SMTPAdmin, monkeypatch: pytest.MonkeyPatch
):
    # Given a saved secret, and a lookup that stays outstanding.
    save_transport(smtp_admin, "original")
    resolver = HeldResolver()
    monkeypatch.setattr(tenant_email_admin, "resolve_public_addresses", resolver)

    async def rotate() -> None:
        save_transport(smtp_admin, "rotated")

    # When another administrator rotates the secret while a save without a password waits for the lookup.
    async with client_for(smtp_admin) as client:
        result = await during_dns(resolver, client.put(BASE, json={**COMPLETE, "password": None}), rotate)

    # Then the save keeps the secret saved at commit, and neither secret reaches the audit.
    assert result.status_code == 200
    assert email_config.load_settings(smtp_admin.saved[smtp_admin.tenant_id]).password == "rotated"
    assert "original" not in repr(smtp_admin.audits)
    assert "rotated" not in repr(smtp_admin.audits)


async def test_a_full_test_lane_refuses_before_any_send_with_the_exact_busy_answer(
    smtp_admin: SMTPAdmin, monkeypatch: pytest.MonkeyPatch
):
    # Given a test lane whose only thread is parked inside another test, and no place to wait.
    save_transport(smtp_admin)
    lane, parked, send = ThreadLane(1, name="smtp-test-lane", max_waiters=0), ParkedThread(), Mock()
    monkeypatch.setattr(system_email_service, "SMTP_TEST_LANE", lane)
    monkeypatch.setattr(system_email_service, "_send_email_with_config_sync", send)
    occupied = asyncio.create_task(lane.run(parked.run))
    try:
        await asyncio.wait_for(parked.entered.wait(), 5)

        # When the organization tests.
        async with client_for(smtp_admin) as client:
            result = await client.post(BASE + "/test")
    finally:
        parked.release.set()
        await asyncio.wait_for(occupied, 5)

    # Then it is told to try again later with the exact detail, and no send started.
    assert (result.status_code, result.json()) == (503, {"detail": BUSY})
    assert result.headers["Retry-After"] == str(SlotsBusyError.retry_after_seconds)
    send.assert_not_called()


@pytest.mark.parametrize(
    "relay",
    [
        Relay(payload_started=True, error=smtplib.SMTPDataError(554, b"refused")),
        Relay(error=smtplib.SMTPAuthenticationError(535, b"bad credentials")),
        Relay(error=ConnectionRefusedError("refused")),
    ],
    ids=["data_refused", "credentials_refused", "relay_unreachable"],
)
async def test_an_smtp_failure_keeps_the_400_answer_and_is_attempted_once(
    smtp_admin: SMTPAdmin, monkeypatch: pytest.MonkeyPatch, relay: Relay
):
    # Given a saved transport whose relay fails before it has the message or refuses it.
    save_transport(smtp_admin)
    monkeypatch.setattr(system_email_service, "_send_email_with_config_sync", relay)

    # When the organization tests.
    async with client_for(smtp_admin) as client:
        result = await client.post(BASE + "/test")

    # Then the answer is the existing 400, and nothing was handed over again.
    assert (result.status_code, result.json(), relay.attempts) == (400, {"detail": FAILED}, 1)


@pytest.mark.parametrize(
    "relay",
    [
        Relay(payload_started=True, error=TimeoutError("no verdict")),
        Relay(payload_started=True, error=ConnectionResetError()),
        Relay(payload_started=True, error=smtplib.SMTPServerDisconnected("connection closed")),
    ],
    ids=["timeout", "reset", "disconnected"],
)
async def test_a_message_that_left_without_a_verdict_is_a_distinct_unconfirmed_answer_and_never_resent(
    smtp_admin: SMTPAdmin, monkeypatch: pytest.MonkeyPatch, relay: Relay
):
    # Given a saved transport whose relay went silent after the message began to leave.
    save_transport(smtp_admin)
    monkeypatch.setattr(system_email_service, "_send_email_with_config_sync", relay)

    # When the organization tests.
    async with client_for(smtp_admin) as client:
        result = await client.post(BASE + "/test")

    # Then the answer is neither the busy refusal nor the failure, and the message was handed over only once.
    assert result.status_code == 502
    assert result.json()["detail"] not in (BUSY, FAILED)
    assert relay.attempts == 1


async def test_a_message_the_relay_accepted_is_a_success_even_when_the_session_then_fails(
    smtp_admin: SMTPAdmin, monkeypatch: pytest.MonkeyPatch
):
    # Given a relay that accepted the message and then refused the QUIT.
    save_transport(smtp_admin)
    relay = Relay(payload_started=True, accepted=True, error=smtplib.SMTPServerDisconnected("QUIT"))
    monkeypatch.setattr(system_email_service, "_send_email_with_config_sync", relay)

    # When the organization tests.
    async with client_for(smtp_admin) as client:
        result = await client.post(BASE + "/test")

    # Then the test counts as sent, once.
    assert (result.status_code, relay.attempts) == (200, 1)


async def test_a_cancelled_test_keeps_its_lane_slot_and_is_never_sent_again(
    smtp_admin: SMTPAdmin, monkeypatch: pytest.MonkeyPatch
):
    # Given a one-thread test lane without a waiting place, and a send that parks.
    save_transport(smtp_admin)
    monkeypatch.setattr(system_email_service, "SMTP_TEST_LANE", ThreadLane(1, name="smtp-test-lane", max_waiters=0))
    parked, sends = ParkedThread(), []

    def send(_config: object, to: str, *_args: object, **_kwargs: object) -> None:
        sends.append(to)
        parked.run()

    monkeypatch.setattr(system_email_service, "_send_email_with_config_sync", send)
    async with client_for(smtp_admin) as client:
        request = asyncio.ensure_future(client.post(BASE + "/test"))
        await asyncio.wait_for(parked.entered.wait(), 5)

        # When the operator's request is cancelled while the send is outstanding.
        _ = request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request

        # Then the send's thread still holds the slot, so the next test is refused and starts nothing.
        refused = await client.post(BASE + "/test")
        assert (refused.status_code, refused.json()) == (503, {"detail": BUSY})
        assert sends == ["admin@example.com"]

        # And once that thread returns, the message was still sent only once.
        parked.release.set()
        await asyncio.wait_for(parked.finished.wait(), 5)
        assert sends == ["admin@example.com"]
