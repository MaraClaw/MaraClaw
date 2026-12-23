"""A company default/fallback change reaches every OpenClaw guest of that company."""

from __future__ import annotations

import asyncio
import fcntl
import json
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.api import background_tasks, enterprise as enterprise_api
from app.core.domain.agents import AgentStatus
from app.core.row_memo import memo_get, memo_set
from app.dao.llm_dao import llm_model_dao
from app.db.errors import DbError
from app.records.agent import AgentRecord
from app.records.llm import LLMModelRecord
from app.services import enterprise_llm, openclaw_company_models as push, openclaw_update_exclusion
from app.services.agent_manager import agent_manager
from app.services.llm.turn import ModelBundle
from app.services.openclaw_login_import import LoginImportWave
from app.services.openclaw_update_gate import OpenClawUpdateInProgressError

_TENANT = uuid.uuid4()
_NOW = datetime.now(UTC)


def _model(name: str) -> LLMModelRecord:
    return LLMModelRecord(
        id=uuid.uuid4(),
        provider="anthropic",
        model=name,
        api_key_encrypted="",
        label=name,
        tenant_id=_TENANT,
        enabled=True,
        created_at=_NOW,
        updated_at=_NOW,
    )


def _agent(**kwargs: Any) -> AgentRecord:
    return AgentRecord(id=uuid.uuid4(), creator_id=uuid.uuid4(), name="A", tenant_id=_TENANT, **kwargs)


def _defaults_model(agent_dir: Path) -> object:
    return json.loads((agent_dir / "openclaw.json").read_text())["agents"]["defaults"]["model"]


@pytest.mark.asyncio
async def test_push_rewrites_every_company_guest_and_survives_a_blocked_one(monkeypatch, tmp_path):
    old_primary, old_fallback = _model("old-main"), _model("old-fallback")
    new_primary, new_fallback = _model("new-main"), _model("new-fallback")
    models = {row.id: row for row in (old_primary, old_fallback, new_primary, new_fallback)}
    monkeypatch.setattr(agent_manager, "_agent_dir", lambda agent_id: tmp_path / str(agent_id))

    follower = _agent(primary_model_id=new_primary.id, fallback_model_id=new_fallback.id)
    blocked = _agent(primary_model_id=new_primary.id, fallback_model_id=new_fallback.id)
    starting = _agent(primary_model_id=new_primary.id, fallback_model_id=new_fallback.id)
    pinned = _agent(primary_model_id=old_primary.id, fallback_model_id=new_fallback.id)
    in_setup = _agent(primary_model_id=new_primary.id, setup_pending=True)
    no_guest = _agent(primary_model_id=new_primary.id)
    for agent in (follower, blocked, starting, pinned, in_setup):
        (tmp_path / str(agent.id)).mkdir()
        _ = agent_manager.write_guest_config(agent, primary=old_primary, fallback=old_fallback)
    rows = {agent.id: agent for agent in (follower, blocked, starting, pinned, in_setup, no_guest)}
    # A guest start holds the exclusive workspace lock for as long as the container takes to become ready.
    (tmp_path / "_setup_locks").mkdir()
    start_lock = (tmp_path / "_setup_locks" / f"{starting.id}.lock").open("a+b")
    fcntl.flock(start_lock, fcntl.LOCK_EX)
    monkeypatch.setattr(openclaw_update_exclusion, "GUEST_WRITE_LOCK_TIMEOUT_SECONDS", 0)
    log = MagicMock()
    monkeypatch.setattr(push, "logger", log)

    async def no_active_run(agent_id: uuid.UUID) -> None:
        if agent_id == blocked.id:
            raise OpenClawUpdateInProgressError

    monkeypatch.setattr(push.agent_dao, "list_for_tenant", AsyncMock(return_value=list(rows.values())))
    monkeypatch.setattr(push.agent_dao, "get", AsyncMock(side_effect=lambda agent_id: rows[agent_id]))
    monkeypatch.setattr(llm_model_dao, "get_many", AsyncMock(side_effect=lambda ids: [models[i] for i in ids]))
    monkeypatch.setattr(enterprise_llm, "company_provider_catalog", AsyncMock(return_value=()))
    monkeypatch.setattr(openclaw_update_exclusion, "assert_no_active_run", no_active_run)
    monkeypatch.setattr(openclaw_update_exclusion, "assert_transfer_ready", AsyncMock())

    try:
        await push.push_company_models_to_guests(_TENANT)
    finally:
        start_lock.close()

    assert _defaults_model(tmp_path / str(follower.id)) == {
        "primary": "anthropic/new-main",
        "fallbacks": ["anthropic/new-fallback"],
    }
    assert _defaults_model(tmp_path / str(pinned.id)) == {
        "primary": "anthropic/old-main",
        "fallbacks": ["anthropic/new-fallback"],
    }
    old = {"primary": "anthropic/old-main", "fallbacks": ["anthropic/old-fallback"]}
    assert _defaults_model(tmp_path / str(blocked.id)) == old
    assert _defaults_model(tmp_path / str(starting.id)) == old
    assert _defaults_model(tmp_path / str(in_setup.id)) == old
    assert not (tmp_path / str(no_guest.id)).exists()
    # A busy or upgrading guest is an expected deferral, not a failure with a traceback.
    log.opt.assert_not_called()
    deferred = {call.args[1]: call.args[3] for call in log.info.call_args_list if "deferred" in call.args[0]}
    assert deferred == {blocked.id: "OpenClawUpdateInProgressError", starting.id: "WorkspaceLockTimeoutError"}


def _push_world(monkeypatch, tmp_path, agents: list[AgentRecord], needing: set[uuid.UUID]) -> list[uuid.UUID]:
    """Company guests on an old primary, a push to a new one, and the guests whose state needs a login import.

    Answers the ids the state was asked about.
    """
    old, new = _model("old-main"), _model("new-main")
    models = {row.id: row for row in (old, new)}
    monkeypatch.setattr(agent_manager, "_agent_dir", lambda agent_id: tmp_path / str(agent_id))
    for agent in agents:
        (tmp_path / str(agent.id)).mkdir()
        _ = agent_manager.write_guest_config(agent, primary=old)
    rows = {agent.id: replace(agent, primary_model_id=new.id) for agent in agents}
    asked: list[uuid.UUID] = []

    def import_needed(agent_id: uuid.UUID, _primary: object, _fallback: object) -> bool:
        asked.append(agent_id)
        return agent_id in needing

    monkeypatch.setattr(push.agent_dao, "list_for_tenant", AsyncMock(return_value=list(rows.values())))
    monkeypatch.setattr(push.agent_dao, "get", AsyncMock(side_effect=lambda agent_id: rows[agent_id]))
    monkeypatch.setattr(llm_model_dao, "get_many", AsyncMock(side_effect=lambda ids: [models[i] for i in ids]))
    monkeypatch.setattr(enterprise_llm, "company_provider_catalog", AsyncMock(return_value=()))
    monkeypatch.setattr(openclaw_update_exclusion, "assert_no_active_run", AsyncMock())
    monkeypatch.setattr(openclaw_update_exclusion, "assert_transfer_ready", AsyncMock())
    monkeypatch.setattr(agent_manager, "oauth_import_needed", import_needed)
    return asked


@pytest.mark.asyncio
async def test_push_hands_the_running_guests_that_need_a_login_to_the_import_phase_after_every_rewrite(
    monkeypatch, tmp_path
):
    # Given running guests around one that needs no import, a stopped one, one without a container and one in setup.
    running = {"status": AgentStatus.RUNNING, "container_id": "container-1"}
    first, ready, stopped, bare, in_setup, last = (
        _agent(**running),
        _agent(**running),
        _agent(status=AgentStatus.STOPPED, container_id="container-2"),
        _agent(status=AgentStatus.RUNNING),
        _agent(setup_pending=True, **running),
        _agent(**running),
    )
    agents = [first, ready, stopped, bare, in_setup, last]
    asked = _push_world(monkeypatch, tmp_path, agents, needing={first.id, stopped.id, bare.id, in_setup.id, last.id})
    phases: list[tuple[uuid.UUID, list[uuid.UUID], list[object]]] = []

    async def import_phase(tenant_id: uuid.UUID, agent_ids: list[uuid.UUID], *, wait_for_busy: bool) -> None:
        phases.append((tenant_id, list(agent_ids), [_defaults_model(tmp_path / str(a.id)) for a in (first, last)]))

    monkeypatch.setattr(push, "restart_guests_for_login_import", import_phase)

    # When the company's models are pushed.
    await push.push_company_models_to_guests(_TENANT)

    # Then only running guests with a container were asked, and those that need an import go to the import phase
    # once, after the rewrite of the guests behind them too.
    assert asked == [first.id, ready.id, last.id]
    assert phases == [(_TENANT, [first.id, last.id], [{"primary": "anthropic/new-main"}] * 2)]


@pytest.mark.asyncio
async def test_push_hands_a_guest_it_had_to_defer_to_the_import_phase_when_that_guest_needs_a_login(
    monkeypatch, tmp_path
):
    # Given running guests, two of which a start holds exclusively, and only one of those needs a login.
    running = {"status": AgentStatus.RUNNING, "container_id": "container-1"}
    free, starting_needing, starting_ready = _agent(**running), _agent(**running), _agent(**running)
    _ = _push_world(
        monkeypatch, tmp_path, [free, starting_needing, starting_ready], needing={free.id, starting_needing.id}
    )
    (tmp_path / "_setup_locks").mkdir()
    start_locks = [(tmp_path / "_setup_locks" / f"{a.id}.lock").open("a+b") for a in (starting_needing, starting_ready)]
    for start_lock in start_locks:
        fcntl.flock(start_lock, fcntl.LOCK_EX)
    monkeypatch.setattr(openclaw_update_exclusion, "GUEST_WRITE_LOCK_TIMEOUT_SECONDS", 0)
    phases: list[list[uuid.UUID]] = []

    async def import_phase(_tenant_id: uuid.UUID, agent_ids: list[uuid.UUID], *, wait_for_busy: bool) -> None:
        phases.append(list(agent_ids))

    monkeypatch.setattr(push, "restart_guests_for_login_import", import_phase)

    # When the company's models are pushed.
    try:
        await push.push_company_models_to_guests(_TENANT)
    finally:
        for start_lock in start_locks:
            start_lock.close()

    # Then the deferred guest that needs a login is handed over after the guest that was written, so the wave waits
    # for it, and the deferred guest that needs none is not.
    assert phases == [[free.id, starting_needing.id]]


@pytest.mark.asyncio
async def test_push_hands_a_guest_whose_write_failed_for_another_reason_to_the_import_phase_when_it_needs_a_login(
    monkeypatch, tmp_path
):
    # Given running guests, two of which cannot be written (the disk fails), and only one of those needs a login.
    running = {"status": AgentStatus.RUNNING, "container_id": "container-1"}
    free, broken_needing, broken_ready = _agent(**running), _agent(**running), _agent(**running)
    _ = _push_world(monkeypatch, tmp_path, [free, broken_needing, broken_ready], needing={free.id, broken_needing.id})
    unwritable = {broken_needing.id, broken_ready.id}
    write = agent_manager.write_guest_config_async

    async def write_unless_broken(agent: AgentRecord, **slots: Any) -> Any:
        if agent.id in unwritable:
            raise OSError("disk full")
        return await write(agent, **slots)

    monkeypatch.setattr(agent_manager, "write_guest_config_async", write_unless_broken)
    phases: list[list[uuid.UUID]] = []

    async def import_phase(_tenant_id: uuid.UUID, agent_ids: list[uuid.UUID], *, wait_for_busy: bool) -> None:
        phases.append(list(agent_ids))

    monkeypatch.setattr(push, "restart_guests_for_login_import", import_phase)

    # When the company's models are pushed.
    await push.push_company_models_to_guests(_TENANT)

    # Then the guest that needs a login is handed over although its write failed, so the company is not settled
    # without it, and the one that needs none is not.
    assert phases == [[free.id, broken_needing.id]]


@pytest.mark.asyncio
async def test_push_hands_a_guest_to_the_import_phase_when_it_cannot_tell_whether_it_needs_a_login(
    monkeypatch, tmp_path
):
    # Given a running guest a start holds exclusively, whose state cannot be read (the database fails).
    running = {"status": AgentStatus.RUNNING, "container_id": "container-1"}
    starting = _agent(**running)
    _ = _push_world(monkeypatch, tmp_path, [starting], needing=set())
    (tmp_path / "_setup_locks").mkdir()
    start_lock = (tmp_path / "_setup_locks" / f"{starting.id}.lock").open("a+b")
    fcntl.flock(start_lock, fcntl.LOCK_EX)
    monkeypatch.setattr(openclaw_update_exclusion, "GUEST_WRITE_LOCK_TIMEOUT_SECONDS", 0)

    def unreadable(_agent_id: uuid.UUID, _primary: object, _fallback: object) -> bool:
        raise DbError("pool-SECRET")

    monkeypatch.setattr(agent_manager, "oauth_import_needed", unreadable)
    phases: list[list[uuid.UUID]] = []

    async def import_phase(_tenant_id: uuid.UUID, agent_ids: list[uuid.UUID], *, wait_for_busy: bool) -> None:
        phases.append(list(agent_ids))

    monkeypatch.setattr(push, "restart_guests_for_login_import", import_phase)

    # When the company's models are pushed.
    try:
        await push.push_company_models_to_guests(_TENANT)
    finally:
        start_lock.close()

    # Then the guest goes to the wave anyway, which re-checks it under its own lock, instead of the company being
    # settled on a guess.
    assert phases == [[starting.id]]


@pytest.mark.asyncio
@pytest.mark.parametrize(("kwargs", "expected"), [({}, True), ({"wait_for_busy": False}, False)])
async def test_push_tells_the_import_phase_whether_to_wait_for_busy_guests(monkeypatch, tmp_path, kwargs, expected):
    # Given a running guest that needs a login.
    guest = _agent(status=AgentStatus.RUNNING, container_id="container-1")
    _ = _push_world(monkeypatch, tmp_path, [guest], needing={guest.id})
    import_phase = AsyncMock(return_value=None)
    monkeypatch.setattr(push, "restart_guests_for_login_import", import_phase)

    # When the company's models are pushed, by an admin route (the default) or by the renewal loop.
    await push.push_company_models_to_guests(_TENANT, **kwargs)

    # Then the wave waits for busy guests only when asked to, and by default it does.
    import_phase.assert_awaited_once_with(_TENANT, [guest.id], wait_for_busy=expected)


@pytest.mark.asyncio
async def test_push_without_a_guest_that_needs_a_login_does_not_start_the_import_phase(monkeypatch, tmp_path):
    guest = _agent(status=AgentStatus.RUNNING, container_id="container-1")
    _ = _push_world(monkeypatch, tmp_path, [guest], needing=set())
    import_phase = AsyncMock()
    monkeypatch.setattr(push, "restart_guests_for_login_import", import_phase)

    await push.push_company_models_to_guests(_TENANT)

    import_phase.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("needs_import", [True, False])
async def test_push_answers_the_login_import_wave_or_none_when_no_guest_needs_an_import(
    monkeypatch, tmp_path, needs_import
):
    # Given a running guest that does, or does not, need a login import.
    guest = _agent(status=AgentStatus.RUNNING, container_id="container-1")
    _ = _push_world(monkeypatch, tmp_path, [guest], needing={guest.id} if needs_import else set())
    wave = LoginImportWave(guests=1, restarted=1)
    monkeypatch.setattr(push, "restart_guests_for_login_import", AsyncMock(return_value=wave))

    # When the company's models are pushed.
    answer = await push.push_company_models_to_guests(_TENANT)

    # Then the push answers how the import wave ended, or None when no guest needed one.
    assert answer == (wave if needs_import else None)


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["set_default", "set_fallback"])
async def test_company_slot_change_schedules_the_guest_push(monkeypatch, route):
    current, chosen = _model("current"), _model("chosen")
    tenant = SimpleNamespace(id=_TENANT, default_model_id=current.id, default_fallback_model_id=None)
    monkeypatch.setattr(enterprise_api.llm_model_dao, "get", AsyncMock(return_value=chosen))
    monkeypatch.setattr(enterprise_api.tenant_dao, "get", AsyncMock(return_value=tenant))
    monkeypatch.setattr(enterprise_api.tenant_dao, "update", AsyncMock())
    monkeypatch.setattr(enterprise_api.agent_dao, "mirror_company_models", AsyncMock(return_value=1))
    monkeypatch.setattr(enterprise_api, "write_admin_audit", AsyncMock())
    scheduled: list[str] = []

    def schedule(coroutine: Any, description: str) -> None:
        assert coroutine.cr_frame.f_locals["tenant_id"] == _TENANT
        coroutine.close()
        scheduled.append(description)

    monkeypatch.setattr(background_tasks, "schedule_background_task", schedule)
    user: Any = SimpleNamespace(id=uuid.uuid4(), role="org_admin", tenant_id=_TENANT, identity=None)

    if route == "set_default":
        await enterprise_api.set_default_llm_model(chosen.id, current_user=user)
    else:
        await enterprise_api.set_fallback_llm_model(chosen.id, current_user=user)

    assert scheduled == [f"push company models tenant={_TENANT}"]


@pytest.fixture
def scheduled(monkeypatch) -> list[str]:
    seen: list[str] = []

    def schedule(coroutine: Any, description: str) -> None:
        assert coroutine.cr_frame.f_locals["tenant_id"] == _TENANT
        coroutine.close()
        seen.append(description)

    monkeypatch.setattr(background_tasks, "schedule_background_task", schedule)
    return seen


def _org_admin() -> Any:
    return SimpleNamespace(id=uuid.uuid4(), role="org_admin", tenant_id=_TENANT, identity=None)


@pytest.mark.asyncio
async def test_editing_a_company_model_schedules_the_guest_push(monkeypatch, scheduled):
    # Given an enabled company model whose provider key is edited.
    model = _model("main")
    monkeypatch.setattr(enterprise_api.llm_model_dao, "get", AsyncMock(return_value=model))
    monkeypatch.setattr(enterprise_api.llm_model_dao, "update", AsyncMock(return_value=model))
    tenant = SimpleNamespace(id=_TENANT, default_model_id=model.id, default_fallback_model_id=None)
    monkeypatch.setattr(enterprise_api.tenant_dao, "get", AsyncMock(return_value=tenant))
    monkeypatch.setattr(enterprise_api, "write_admin_audit", AsyncMock())

    # When
    await enterprise_api.update_llm_model(
        model.id,
        enterprise_api.LLMModelUpdate(api_key="sk-new-key", temperature=None, reasoning_effort=None),
        current_user=_org_admin(),
    )

    # Then
    assert scheduled == [f"push company models tenant={_TENANT}"]


@pytest.mark.asyncio
async def test_removing_a_company_model_schedules_the_guest_push(monkeypatch, scheduled):
    # Given a company model that no agent uses.
    model = _model("gone")
    monkeypatch.setattr(enterprise_api.llm_model_dao, "get", AsyncMock(return_value=model))
    monkeypatch.setattr(enterprise_api.llm_model_dao, "delete", AsyncMock())
    monkeypatch.setattr(enterprise_api.agent_dao, "names_referencing_model", AsyncMock(return_value=[]))
    tenant = SimpleNamespace(id=_TENANT, default_model_id=None, default_fallback_model_id=None)
    monkeypatch.setattr(enterprise_api.tenant_dao, "get", AsyncMock(return_value=tenant))
    monkeypatch.setattr(enterprise_api, "write_admin_audit", AsyncMock())

    # When
    await enterprise_api.remove_llm_model(model.id, current_user=_org_admin())

    # Then
    assert scheduled == [f"push company models tenant={_TENANT}"]


@pytest.mark.asyncio
async def test_adding_the_first_company_model_schedules_the_guest_push(monkeypatch, scheduled):
    # Given a company without a primary model.
    model = _model("first")
    monkeypatch.setattr(enterprise_api.llm_model_dao, "create", AsyncMock(return_value=model))
    tenant = SimpleNamespace(id=_TENANT, default_model_id=None, default_fallback_model_id=None)
    monkeypatch.setattr(enterprise_api.tenant_dao, "get", AsyncMock(return_value=tenant))
    monkeypatch.setattr(enterprise_api.tenant_dao, "update", AsyncMock())
    monkeypatch.setattr(enterprise_api.agent_dao, "mirror_company_models", AsyncMock(return_value=0))
    monkeypatch.setattr(enterprise_api, "write_admin_audit", AsyncMock())

    # When
    await enterprise_api.add_llm_model(
        enterprise_api.LLMModelCreate(
            provider="anthropic",
            model="first",
            api_key="sk-key",
            label="first",
            temperature=None,
            reasoning_effort=None,
        ),
        current_user=_org_admin(),
    )

    # Then the new slot assignment reaches the guests.
    assert scheduled == [f"push company models tenant={_TENANT}"]


def _new_model_request(*, enabled: bool) -> enterprise_api.LLMModelCreate:
    return enterprise_api.LLMModelCreate(
        provider="anthropic",
        model="extra",
        api_key="sk-key",
        label="extra",
        enabled=enabled,
        temperature=None,
        reasoning_effort=None,
    )


@pytest.mark.asyncio
async def test_adding_a_company_model_that_fills_no_slot_schedules_the_guest_push(monkeypatch, scheduled):
    # Given a company whose primary and fallback are both taken.
    model = _model("extra")
    tenant = SimpleNamespace(id=_TENANT, default_model_id=uuid.uuid4(), default_fallback_model_id=uuid.uuid4())
    update = AsyncMock()
    monkeypatch.setattr(enterprise_api.llm_model_dao, "create", AsyncMock(return_value=model))
    monkeypatch.setattr(enterprise_api.tenant_dao, "get", AsyncMock(return_value=tenant))
    monkeypatch.setattr(enterprise_api.tenant_dao, "update", update)
    monkeypatch.setattr(enterprise_api, "write_admin_audit", AsyncMock())

    # When an enabled model is added.
    await enterprise_api.add_llm_model(_new_model_request(enabled=True), current_user=_org_admin())

    # Then no slot changed, and the guests still get the new key.
    update.assert_not_awaited()
    assert scheduled == [f"push company models tenant={_TENANT}"]


@pytest.mark.asyncio
async def test_adding_a_disabled_company_model_does_not_schedule_the_guest_push(monkeypatch, scheduled):
    # Given a company whose primary and fallback are both taken.
    model = replace(_model("extra"), enabled=False)
    tenant = SimpleNamespace(id=_TENANT, default_model_id=uuid.uuid4(), default_fallback_model_id=uuid.uuid4())
    monkeypatch.setattr(enterprise_api.llm_model_dao, "create", AsyncMock(return_value=model))
    monkeypatch.setattr(enterprise_api.tenant_dao, "get", AsyncMock(return_value=tenant))
    monkeypatch.setattr(enterprise_api, "write_admin_audit", AsyncMock())

    # When a disabled model is added.
    await enterprise_api.add_llm_model(_new_model_request(enabled=False), current_user=_org_admin())

    # Then no guest has anything new to receive.
    assert scheduled == []


@pytest.mark.asyncio
async def test_activating_a_subscription_model_schedules_the_guest_push(monkeypatch, scheduled):
    # Given a connected subscription row in a company without a primary.
    model = _model("subscription")
    tenant = SimpleNamespace(id=_TENANT, default_model_id=None, default_fallback_model_id=None)
    monkeypatch.setattr(enterprise_llm.tenant_dao, "get", AsyncMock(return_value=tenant))
    monkeypatch.setattr(enterprise_llm.tenant_dao, "update", AsyncMock())
    monkeypatch.setattr(enterprise_llm.agent_dao, "mirror_company_models", AsyncMock(return_value=0))

    # When
    await enterprise_llm.activate_pool_model_for_tenant(model)

    # Then
    assert scheduled == [f"push company models tenant={_TENANT}"]


class _HeldPass:
    """Stands in for the guest write of a pass: records each written primary and holds the first write until released.

    ``failing_write`` is the number of the write, counted from 1, that raises an error the pass does not catch.
    """

    def __init__(self, monkeypatch) -> None:
        self.model = _model("old-main")
        self.written: list[str] = []
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.failing_write = 0

        async def bundle(_agent: AgentRecord) -> ModelBundle:
            return ModelBundle(self.model)

        async def write(_agent: AgentRecord, loaded: ModelBundle, _selected: object) -> None:
            assert loaded.primary is not None
            self.written.append(loaded.primary.model)
            number = len(self.written)
            if number == 1:
                self.entered.set()
                await self.release.wait()
            if number == self.failing_write:
                raise RuntimeError("write broke")

        monkeypatch.setattr(push, "load_agent_model_bundle", bundle)
        monkeypatch.setattr(push, "apply_guest_model", write)


@pytest.mark.asyncio
async def test_edits_during_a_pass_share_one_following_pass(monkeypatch, tmp_path):
    # Given a pass held in the middle of writing the company's one guest.
    guest = _agent()
    _ = _push_world(monkeypatch, tmp_path, [guest], needing=set())
    listing = AsyncMock(return_value=[guest])
    monkeypatch.setattr(push.agent_dao, "list_for_tenant", listing)
    held = _HeldPass(monkeypatch)
    pushes = [asyncio.create_task(push.push_company_models_to_guests(_TENANT))]
    try:
        await asyncio.wait_for(held.entered.wait(), 5)
        # When the model is edited and four more pushes arrive while that pass runs.
        held.model = _model("new-main")
        pushes += [asyncio.create_task(push.push_company_models_to_guests(_TENANT)) for _ in range(4)]
        await asyncio.sleep(0)
    finally:
        held.release.set()
    await asyncio.wait_for(asyncio.gather(*pushes), 5)

    # Then they share one following pass, which writes the new model, and nothing stays behind.
    assert listing.await_count == 2
    assert held.written == ["old-main", "new-main"]
    assert push._company_passes == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["cancelled", "failed"])
async def test_a_waiting_edit_gets_its_own_pass_when_the_running_one_ends_early(monkeypatch, tmp_path, ending):
    # Given a held pass and a second push waiting for it.
    guest = _agent()
    _ = _push_world(monkeypatch, tmp_path, [guest], needing=set())
    held = _HeldPass(monkeypatch)
    pushes = [asyncio.create_task(push.push_company_models_to_guests(_TENANT))]
    try:
        await asyncio.wait_for(held.entered.wait(), 5)
        held.model = _model("new-main")
        pushes.append(asyncio.create_task(push.push_company_models_to_guests(_TENANT)))
        await asyncio.sleep(0)
        # When the running pass is cancelled, or its guest write fails with an error the pass does not catch.
        if ending == "cancelled":
            _ = pushes[0].cancel()
        else:
            held.failing_write = 1
    finally:
        held.release.set()
    first, second = await asyncio.wait_for(asyncio.gather(*pushes, return_exceptions=True), 5)

    # Then the waiting push runs a complete pass of its own, and the company is not left marked as running.
    assert isinstance(first, asyncio.CancelledError if ending == "cancelled" else RuntimeError)
    assert second is None
    assert held.written == ["old-main", "new-main"]
    assert push._company_passes == {}


@pytest.mark.asyncio
async def test_a_following_pass_that_fails_is_not_taken_for_a_finished_one(monkeypatch, tmp_path):
    # Given two pushes waiting behind a held pass, and a guest write that fails in the pass the first of them runs.
    guest = _agent()
    _ = _push_world(monkeypatch, tmp_path, [guest], needing=set())
    held = _HeldPass(monkeypatch)
    held.failing_write = 2
    pushes = [asyncio.create_task(push.push_company_models_to_guests(_TENANT))]
    try:
        await asyncio.wait_for(held.entered.wait(), 5)
        held.model = _model("new-main")
        pushes += [asyncio.create_task(push.push_company_models_to_guests(_TENANT)) for _ in range(2)]
        await asyncio.sleep(0)
    finally:
        held.release.set()
    first, second, third = await asyncio.wait_for(asyncio.gather(*pushes, return_exceptions=True), 5)

    # Then the last push runs the pass itself.
    assert (first, third) == (None, None)
    assert isinstance(second, RuntimeError)
    assert held.written == ["old-main", "new-main", "new-main"]
    assert push._company_passes == {}


@pytest.mark.asyncio
async def test_a_login_wave_does_not_delay_the_next_pass(monkeypatch, tmp_path):
    # Given a running guest that needs a login, and a first login wave that does not end.
    guest = _agent(status=AgentStatus.RUNNING, container_id="container-1")
    _ = _push_world(monkeypatch, tmp_path, [guest], needing={guest.id})
    held = _HeldPass(monkeypatch)
    held.release.set()  # this test holds the wave, not a write
    entered, finish = asyncio.Event(), asyncio.Event()
    overlapped = LoginImportWave(guests=1, overlapped=True)

    async def wave(_tenant_id: uuid.UUID, _agent_ids: list[uuid.UUID], *, wait_for_busy: bool) -> LoginImportWave:
        if entered.is_set():
            return overlapped
        entered.set()
        await finish.wait()
        return LoginImportWave(guests=1, restarted=1)

    monkeypatch.setattr(push, "restart_guests_for_login_import", wave)
    first = asyncio.create_task(push.push_company_models_to_guests(_TENANT))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        # When another edit arrives while that wave still runs.
        held.model = _model("new-main")
        answer = await asyncio.wait_for(push.push_company_models_to_guests(_TENANT, wait_for_busy=False), 5)

        # Then its pass writes the guest and answers with its own wave.
        assert held.written == ["old-main", "new-main"]
        assert answer == overlapped
        assert not first.done()
    finally:
        finish.set()
    await asyncio.wait_for(first, 5)


@pytest.mark.asyncio
async def test_callers_that_share_a_pass_keep_their_own_busy_rule(monkeypatch, tmp_path):
    # Given a held pass over one guest, after which the company has another guest.
    early = _agent(status=AgentStatus.RUNNING, container_id="container-1")
    late = _agent(status=AgentStatus.RUNNING, container_id="container-2")
    _ = _push_world(monkeypatch, tmp_path, [early, late], needing={early.id, late.id})
    listing = AsyncMock(side_effect=[[early], [late]])
    monkeypatch.setattr(push.agent_dao, "list_for_tenant", listing)
    held = _HeldPass(monkeypatch)
    wave = AsyncMock(return_value=None)
    monkeypatch.setattr(push, "restart_guests_for_login_import", wave)
    pushes = [asyncio.create_task(push.push_company_models_to_guests(_TENANT))]
    try:
        await asyncio.wait_for(held.entered.wait(), 5)
        # When two more pushes arrive, one from an admin route and one from the renewal loop.
        pushes.append(asyncio.create_task(push.push_company_models_to_guests(_TENANT)))
        pushes.append(asyncio.create_task(push.push_company_models_to_guests(_TENANT, wait_for_busy=False)))
        await asyncio.sleep(0)
    finally:
        held.release.set()
    await asyncio.wait_for(asyncio.gather(*pushes), 5)

    # Then both hand the guests of the one pass they share to a wave, each with its own rule.
    assert listing.await_count == 2
    held_pass, *shared = [(call.args[1], call.kwargs["wait_for_busy"]) for call in wave.await_args_list]
    assert held_pass == ([early.id], True)
    assert sorted(shared) == [([late.id], False), ([late.id], True)]


@pytest.mark.asyncio
async def test_passes_of_different_companies_do_not_wait_for_each_other(monkeypatch, tmp_path):
    # Given a held pass of one company, and a second company without agents.
    guest = _agent()
    _ = _push_world(monkeypatch, tmp_path, [guest], needing=set())
    other = uuid.uuid4()
    listing = AsyncMock(side_effect=lambda tenant_id: [guest] if tenant_id == _TENANT else [])
    monkeypatch.setattr(push.agent_dao, "list_for_tenant", listing)
    held = _HeldPass(monkeypatch)
    first = asyncio.create_task(push.push_company_models_to_guests(_TENANT))
    try:
        await asyncio.wait_for(held.entered.wait(), 5)
        # When the second company is pushed, then it ends while the first company's pass is still held.
        assert await asyncio.wait_for(push.push_company_models_to_guests(other), 5) is None
        assert not first.done()
    finally:
        held.release.set()
    await asyncio.wait_for(first, 5)


@pytest.mark.asyncio
async def test_a_pass_ignores_a_memoized_agent_row(monkeypatch, tmp_path):
    # Given a task that memoized a guest's row before its models were edited, as the renewal loop can.
    guest = _agent()
    _ = _push_world(monkeypatch, tmp_path, [guest], needing=set())
    stale, current = _model("old-main"), _model("new-main")
    models = {row.id: row for row in (stale, current)}
    monkeypatch.setattr(llm_model_dao, "get_many", AsyncMock(side_effect=lambda ids: [models[i] for i in ids]))

    async def get_memoized(agent_id: uuid.UUID) -> AgentRecord:
        cached = memo_get("agent", agent_id)
        return cached if isinstance(cached, AgentRecord) else replace(guest, primary_model_id=current.id)

    monkeypatch.setattr(push.agent_dao, "get", get_memoized)
    memo_set("agent", guest.id, replace(guest, primary_model_id=stale.id))

    # When the company's models are pushed from that task.
    await push.push_company_models_to_guests(_TENANT)

    # Then the guest gets the current model, not the remembered one.
    assert _defaults_model(tmp_path / str(guest.id)) == {"primary": "anthropic/new-main"}
