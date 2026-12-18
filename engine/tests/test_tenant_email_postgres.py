import asyncio
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from psycopg import AsyncConnection
from tests.broadcast_email_persistence_fixtures import PersistenceDB, broadcast_db, member, tenant
from tests.smtp_sink_fixtures import SMTPSink, smtp_sink
from tests.tenant_email_fixtures import HeldResolver, during_dns
from tests.thread_lane_fixtures import ParkedThread

__all__ = ["broadcast_db", "smtp_sink"]

from app.api import tenant_email
from app.core.security import get_current_user
from app.core.stored_credentials import StoredCredentialError
from app.dao.tenant_email_dao import tenant_email_dao
from app.dao.user_dao import user_dao
from app.db.session import get_connection
from app.records.user import UserRecord
from app.schemas.tenant_email import TenantEmailUpdate
from app.services import email_config, system_email_service, tenant_email_admin

URL = "/api/enterprise/tenant-email"
BODY = {"enabled": True, "smtp_host": "smtp.example.com", "from_address": "relay@example.com"}


async def test_http_saved_disabled_transport_delivers_to_admin_with_real_smtp_and_postgres(
    broadcast_db: PersistenceDB, smtp_sink: SMTPSink
):
    # Given a real administrator membership and SMTP sink on an ephemeral port.
    tenant_id = await tenant(broadcast_db)
    user = await member(broadcast_db, tenant_id)
    await broadcast_db.admin.execute(
        "UPDATE users SET role = 'platform_admin', is_genesis = TRUE WHERE id = %(id)s", {"id": user.id}
    )
    actor = await user_dao.get_with_identity(user.id, fresh=True)
    assert actor is not None
    app = FastAPI()
    app.include_router(tenant_email.router, prefix="/api")
    app.dependency_overrides[get_current_user] = lambda: actor
    url = f"/api/enterprise/tenant-email?tenant_id={tenant_id}"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        saved = await client.put(
            url,
            json={
                "enabled": False,
                "smtp_host": "127.0.0.1",
                "smtp_port": smtp_sink.port,
                "smtp_ssl": False,
                "from_address": "relay@example.com",
                "password": "integration-credential",
            },
        )
        assert saved.status_code == 200
        # When the bodyless test endpoint exercises the saved disabled transport.
        result = await client.post(f"/api/enterprise/tenant-email/test?tenant_id={tenant_id}")
    # Then the actual SMTP message reaches only the loaded admin and storage is encrypted.
    assert result.status_code == 200
    message = smtp_sink.messages.get_nowait()
    assert message["To"] == actor.email
    assert "relay@example.com" in message["From"]
    value = await tenant_email_dao.get(tenant_id)
    assert value["password"] != "integration-credential"
    assert email_config.load_settings(value).password == "integration-credential"
    assert "integration-credential" not in saved.text
    audit = await broadcast_db.admin.fetchone(
        "SELECT changes FROM admin_audit_logs WHERE action = 'tenant_email.update' AND tenant_id = %(id)s",
        {"id": tenant_id},
    )
    assert audit is not None
    assert "integration-credential" not in repr(audit)


async def test_broadcast_attempt_routes_real_tenant_smtp_and_stable_message_id(
    broadcast_db: PersistenceDB, smtp_sink: SMTPSink
):
    # Given scoped persistent SMTP config and a foreign organization with a different host.
    own, foreign = await tenant(broadcast_db), await tenant(broadcast_db)
    await tenant_email_dao.put(
        own,
        email_config.stored_settings(
            TenantEmailUpdate(
                enabled=True,
                smtp_host="127.0.0.1",
                smtp_port=smtp_sink.port,
                smtp_ssl=False,
                from_address="tenant@example.com",
            ),
            {},
            public_only=False,
        ),
    )
    await tenant_email_dao.put(
        foreign,
        email_config.stored_settings(
            TenantEmailUpdate(enabled=True, smtp_host="foreign.example.com", from_address="foreign@example.com"),
            {},
            public_only=False,
        ),
    )
    message_id = f"<{uuid4().hex}@broadcast.example.com>"
    # When a worker attempts tenant email against the real transport.
    result = await system_email_service.attempt_email(
        "recipient@example.com", "Broadcast", "Body", message_id=message_id, tenant_id=own
    )
    # Then scoped delivery and stable message identity survive the real wire adapter.
    assert result.kind == "sent"
    message = smtp_sink.messages.get_nowait()
    assert message["Message-ID"] == message_id
    assert "tenant@example.com" in message["From"]
    assert (await tenant_email_dao.get(foreign))["smtp_host"] == "foreign.example.com"


async def test_identity_delivery_uses_saved_maraclaw_smtp_on_the_wire(broadcast_db: PersistenceDB, smtp_sink: SMTPSink):
    # Given real MaraClaw and KABERs organizations with distinct saved transports.
    mara, kabers = await tenant(broadcast_db), await tenant(broadcast_db)
    await broadcast_db.admin.execute(
        "UPDATE tenants SET slug = 'maraclaw', is_system = TRUE WHERE id = %(id)s", {"id": mara}
    )
    await broadcast_db.admin.execute(
        "UPDATE tenants SET slug = 'kabers', is_system = TRUE WHERE id = %(id)s", {"id": kabers}
    )
    await tenant_email_dao.put(
        mara,
        email_config.stored_settings(
            TenantEmailUpdate(
                enabled=True,
                smtp_host="127.0.0.1",
                smtp_port=smtp_sink.port,
                smtp_ssl=False,
                from_address="maraclaw@example.com",
            ),
            {},
            public_only=False,
        ),
    )
    await tenant_email_dao.put(
        kabers,
        email_config.stored_settings(
            TenantEmailUpdate(enabled=True, smtp_host="kabers.example.com", from_address="kabers@example.com"),
            {},
            public_only=False,
        ),
    )
    # When identity-level mail is sent without an organization argument.
    await system_email_service.send_system_email("identity@example.com", "Verification", "Body")
    # Then delivery uses only the persisted MaraClaw transport and empty display name.
    message = smtp_sink.messages.get_nowait()
    assert message["To"] == "identity@example.com"
    assert message["From"] == "maraclaw@example.com"


@pytest.mark.parametrize("damage", ["tenant", "legacy", "malformed"])
async def test_rejected_smtp_has_metadata_and_replacement_recovery_without_delivery(
    broadcast_db: PersistenceDB, smtp_sink: SMTPSink, damage: str
) -> None:
    own, foreign = await tenant(broadcast_db), await tenant(broadcast_db)
    user = await member(broadcast_db, own)
    await broadcast_db.admin.execute(
        "UPDATE users SET role = 'platform_admin', is_genesis = TRUE WHERE id = %(id)s", {"id": user.id}
    )
    actor = await user_dao.get_with_identity(user.id, fresh=True)
    assert actor is not None
    draft = TenantEmailUpdate(
        enabled=True,
        smtp_host="127.0.0.1",
        smtp_port=smtp_sink.port,
        smtp_ssl=False,
        from_address="relay@example.com",
        password="smtp-secret",
    )
    for company in (own, foreign):
        await tenant_email_dao.put(company, email_config.stored_settings(draft, {}, public_only=False))
    row = await broadcast_db.admin.fetchone(
        "SELECT value->>'password' AS password FROM tenant_settings WHERE tenant_id = %(id)s AND key = 'tenant_email'",
        {"id": foreign},
    )
    assert row is not None
    rejected = (
        row["password"] if damage == "tenant" else ("old-plaintext-secret" if damage == "legacy" else "mcred:v1:YWJj")
    )
    await broadcast_db.admin.execute(
        "UPDATE tenant_settings SET value = jsonb_set(value, '{password}', to_jsonb(%(password)s::text)) WHERE tenant_id = %(id)s AND key = 'tenant_email'",
        {"id": own, "password": rejected},
    )
    with pytest.raises(StoredCredentialError):
        await tenant_email_dao.get(own)
    assert await email_config.saved_transport(own) is None
    assert smtp_sink.messages.empty()
    app = FastAPI()
    app.include_router(tenant_email.router, prefix="/api")
    app.dependency_overrides[get_current_user] = lambda: actor
    url = f"/api/enterprise/tenant-email?tenant_id={own}"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        metadata = await client.get(url)
        assert metadata.status_code == 200
        assert metadata.json()["has_password"] is True
        assert "mcred:" not in metadata.text
        assert "smtp-secret" not in metadata.text
        retained = await client.put(url, json=draft.model_dump(mode="json", exclude={"password"}))
        assert retained.status_code == 200
        with pytest.raises(StoredCredentialError):
            await tenant_email_dao.get(own)
        replacement = await client.put(
            url, json=draft.model_copy(update={"password": "replacement-password"}).model_dump(mode="json")
        )
        assert replacement.status_code == 200
        assert email_config.load_settings(await tenant_email_dao.get(own)).password == "replacement-password"
        deleted = await client.delete(url)
        assert deleted.status_code == 204


async def org_admin(db: PersistenceDB, tenant_id: UUID) -> UserRecord:
    user = await member(db, tenant_id)
    await db.admin.execute("UPDATE users SET role = 'org_admin', is_genesis = TRUE WHERE id = %(id)s", {"id": user.id})
    actor = await user_dao.get_with_identity(user.id, fresh=True)
    assert actor is not None
    return actor


async def save_transport(tenant_id: UUID, *, password: str | None = None, host: str = "smtp.example.com") -> None:
    draft = TenantEmailUpdate(enabled=True, smtp_host=host, from_address="relay@example.com", password=password)
    await tenant_email_dao.put(tenant_id, email_config.stored_settings(draft, {}, public_only=True))


async def take_locks(db: PersistenceDB, tenant_id: UUID, user_id: UUID) -> None:
    """Take the rows the admin service locks in another transaction; fails at once while that service holds them."""
    async with await AsyncConnection.connect(db.conninfo) as other, other.transaction():
        _ = await other.execute("SELECT id FROM tenants WHERE id = %s FOR UPDATE NOWAIT", (tenant_id,))
        _ = await other.execute("SELECT tenant_id FROM users WHERE id = %s FOR UPDATE NOWAIT", (user_id,))


async def audited(db: PersistenceDB, tenant_id: UUID) -> list[str]:
    rows = await db.admin.fetchall(
        "SELECT action FROM admin_audit_logs WHERE tenant_id = %(id)s ORDER BY action", {"id": tenant_id}
    )
    return [str(row["action"]) for row in rows]


def client_for(actor: UserRecord) -> AsyncClient:
    app = FastAPI()
    app.include_router(tenant_email.router, prefix="/api")
    app.dependency_overrides[get_current_user] = lambda: actor
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def call(client: AsyncClient, method: str) -> Response:
    return await client.request(
        method,
        URL + ("/test" if method == "POST" else ""),
        json={**BODY, "from_name": "Changed"} if method == "PUT" else None,
    )


@pytest.mark.parametrize("method", ["PUT", "POST"])
async def test_a_slow_dns_lookup_leaves_the_connection_and_the_locks_to_other_transactions(
    broadcast_db: PersistenceDB, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    # Given an organization administrator with a saved transport, and a lookup that stays outstanding
    tenant_id = await tenant(broadcast_db)
    actor = await org_admin(broadcast_db, tenant_id)
    await save_transport(tenant_id)
    resolver = HeldResolver(observe=lambda: get_connection() is not None)
    monkeypatch.setattr(tenant_email_admin, "resolve_public_addresses", resolver)
    monkeypatch.setattr(system_email_service, "send_smtp_email", lambda **_kwargs: None)

    async def take() -> None:
        await take_locks(broadcast_db, tenant_id, actor.id)

    # When the administrator saves or tests while the lookup is outstanding
    async with client_for(actor) as client:
        result = await during_dns(resolver, call(client, method), take)

    # Then no connection was bound to the request during the wait, another transaction took both locks, and it completed
    assert (resolver.observed, result.status_code) == ([False], 200)


async def test_a_slow_smtp_send_leaves_the_locks_to_other_transactions_and_follows_the_committed_audit(
    broadcast_db: PersistenceDB, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given an organization administrator with a saved transport, and an SMTP send that parks
    tenant_id = await tenant(broadcast_db)
    actor = await org_admin(broadcast_db, tenant_id)
    await save_transport(tenant_id)
    parked, bound = ParkedThread(), []

    def send(**_kwargs: object) -> None:
        bound.append(get_connection() is not None)
        parked.run()

    monkeypatch.setattr(tenant_email_admin, "resolve_public_addresses", AsyncMock(return_value=("8.8.8.8",)))
    monkeypatch.setattr(system_email_service, "send_smtp_email", send)

    # When the administrator tests while the send is outstanding
    async with client_for(actor) as client:
        request = asyncio.ensure_future(call(client, "POST"))
        try:
            await asyncio.wait_for(parked.entered.wait(), 5)
            await take_locks(broadcast_db, tenant_id, actor.id)
            during = await audited(broadcast_db, tenant_id)
        finally:
            parked.release.set()
        result = await asyncio.wait_for(request, 5)

    # Then the send had no connection, the locks were free and the audit was already committed
    assert (result.status_code, bound, during) == (200, [False], ["tenant_email.test"])


@pytest.mark.parametrize("method", ["PUT", "POST"])
async def test_revocation_during_dns_writes_nothing_audits_nothing_and_sends_nothing(
    broadcast_db: PersistenceDB, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    # Given an organization administrator with a saved transport, and a lookup that stays outstanding
    tenant_id = await tenant(broadcast_db)
    actor = await org_admin(broadcast_db, tenant_id)
    await save_transport(tenant_id)
    saved = await tenant_email_dao.get(tenant_id)
    resolver, sent = HeldResolver(), []
    monkeypatch.setattr(tenant_email_admin, "resolve_public_addresses", resolver)
    monkeypatch.setattr(system_email_service, "send_smtp_email", lambda **kwargs: sent.append(kwargs["to_addrs"]))

    async def revoke() -> None:
        # A lock the request still held would stall this update; fail it instead of hanging the test
        await broadcast_db.admin.execute("SET lock_timeout = '2s'")
        try:
            await broadcast_db.admin.execute("UPDATE users SET is_active = FALSE WHERE id = %(id)s", {"id": actor.id})
        finally:
            await broadcast_db.admin.execute("RESET lock_timeout")

    # When the administrator is deactivated while the lookup is outstanding
    async with client_for(actor) as client:
        result = await during_dns(resolver, call(client, method), revoke)

    # Then the stale decision is refused: nothing is written, audited or sent
    assert (result.status_code, sent, await audited(broadcast_db, tenant_id)) == (403, [], [])
    assert await tenant_email_dao.get(tenant_id) == saved


async def test_a_password_rotated_during_dns_is_the_one_a_save_keeps(
    broadcast_db: PersistenceDB, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a saved secret, and a lookup that stays outstanding
    tenant_id = await tenant(broadcast_db)
    actor = await org_admin(broadcast_db, tenant_id)
    await save_transport(tenant_id, password="original-secret")
    resolver = HeldResolver()
    monkeypatch.setattr(tenant_email_admin, "resolve_public_addresses", resolver)

    async def rotate() -> None:
        await save_transport(tenant_id, password="rotated-secret")

    # When another administrator rotates it while a save without a password waits for the lookup
    async with client_for(actor) as client:
        result = await during_dns(resolver, client.put(URL, json={**BODY, "password": None}), rotate)

    # Then the save keeps the secret saved at commit, and neither secret reaches the audit
    assert result.status_code == 200
    assert email_config.load_settings(await tenant_email_dao.get(tenant_id)).password == "rotated-secret"
    audit = await broadcast_db.admin.fetchone(
        "SELECT changes FROM admin_audit_logs WHERE action = 'tenant_email.update' AND tenant_id = %(id)s",
        {"id": tenant_id},
    )
    assert audit is not None
    assert "original-secret" not in repr(audit)
    assert "rotated-secret" not in repr(audit)


async def test_a_host_changed_during_dns_is_never_sent_to(
    broadcast_db: PersistenceDB, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given an organization administrator with a saved transport, and a lookup that stays outstanding
    tenant_id = await tenant(broadcast_db)
    actor = await org_admin(broadcast_db, tenant_id)
    await save_transport(tenant_id)
    resolver, sent = HeldResolver(), []
    monkeypatch.setattr(tenant_email_admin, "resolve_public_addresses", resolver)
    monkeypatch.setattr(system_email_service, "send_smtp_email", lambda **kwargs: sent.append(kwargs["to_addrs"]))

    async def move_host() -> None:
        await save_transport(tenant_id, host="other.example.com")

    # When another administrator saves a different host while the lookup is outstanding
    async with client_for(actor) as client:
        result = await during_dns(resolver, call(client, "POST"), move_host)

    # Then the host that was checked is not the one saved, so the test is refused before any audit or send
    assert (result.status_code, sent, await audited(broadcast_db, tenant_id)) == (409, [], [])
