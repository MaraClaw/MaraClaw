"""POST /start answers 202 and the durable start runs as a tracked background task (real route and PostgreSQL)."""

import asyncio
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, replace
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID

import pytest
from httpx import ASGITransport, AsyncClient

import test_agent_start_postgres as fixtures
from app.api import background_tasks
from app.core.security import create_access_token
from app.dao.agent_start_dao import agent_start_dao
from app.db.connection import DbConnection
from app.main import app
from app.runtime.lifecycle import Runtime
from app.services import agent_start_reconciler as reconciler, guest_readiness
from app.services.agent_setup_lock import setup_workspace_lock
from app.services.agent_start_store import PostgresStartStore
from app.services.guest_admission import reopen_guest_starts, yield_guest_starts
from producer_admission_fixtures import producer_admission
from test_agent_start_retry import retry_metadata
from test_guest_start_safety import Docker
from test_openclaw_update_postgres import agent, member, publish, runs, tenant

db = fixtures.db
start_db = fixtures.start_db
guest_surface = fixtures.guest_surface
__all__ = ["db", "guest_surface", "producer_admission", "start_db"]


class Readiness:
    """Holds the real readiness loop between its probe passes until released."""

    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def between_passes(self, _seconds: float) -> None:
        self.entered.set()
        # Bounded, so a start that holds its request through readiness fails these tests instead of hanging them.
        try:
            await asyncio.wait_for(self.release.wait(), 20)
        except TimeoutError:
            self.release.set()


@dataclass
class Surface:
    client: AsyncClient
    agent_id: UUID
    creator: UUID
    company: UUID
    guest: SimpleNamespace
    starts: list[str]
    readiness: Readiness
    start: Callable[[str], None]


async def settle() -> None:
    await background_tasks.drain_background_tasks(grace_seconds=10)
    background_tasks.start_background_tasks()


async def token_for(user: UUID) -> dict[str, str]:
    return {"Authorization": f"Bearer {await create_access_token(str(user), 'member')}"}


@pytest.fixture
async def surface(
    start_db: DbConnection, guest_surface: tuple[Docker, list[str]], monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Surface]:
    docker, _probes = guest_surface
    company = await tenant(start_db)
    creator = await member(start_db, company)
    agent_id = await agent(start_db, company, creator, status="stopped", container="owned-guest")
    record = await agent_start_dao.eligible(start_db, agent_id)
    assert record is not None
    guest = docker.add(replace(record, container_id="owned-guest"), status="exited")
    starts: list[str] = []

    def start(reference: str) -> None:
        starts.append(reference)
        docker.inspect(reference).state.status = "running"

    monkeypatch.setattr(docker, "start", start, raising=False)
    readiness = Readiness()
    monkeypatch.setattr(guest_readiness, "sleep", readiness.between_passes)
    background_tasks.start_background_tasks()
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://start", headers=await token_for(creator)
    ) as client:
        try:
            yield Surface(client, agent_id, creator, company, guest, starts, readiness, start)
        finally:
            readiness.release.set()
            await settle()


async def agent_status(db: DbConnection, agent_id: UUID) -> object:
    return await db.fetchval("SELECT status FROM agents WHERE id=%(id)s", {"id": agent_id})


async def test_start_answers_202_before_readiness_and_publishes_in_the_background(
    start_db: DbConnection, surface: Surface
) -> None:
    # Given a stopped guest whose readiness wait is held open.
    path = f"/api/agents/{surface.agent_id}/start"
    # When the owner starts it, the answer arrives while readiness is still held.
    response = await asyncio.wait_for(surface.client.post(path), 5)
    assert response.status_code == 202
    assert response.json()["status"] == "stopped"
    await asyncio.wait_for(surface.readiness.entered.wait(), 5)
    operation = await agent_start_dao.get(start_db, surface.agent_id)
    assert operation is not None
    assert operation.state == "pending"
    assert await agent_status(start_db, surface.agent_id) == "stopped"
    # Then, once readiness passes, the background start publishes running and settles the operation.
    surface.readiness.release.set()
    await settle()
    assert await agent_status(start_db, surface.agent_id) == "running"
    assert await agent_start_dao.get(start_db, surface.agent_id) == replace(operation, state="succeeded")
    assert surface.starts == ["owned-guest"]


async def test_second_start_while_running_joins_the_same_operation(start_db: DbConnection, surface: Surface) -> None:
    # Given a background start that holds the lifecycle lock in its readiness wait.
    path = f"/api/agents/{surface.agent_id}/start"
    first = await asyncio.wait_for(surface.client.post(path), 5)
    await asyncio.wait_for(surface.readiness.entered.wait(), 5)
    operation = await agent_start_dao.get(start_db, surface.agent_id)
    # When the owner presses Start again.
    second = await asyncio.wait_for(surface.client.post(path), 5)
    # Then both answers accept the one pending operation, and the guest is started once.
    assert (first.status_code, second.status_code) == (202, 202)
    assert await agent_start_dao.get(start_db, surface.agent_id) == operation
    surface.readiness.release.set()
    await settle()
    assert operation is not None
    assert await agent_start_dao.get(start_db, surface.agent_id) == replace(operation, state="succeeded")
    assert (await retry_metadata(start_db, operation)).attempts == 1
    assert surface.starts == ["owned-guest"]


async def test_racing_starts_create_one_operation_and_start_the_guest_once(
    start_db: DbConnection, surface: Surface
) -> None:
    # Given two Start presses sent at the same time.
    path = f"/api/agents/{surface.agent_id}/start"
    responses = await asyncio.wait_for(asyncio.gather(surface.client.post(path), surface.client.post(path)), 10)
    await asyncio.wait_for(surface.readiness.entered.wait(), 5)
    operation = await agent_start_dao.get(start_db, surface.agent_id)
    surface.readiness.release.set()
    await settle()
    # Then both are accepted and exactly one start ran on the one operation.
    assert [response.status_code for response in responses] == [202, 202]
    assert operation is not None
    assert await agent_start_dao.get(start_db, surface.agent_id) == replace(operation, state="succeeded")
    assert (await retry_metadata(start_db, operation)).attempts == 1
    assert surface.starts == ["owned-guest"]
    assert await agent_status(start_db, surface.agent_id) == "running"


async def test_stop_during_a_background_start_cancels_it_and_stops_the_guest(
    start_db: DbConnection, surface: Surface
) -> None:
    # Given a background start waiting for readiness.
    base = f"/api/agents/{surface.agent_id}"
    assert (await asyncio.wait_for(surface.client.post(f"{base}/start"), 5)).status_code == 202
    await asyncio.wait_for(surface.readiness.entered.wait(), 5)
    # When Stop is pressed: its cancel commits, and the running start still holds the lock.
    stop = await asyncio.wait_for(surface.client.post(f"{base}/stop"), 5)
    assert stop.status_code == 409
    assert stop.json()["detail"]["code"] == "agent_workspace_busy"
    surface.readiness.release.set()
    await settle()
    # Then the start ended at its next poll: cancelled, cleaned up, guest stopped, running never published.
    row = await start_db.fetchone(
        "SELECT o.state,o.cleanup_complete,r.last_failure_code FROM agent_start_operations o "
        "JOIN agent_start_retry_metadata r ON r.operation_id=o.operation_id WHERE o.agent_id=%(id)s",
        {"id": surface.agent_id},
    )
    assert row == {"state": "cancelled", "cleanup_complete": True, "last_failure_code": None}
    assert surface.guest.state.status == "exited"
    assert await agent_status(start_db, surface.agent_id) == "stopped"


@pytest.mark.parametrize(("fault", "code"), [("readiness", "readiness_failed"), ("unexpected", "runtime_failed")])
async def test_start_failures_are_recorded_for_retry_and_only_unexpected_ones_report(
    start_db: DbConnection,
    surface: Surface,
    guest_surface: tuple[Docker, list[str]],
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
    code: str,
) -> None:
    # Given a guest that exits during readiness, or a start that fails unexpectedly (the positive control), with
    # incident reporting observed at both boundaries.
    reported = Mock()
    monkeypatch.setattr(reconciler, "report_exception", reported)
    monkeypatch.setattr(background_tasks, "report_exception", reported)

    def probe(_client: object, reference: str, _timeout: float, _child: object) -> bool:
        surface.guest.state.status = "exited"
        return False

    def broken(_reference: str) -> None:
        raise RuntimeError("unexpected start fault")

    if fault == "readiness":
        monkeypatch.setattr(guest_readiness, "probe_guest", probe)
    else:
        monkeypatch.setattr(guest_surface[0], "start", broken, raising=False)
    # When the owner starts it.
    response = await asyncio.wait_for(surface.client.post(f"/api/agents/{surface.agent_id}/start"), 5)
    await settle()
    # Then the answer was accepted, and the failure shows on the pending operation with a scheduled retry.
    assert response.status_code == 202
    operation = await agent_start_dao.get(start_db, surface.agent_id)
    assert operation is not None
    assert operation.state == "pending"
    metadata = await retry_metadata(start_db, operation)
    assert (metadata.attempts, metadata.last_failure_code) == (1, code)
    assert metadata.next_retry_at is not None
    assert await agent_status(start_db, surface.agent_id) == "stopped"
    assert reported.call_count == (0 if fault == "readiness" else 1)


@pytest.mark.parametrize("ended_by", ["readiness_poll", "closed_docker"])
async def test_shutdown_yields_an_unpublished_start_to_the_next_process(
    start_db: DbConnection,
    surface: Surface,
    guest_surface: tuple[Docker, list[str]],
    monkeypatch: pytest.MonkeyPatch,
    ended_by: str,
) -> None:
    # Given a background start that shutdown reaches before it publishes: in its readiness wait, or at a Docker
    # call that fails because the drain closed Docker capacity. Incidents are observed at both boundaries.
    docker = guest_surface[0]
    reported = Mock()
    monkeypatch.setattr(reconciler, "report_exception", reported)
    monkeypatch.setattr(background_tasks, "report_exception", reported)

    def closed(_reference: str) -> None:
        yield_guest_starts()
        raise RuntimeError("Docker capacity is closed")

    if ended_by == "closed_docker":
        monkeypatch.setattr(docker, "start", closed)
    # When the owner starts it and the process begins draining.
    assert (await asyncio.wait_for(surface.client.post(f"/api/agents/{surface.agent_id}/start"), 5)).status_code == 202
    if ended_by == "readiness_poll":
        await asyncio.wait_for(surface.readiness.entered.wait(), 5)
        Runtime().begin_drain()
        surface.readiness.release.set()
    await settle()
    # Then nothing failed: the attempt was given back, the start is due at once, and the guest was left as it was.
    operation = await agent_start_dao.get(start_db, surface.agent_id)
    assert operation is not None
    assert operation.state == "pending"
    row = await start_db.fetchone(
        "SELECT attempts,last_failure_code,next_retry_at<=now() AS due FROM agent_start_retry_metadata "
        "WHERE operation_id=%(op)s",
        {"op": operation.operation_id},
    )
    assert row == {"attempts": 0, "last_failure_code": None, "due": True}
    assert surface.guest.state.status == ("running" if ended_by == "readiness_poll" else "exited")
    assert docker.stops == []
    assert await agent_status(start_db, surface.agent_id) == "stopped"
    reported.assert_not_called()
    # And the next process's reconciler resumes it at once and publishes running, on the same operation.
    reopen_guest_starts()
    monkeypatch.setattr(docker, "start", surface.start)
    surface.readiness.release.set()
    await reconciler.reconcile_agent_starts_once()
    assert await agent_status(start_db, surface.agent_id) == "running"
    assert await agent_start_dao.get(start_db, surface.agent_id) == replace(operation, state="succeeded")
    assert (await retry_metadata(start_db, operation)).attempts == 1
    assert surface.starts == ["owned-guest"]


@pytest.mark.parametrize("refusal", ["use_access", "setup_incomplete", "ineligible", "upgrade"])
async def test_cheap_refusals_answer_synchronously_and_start_nothing(
    start_db: DbConnection, surface: Surface, refusal: str
) -> None:
    # Given a caller or an agent that a start must refuse.
    headers = None
    if refusal == "use_access":
        headers = await token_for(await member(start_db, surface.company))
    elif refusal == "setup_incomplete":
        await start_db.execute("UPDATE agents SET setup_pending=true WHERE id=%(id)s", {"id": surface.agent_id})
    elif refusal == "ineligible":
        await start_db.execute(
            "UPDATE agents SET expires_at=now()-interval '1 second' WHERE id=%(id)s", {"id": surface.agent_id}
        )
    else:
        notice, _created = await publish(False)
        assert await runs.create_pending(notice_id=notice.id, agent_id=surface.agent_id, requested_by=surface.creator)
    # When it presses Start.
    response = await asyncio.wait_for(surface.client.post(f"/api/agents/{surface.agent_id}/start", headers=headers), 5)
    await settle()
    # Then the refusal is the synchronous answer it was, and no start was recorded or run.
    expected = {
        "use_access": (403, "Only manager can start agent"),
        "setup_incomplete": (409, "Agent setup is incomplete"),
        "ineligible": (409, "guest_start_ineligible"),
        "upgrade": (409, "openclaw_update_in_progress"),
    }[refusal]
    detail = response.json()["detail"]
    assert (response.status_code, detail["code"] if isinstance(detail, dict) else detail) == expected
    assert await agent_start_dao.get(start_db, surface.agent_id) is None
    assert surface.starts == []


@pytest.mark.parametrize("parked", [False, True], ids=["scheduled", "parked"])
async def test_busy_lock_joins_only_a_scheduled_pending_start(
    start_db: DbConnection, surface: Surface, parked: bool
) -> None:
    # Given a pending start, parked or scheduled, while another lifecycle change holds the agent's lock.
    store = PostgresStartStore()
    pending = await store.begin(surface.agent_id)
    assert pending is not None
    operation = pending[0]
    if parked:
        await store.fail(operation, "configuration_failed")
    lock = setup_workspace_lock(reconciler.agent_manager._agent_dir(surface.agent_id))
    # When Start is pressed during that change.
    async with lock:
        response = await asyncio.wait_for(surface.client.post(f"/api/agents/{surface.agent_id}/start"), 5)
    await settle()
    # Then a scheduled start is joined, a parked one keeps the busy answer, and nothing new starts here.
    if parked:
        assert response.status_code == 409
        assert response.json()["detail"]["code"] == "agent_workspace_busy"
    else:
        assert response.status_code == 202
        assert response.json()["id"] == str(surface.agent_id)
    assert await agent_start_dao.get(start_db, surface.agent_id) == operation
    assert surface.starts == []
