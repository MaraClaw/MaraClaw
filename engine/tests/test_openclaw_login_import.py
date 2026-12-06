"""A subscription login reaches a running guest by a restart: idle guests one at a time, busy ones retried."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException

from app.core.domain.agents import AgentStatus
from app.dao.agent_dao import agent_dao
from app.db.errors import DbError
from app.records.agent import AgentRecord
from app.records.agent_start import AgentStartOperation
from app.records.llm import LLMModelRecord
from app.services import agent_lifecycle, openclaw_login_import as login_import
from app.services.agent_manager import ContainerStatus, agent_manager
from app.services.agent_setup_lock import WorkspaceLockTimeoutError
from app.services.agent_start_reconciler import StartPass
from app.services.agent_start_store import start_store
from app.services.docker_capacity import DockerPriority
from app.services.llm.turn import ModelBundle
from app.services.openclaw_update_gate import OpenClawUpdateInProgressError

_TENANT = uuid4()
_NOW = datetime.now(UTC)
_COOLDOWN = login_import.FAILED_IMPORT_COOLDOWN_SECONDS
_RETRY = login_import.BUSY_RETRY_SECONDS
_WINDOW = login_import.BUSY_WINDOW_SECONDS


def _subscription(auth_kind: str) -> LLMModelRecord:
    return LLMModelRecord(
        id=uuid4(),
        provider="grok" if auth_kind == "grok_subscription" else "openai",
        model="subscription",
        label=auth_kind,
        api_key_encrypted="",
        tenant_id=_TENANT,
        enabled=True,
        auth_kind=auth_kind,
        created_at=_NOW,
        updated_at=_NOW,
    )


def _guest(**kwargs: Any) -> AgentRecord:
    values: dict[str, Any] = {"status": AgentStatus.RUNNING, "container_id": "container-1", **kwargs}
    return AgentRecord(id=uuid4(), creator_id=uuid4(), name="A", tenant_id=_TENANT, **values)


@dataclass
class World:
    """The restart's collaborators: what each does to a guest is recorded in ``events``, in order."""

    guests: dict[UUID, AgentRecord] = field(default_factory=dict)
    needs: dict[UUID, bool] = field(default_factory=dict)
    imports: dict[UUID, bool] = field(default_factory=dict)
    rows: dict[UUID, LLMModelRecord] = field(default_factory=dict)
    containers: dict[UUID, str] = field(default_factory=dict)
    passes: dict[UUID, StartPass] = field(default_factory=dict)
    lock_failures: dict[UUID, list[Exception]] = field(default_factory=dict)
    ineligible: set[UUID] = field(default_factory=set)
    events: list[tuple[Any, ...]] = field(default_factory=list)
    now: float = 1000.0

    def add(
        self,
        guest: AgentRecord,
        *,
        row: LLMModelRecord | None = None,
        needs: bool = True,
        container: str | None = "running",
    ) -> AgentRecord:
        """``container`` is the state Docker reports for the guest's container; None means it does not exist."""
        self.guests[guest.id] = guest
        self.rows[guest.id] = row or _subscription("grok_subscription")
        self.needs[guest.id] = needs
        self.imports[guest.id] = True
        if container is not None:
            self.containers[guest.id] = container
        return guest

    def seen(self, name: str) -> list[UUID]:
        return [event[1] for event in self.events if event[0] == name]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    world = World()

    @asynccontextmanager
    async def locked_fresh_agent(agent_id: UUID) -> AsyncGenerator[AgentRecord]:
        world.events.append(("lock", agent_id))
        if world.lock_failures.get(agent_id, []):
            raise world.lock_failures[agent_id].pop(0)
        try:
            yield replace(world.guests[agent_id])
        finally:
            world.events.append(("unlock", agent_id))

    async def load_agent_model_bundle(agent: AgentRecord) -> ModelBundle:
        return ModelBundle(primary=world.rows[agent.id])

    async def begin(agent_id: UUID) -> tuple[AgentStartOperation, AgentRecord] | None:
        world.events.append(("begin", agent_id))
        if agent_id in world.ineligible:
            return None
        return AgentStartOperation(agent_id, uuid4(), "pending"), world.guests[agent_id]

    async def stop_container(agent: AgentRecord) -> bool:
        world.events.append(("stop", agent.id))
        agent.status = AgentStatus.STOPPED
        return True

    async def run_start_operation(
        operation: AgentStartOperation, *, due_only: bool, priority: DockerPriority
    ) -> StartPass:
        world.events.append(("run", operation.agent_id, due_only, priority))
        # Whatever the pass ended in, the hand-off files are gone afterwards, so the state no longer asks for an import.
        world.needs[operation.agent_id] = not world.imports[operation.agent_id]
        return world.passes.get(operation.agent_id, "settled")

    async def sleep(seconds: float) -> None:
        world.events.append(("sleep", seconds))
        world.now += seconds

    async def get(agent_id: UUID) -> AgentRecord:
        return replace(world.guests[agent_id])

    def oauth_import_needed(agent_id: UUID, _primary: object, _fallback: object) -> bool:
        return world.needs[agent_id]

    def get_container_status(agent: AgentRecord) -> ContainerStatus:
        state = world.containers.get(agent.id)
        return {"running": state in ("running", "restarting"), "status": state or "not_found"}

    def forbidden(*_args: object, **_kwargs: object) -> None:
        pytest.fail("a restart for a login must never persist or stop the agent through the lifecycle")

    monkeypatch.setattr(login_import, "locked_fresh_agent", locked_fresh_agent)
    monkeypatch.setattr(login_import, "load_agent_model_bundle", load_agent_model_bundle)
    monkeypatch.setattr(login_import, "run_start_operation", run_start_operation)
    monkeypatch.setattr(login_import, "sleep", sleep)
    monkeypatch.setattr(login_import, "current_time", lambda: world.now)
    monkeypatch.setattr(login_import, "_failed_imports", {})
    monkeypatch.setattr(start_store, "begin", begin)
    monkeypatch.setattr(agent_manager, "stop_container", stop_container)
    monkeypatch.setattr(agent_manager, "oauth_import_needed", oauth_import_needed)
    monkeypatch.setattr(agent_manager, "get_container_status", get_container_status)
    monkeypatch.setattr(agent_dao, "get", get)
    monkeypatch.setattr(agent_dao, "update", forbidden)
    monkeypatch.setattr(agent_lifecycle, "stop_agent_guest", forbidden)
    return world


async def test_an_idle_running_guest_is_restarted_once_without_persisting_a_stop(world: World) -> None:
    # Given a running guest whose state lacks the login.
    guest = world.add(_guest())
    # When the import phase runs.
    await login_import.restart_guests_for_login_import(_TENANT, [guest.id])
    # Then its container is stopped under the lock and its start runs after the lock is gone, at background priority.
    assert world.events == [
        ("lock", guest.id),
        ("begin", guest.id),
        ("stop", guest.id),
        ("unlock", guest.id),
        ("run", guest.id, False, DockerPriority.BACKGROUND),
    ]
    # And a second phase finds the login imported and leaves the guest alone.
    world.events.clear()
    await login_import.restart_guests_for_login_import(_TENANT, [guest.id])
    assert world.events == [("lock", guest.id), ("unlock", guest.id)]


async def test_a_guest_that_no_longer_needs_an_import_once_locked_is_not_stopped(world: World) -> None:
    guest = world.add(_guest(), needs=False)

    await login_import.restart_guests_for_login_import(_TENANT, [guest.id])

    assert world.events == [("lock", guest.id), ("unlock", guest.id)]


@pytest.mark.parametrize(
    ("guest", "begun"),
    [
        pytest.param(_guest(status=AgentStatus.STOPPED), False, id="stopped"),
        pytest.param(_guest(status=AgentStatus.IDLE), False, id="not running"),
        pytest.param(_guest(container_id=None), False, id="no container"),
        pytest.param(_guest(setup_pending=True), True, id="setup pending, refused by the start store"),
        pytest.param(_guest(is_expired=True), True, id="expired, refused by the start store"),
    ],
)
async def test_a_guest_the_start_could_not_resume_is_never_stopped(
    world: World, guest: AgentRecord, begun: bool
) -> None:
    world.add(guest)
    if begun:
        world.ineligible.add(guest.id)

    await login_import.restart_guests_for_login_import(_TENANT, [guest.id])

    assert world.seen("stop") == world.seen("run") == []
    assert world.seen("begin") == ([guest.id] if begun else [])


async def test_guests_are_restarted_one_at_a_time_in_order(world: World) -> None:
    first, second = world.add(_guest()), world.add(_guest())

    await login_import.restart_guests_for_login_import(_TENANT, [first.id, second.id])

    assert [event[:2] for event in world.events] == [
        ("lock", first.id),
        ("begin", first.id),
        ("stop", first.id),
        ("unlock", first.id),
        ("run", first.id),
        ("lock", second.id),
        ("begin", second.id),
        ("stop", second.id),
        ("unlock", second.id),
        ("run", second.id),
    ]


@pytest.mark.parametrize(
    "busy",
    [
        pytest.param(WorkspaceLockTimeoutError(), id="a turn or claim holds the workspace"),
        pytest.param(OpenClawUpdateInProgressError(), id="an upgrade runs"),
        pytest.param(HTTPException(status_code=423), id="a transfer cleanup holds it"),
    ],
)
async def test_a_busy_guest_is_retried_every_minute_while_the_others_go_first(world: World, busy: Exception) -> None:
    # Given a guest that is busy for three attempts, and an idle one behind it.
    waiting, idle = world.add(_guest()), world.add(_guest())
    world.lock_failures[waiting.id] = [busy, busy, busy]
    # When the import phase runs.
    await login_import.restart_guests_for_login_import(_TENANT, [waiting.id, idle.id])
    # Then the idle guest is restarted at once, the busy one a minute apart, and both restart exactly once.
    assert world.seen("sleep") == [_RETRY] * 3
    assert world.seen("run") == [idle.id, waiting.id]
    assert world.seen("stop") == [idle.id, waiting.id]
    assert world.seen("lock").count(waiting.id) == 4


async def test_a_guest_that_stays_busy_is_left_for_the_next_trigger_after_the_window(world: World) -> None:
    # Given a guest that is busy forever and an idle one.
    stuck, idle = world.add(_guest()), world.add(_guest())
    world.lock_failures[stuck.id] = [WorkspaceLockTimeoutError() for _ in range(100)]
    started = world.now
    # When the import phase runs.
    await login_import.restart_guests_for_login_import(_TENANT, [stuck.id, idle.id])
    # Then it gives up once the window is spent, never stopped, and the idle guest was not held up.
    assert world.seen("sleep") == [_RETRY] * int(_WINDOW / _RETRY)
    assert world.now - started == _WINDOW
    assert world.seen("lock").count(stuck.id) == int(_WINDOW / _RETRY) + 1
    assert world.seen("stop") == world.seen("run") == [idle.id]


async def test_a_guest_that_is_gone_is_skipped_without_a_retry(world: World) -> None:
    guest = world.add(_guest())
    world.lock_failures[guest.id] = [HTTPException(status_code=404)]

    await login_import.restart_guests_for_login_import(_TENANT, [guest.id])

    assert world.seen("sleep") == world.seen("stop") == []
    assert world.seen("lock") == [guest.id]


async def test_a_guest_whose_import_failed_is_not_stopped_again_for_the_same_logins_for_fifteen_minutes(
    world: World,
) -> None:
    # Given a restart after which the guest still lacks its login.
    guest = world.add(_guest())
    world.imports[guest.id] = False
    await login_import.restart_guests_for_login_import(_TENANT, [guest.id])
    assert world.seen("stop") == [guest.id]
    # When the same login is still missing a minute and then just under fifteen minutes later.
    for waited in (60.0, _COOLDOWN - 61.0):
        world.now += waited
        await login_import.restart_guests_for_login_import(_TENANT, [guest.id])
        # Then the guest is left alone.
        assert world.seen("stop") == [guest.id]
    # And once the cooldown is over it is restarted again.
    world.now += 2.0
    await login_import.restart_guests_for_login_import(_TENANT, [guest.id])
    assert world.seen("stop") == [guest.id, guest.id]


async def test_a_different_missing_login_is_not_held_back_by_an_earlier_failure(world: World) -> None:
    guest = world.add(_guest())
    world.imports[guest.id] = False
    await login_import.restart_guests_for_login_import(_TENANT, [guest.id])
    world.rows[guest.id] = _subscription("chatgpt_subscription")

    await login_import.restart_guests_for_login_import(_TENANT, [guest.id])

    assert world.seen("stop") == [guest.id, guest.id]


async def test_the_running_guest_filter_asks_the_state_only_for_running_guests_with_a_container(world: World) -> None:
    running, stopped, bare = _guest(), _guest(status=AgentStatus.STOPPED), _guest(container_id=None)
    for guest in (running, stopped, bare):
        world.add(guest)
    bundle = ModelBundle(primary=world.rows[running.id])

    verdicts = [await login_import.running_guest_needs_import(guest, bundle) for guest in (running, stopped, bare)]

    assert verdicts == [True, False, False]
    world.needs[running.id] = False
    assert await login_import.running_guest_needs_import(running, bundle) is False


@pytest.mark.parametrize(("imports", "outcome"), [(True, "restarted"), (False, "failed")])
async def test_a_restart_is_reported_as_restarted_only_when_the_login_is_in_place_afterwards(
    world: World, imports: bool, outcome: str
) -> None:
    # Given a restart whose import succeeds, or one after which the login is still missing.
    guest = world.add(_guest())
    world.imports[guest.id] = imports
    # When the guest is restarted.
    result = await login_import._restart_for_import(guest.id)
    # Then the outcome tells which, and a failed one is the one the cooldown holds back.
    assert result == outcome
    assert (guest.id in login_import._failed_imports) is (not imports)


@pytest.mark.parametrize("start_pass", ["failed", "refused"])
async def test_a_start_that_did_not_settle_is_a_failed_import_and_never_logged_as_restarted(
    world: World, monkeypatch: pytest.MonkeyPatch, start_pass: StartPass
) -> None:
    # Given a restart whose start pass ends unsettled, with the hand-off files gone as a failed doctor leaves them.
    guest = world.add(_guest())
    world.passes[guest.id] = start_pass
    log = MagicMock()
    monkeypatch.setattr(login_import, "logger", log)
    # When the guest is restarted.
    result = await login_import._restart_for_import(guest.id)
    # Then it is a failed import, held back for fifteen minutes for the logins it was tried for.
    assert result == "failed"
    assert login_import._failed_imports == {guest.id: (world.now + _COOLDOWN, frozenset({"xai"}))}
    # And it is not logged as restarted.
    assert not [call for call in log.info.call_args_list if call.args[0].startswith("Login import restarted")]
    # And a later push that still finds the login missing leaves the guest alone until the cooldown is over.
    world.needs[guest.id] = True
    await login_import.restart_guests_for_login_import(_TENANT, [guest.id])
    assert world.seen("stop") == [guest.id]


@pytest.mark.parametrize("container", [None, "exited", "created"])
async def test_a_guest_whose_container_is_not_up_is_left_for_its_next_start(
    world: World, container: str | None
) -> None:
    # Given a row that says running whose container is missing, exited or only created.
    guest = world.add(_guest(), container=container)
    # When the import phase runs.
    await login_import.restart_guests_for_login_import(_TENANT, [guest.id])
    # Then no start operation begins and nothing stops, so no container is created, and the guest is not held back.
    assert world.events == [("lock", guest.id), ("unlock", guest.id)]
    assert guest.id not in login_import._failed_imports


@pytest.mark.parametrize("container", ["running", "restarting"])
async def test_a_guest_whose_container_is_up_is_restarted_even_when_it_is_crash_looping(
    world: World, container: str
) -> None:
    # Given a guest whose container is running, or restarting after a crash.
    guest = world.add(_guest(), container=container)
    # When the import phase runs.
    await login_import.restart_guests_for_login_import(_TENANT, [guest.id])
    # Then its container is stopped and its start runs.
    assert world.events == [
        ("lock", guest.id),
        ("begin", guest.id),
        ("stop", guest.id),
        ("unlock", guest.id),
        ("run", guest.id, False, DockerPriority.BACKGROUND),
    ]


async def test_the_summary_counts_the_restarted_failed_and_skipped_guests_as_they_ended(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given one guest that restarts, one whose start does not settle, one without a container and one that needs nothing.
    restarted, unsettled, containerless, imported = (
        world.add(_guest()),
        world.add(_guest()),
        world.add(_guest(), container=None),
        world.add(_guest(), needs=False),
    )
    world.passes[unsettled.id] = "failed"
    log = MagicMock()
    monkeypatch.setattr(login_import, "logger", log)
    # When the import phase runs.
    ids = [restarted.id, unsettled.id, containerless.id, imported.id]
    await login_import.restart_guests_for_login_import(_TENANT, ids)
    # Then the summary line tells what happened to each.
    summary = log.info.call_args_list[-1]
    assert summary.args[0].format(*summary.args[1:]) == (
        f"Login import finished tenant_id={_TENANT} guests=4 restarted=1 failed=1 skipped=2 left_busy=0"
    )


@pytest.mark.parametrize("failing", ["the start store", "the outcome check"])
async def test_one_guests_unexpected_error_does_not_abort_the_restarts_of_the_others(
    world: World, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    # Given a guest whose start store, or whose database read after the start, fails unexpectedly, ahead of a healthy one.
    broken, healthy = world.add(_guest()), world.add(_guest())

    async def fail_for_the_broken_guest(original: Any, agent_id: UUID, error: Exception) -> Any:
        if agent_id == broken.id:
            raise error
        return await original(agent_id)

    begin, get = start_store.begin, agent_dao.get
    if failing == "the start store":
        monkeypatch.setattr(
            start_store, "begin", lambda agent_id: fail_for_the_broken_guest(begin, agent_id, RuntimeError("down"))
        )
    else:
        monkeypatch.setattr(
            agent_dao, "get", lambda agent_id: fail_for_the_broken_guest(get, agent_id, DbError("pool exhausted"))
        )
    # When the import phase runs.
    await login_import.restart_guests_for_login_import(_TENANT, [broken.id, healthy.id])
    # Then the healthy guest was still stopped and restarted.
    assert world.seen("stop")[-1] == world.seen("run")[-1] == healthy.id


async def test_no_further_guest_is_stopped_once_the_engine_began_to_shut_down(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a shutdown that begins after the first guest was restarted.
    first, second = world.add(_guest()), world.add(_guest())
    monkeypatch.setattr(login_import, "guest_starts_yielding", lambda: bool(world.seen("run")))
    # When the import phase runs.
    await login_import.restart_guests_for_login_import(_TENANT, [first.id, second.id])
    # Then the second guest was left running for the next trigger.
    assert world.seen("stop") == [first.id]
    assert world.seen("lock") == [first.id]


async def test_a_cancellation_during_one_guests_restart_still_propagates(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a restart that is cancelled on the first guest.
    first, second = world.add(_guest()), world.add(_guest())

    async def cancelled(_agent_id: UUID) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(start_store, "begin", cancelled)
    # When the import phase runs, then the cancellation leaves it and the second guest is never reached.
    with pytest.raises(asyncio.CancelledError):
        await login_import.restart_guests_for_login_import(_TENANT, [first.id, second.id])
    assert world.seen("lock") == [first.id]
