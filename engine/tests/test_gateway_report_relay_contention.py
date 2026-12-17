from contextlib import asynccontextmanager
from datetime import timedelta

import anyio
import pytest
from psycopg.errors import DeadlockDetected, LockNotAvailable

from app.db.errors import DbError, map_psycopg_error
from app.services import gateway_report_relay as relay, gateway_report_relay_identity as identity
from app.services.channels.types import im_provider_key
from app.services.gateway_report_slots import DeliverySlots
from gateway_report_relay_fakes import RelayStore

CEILING = 3


@pytest.mark.parametrize("boundary", ["identity_deadlock", "provider_55p03"])
async def test_other_failures_keep_provider_backoff(monkeypatch: pytest.MonkeyPatch, boundary: str) -> None:
    # Given a sixth attempt failing outside the narrowly typed identity NOWAIT outcome.
    store = RelayStore()
    store.install(monkeypatch)
    row = store.intent("im")
    row.attempts = 5

    class IdentityRead:
        async def fetchone(self, _query: str, _params: object) -> None:
            raise map_psycopg_error(DeadlockDetected("synthetic deadlock"))

    @asynccontextmanager
    async def session():
        yield IdentityRead()

    match boundary:
        case "identity_deadlock":
            monkeypatch.setattr(identity.gateway_message_dao, "session", session)
            monkeypatch.setattr(relay, "_lock_identity", identity.lock_identity)
        case "provider_55p03":
            store.send_error = map_psycopg_error(LockNotAvailable("synthetic provider failure"))
        case _:
            raise AssertionError(boundary)
    # When the relay receives a deadlock at acquisition or a lock error from a provider.
    await relay.relay_batch(store.clock)
    # Then it preserves cumulative provider backoff and never checkpoints a failed delivery.
    current = store.rows[row.id]
    assert current.available_at == store.now + timedelta(seconds=32)
    assert current.attempts == 6
    assert current.next_chunk == 0
    assert current.delivered_at is None


async def test_failed_claim_returns_every_slot_and_charges_no_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given a relay with a due slack row and a database that rejects the claim.
    store = RelayStore()
    store.install(monkeypatch)
    _ = store.intent("im")
    slots = DeliverySlots(relay.MAX_IN_FLIGHT)

    async def rejected(**_kwargs: object) -> list[object]:
        raise DbError("database unavailable")

    monkeypatch.setattr(store, "claim_batch", rejected)
    # When the claim fails.
    async with anyio.create_task_group() as tasks:
        with pytest.raises(DbError):
            _ = await relay._claim_into(tasks, slots, store.clock, lambda: None)
    # Then all slots are back and no provider is charged.
    assert await slots.reserve() == relay.MAX_IN_FLIGHT
    assert set(slots.provider_free(CEILING).values()) == {CEILING}


@pytest.mark.parametrize(
    ("charged", "moved_to", "moved_at"),
    [
        ("slack", "telegram", "before_delivery"),
        ("slack", "telegram", "identity_lock"),
        ("web", "slack", "before_delivery"),
    ],
)
async def test_session_moved_to_another_provider_after_the_claim_sends_nothing_and_frees_the_charged_bucket(
    monkeypatch: pytest.MonkeyPatch, charged: str, moved_to: str, moved_at: str
) -> None:
    # Given a claim charged to the provider its session had at claim time, or to none for a session without one.
    store = RelayStore()
    store.install(monkeypatch)
    session = store.session_on(charged)
    row = store.intent("im", session=session)
    slots = DeliverySlots(relay.MAX_IN_FLIGHT)

    def move() -> None:
        session.source_channel = moved_to

    if moved_at == "identity_lock":
        store.on_lock = move
    async with anyio.create_task_group() as tasks:
        claims = await relay._claim_into(tasks, slots, store.clock, lambda: None)
        assert [claim.provider_key for claim in claims] == [im_provider_key(charged)]
        if moved_at == "before_delivery":
            move()
    # Then no provider got traffic, the delivery is retried later, and the bucket the lease was charged to is free.
    assert not store.sent_by
    assert not store.sends
    retried = store.rows[row.id]
    assert (retried.attempts, retried.delivered_at, retried.claim_token) == (1, None, None)
    assert retried.available_at is not None
    assert retried.available_at > store.now
    assert set(slots.provider_free(CEILING).values()) == {CEILING}
    assert await slots.reserve() == relay.MAX_IN_FLIGHT
    slots.give_back(relay.MAX_IN_FLIGHT)
    # When the retry is due, a fresh claim is charged to the provider the session has now and delivers through it.
    store.now = retried.available_at
    async with anyio.create_task_group() as tasks:
        later = await relay._claim_into(tasks, slots, store.clock, lambda: None)
        assert [claim.provider_key for claim in later] == [moved_to]
    assert store.sent_by == {moved_to: 1}
    assert store.rows[row.id].delivered_at == store.now
    assert set(slots.provider_free(CEILING).values()) == {CEILING}
