"""Every entry point that writes a guest's configuration does it on the guest-config lane, never beside a running loop."""

import json
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.core.json_types import JsonObject
from app.core.thread_slots import SlotsBusyError
from app.dao.llm_dao import llm_model_dao
from app.records.agent import AgentRecord
from app.records.gateway_message import GatewayMessageRecord
from app.records.llm import LLMModelRecord
from app.records.openclaw_dispatch import SharedClaim
from app.services import (
    agent_mcp,
    agent_mcp_sync,
    openclaw_company_models as push,
    openclaw_native_claims as claims,
    openclaw_shared_dispatch as shared,
    openclaw_update_exclusion,
)
from app.services.agent_manager import AgentManager, agent_manager
from app.services.guest_admission import GuestStartPreflightError
from app.services.guest_config_lane import GUEST_CONFIG_LANE, WAITERS_PER_THREAD
from app.services.llm.turn import ModelBundle
from app.services.openclaw_guest_config import GuestConfigWriteError, apply_guest_model
from app.services.openclaw_model_selection import ResolvedModel
from guest_config_fakes import (
    BLOCKING_CALLS,
    BlockingCalls,
    api_key_model,
    blocking,
    guest_dir,
    guest_root,
    saturate,
    subscription_model,
)
from test_guest_start_safety import Docker, env
from test_openclaw_shared_dispatch import agent, lock_order
from thread_lane_fixtures import forbid_shared_threads

__all__ = ["agent", "blocking", "env", "guest_root", "lock_order"]


def resolved(model: LLMModelRecord) -> ResolvedModel:
    return ResolvedModel(ModelBundle(primary=model), model)


def shared_claim(agent: AgentRecord) -> SharedClaim:
    return SharedClaim(uuid4(), agent.id, "", "hi", "primary", "xai/grok-4.8", "test", datetime.now(UTC))


async def test_an_ordinary_claim_writes_the_guest_config_on_the_lane_before_it_commits(
    agent: AgentRecord,
    lock_order: list[str],
    blocking: BlockingCalls,
    guest_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model = subscription_model()
    message = GatewayMessageRecord(id=uuid4(), agent_id=agent.id, content="hi", guest_model_ref="xai/grok-4.8")
    _ = guest_dir(guest_root, agent.id)
    blocking.order = lock_order
    monkeypatch.setattr(claims, "load_agent_for_gated_work", AsyncMock(return_value=agent))
    monkeypatch.setattr(claims.gateway_message_dao, "claim_ordinary_head", AsyncMock(return_value=message))
    monkeypatch.setattr(claims, "resolve_stored_model", AsyncMock(return_value=resolved(model)))
    with forbid_shared_threads(monkeypatch):
        assert await claims.claim_ordinary_turn(agent, message.id) is message
    blocking.assert_only_on_the_lane()
    assert lock_order[:5] == ["guest", "begin", "tenant", "owner", "agent"]
    assert set(lock_order[5:-1]) == BLOCKING_CALLS
    assert lock_order[-1] == "commit"


async def test_an_ordinary_claim_whose_config_cannot_be_written_rolls_back_and_hands_the_head_to_nobody(
    agent: AgentRecord, lock_order: list[str], guest_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = api_key_model("opus")
    message = GatewayMessageRecord(id=uuid4(), agent_id=agent.id, content="hi", guest_model_ref="anthropic/opus")
    _ = guest_dir(guest_root, agent.id)
    monkeypatch.setattr(claims, "load_agent_for_gated_work", AsyncMock(return_value=agent))
    monkeypatch.setattr(claims.gateway_message_dao, "claim_ordinary_head", AsyncMock(return_value=message))
    monkeypatch.setattr(claims, "resolve_stored_model", AsyncMock(return_value=resolved(model)))
    monkeypatch.setattr(AgentManager, "_atomic_write_json", Mock(side_effect=OSError("private path")))
    with pytest.raises(GuestConfigWriteError) as refused:
        _ = await claims.claim_ordinary_turn(agent, message.id)
    assert isinstance(refused.value.__cause__, OSError)
    assert lock_order[-1] == "rollback"


async def test_a_shared_claim_writes_the_guest_config_on_the_lane_before_it_claims_the_head(
    agent: AgentRecord, blocking: BlockingCalls, guest_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claim, message = shared_claim(agent), GatewayMessageRecord(id=uuid4(), agent_id=agent.id, content="hi")
    _ = guest_dir(guest_root, agent.id)

    async def claim_head(claimed: SharedClaim) -> GatewayMessageRecord:
        assert claimed is claim
        blocking.order.append("claim")
        return message

    monkeypatch.setattr(shared.gateway_message_dao, "claim_head", claim_head)
    with forbid_shared_threads(monkeypatch):
        result = await shared._deliver(agent, claim, resolved(subscription_model()), None)
    assert result.message is message
    blocking.assert_only_on_the_lane()
    assert blocking.order[-1] == "claim"


async def test_a_shared_claim_whose_config_cannot_be_written_is_blocked_and_claims_nothing(
    agent: AgentRecord, guest_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ = guest_dir(guest_root, agent.id)
    claim_head = AsyncMock()
    monkeypatch.setattr(shared.gateway_message_dao, "claim_head", claim_head)
    monkeypatch.setattr(AgentManager, "_atomic_write_json", Mock(side_effect=OSError("private path")))
    result = await shared._deliver(agent, shared_claim(agent), resolved(api_key_model("opus")), None)
    assert (result.message, result.blocked) == (None, "config_unwritable")
    claim_head.assert_not_awaited()


async def test_a_company_push_writes_each_guest_config_on_the_lane(
    blocking: BlockingCalls, guest_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, new = uuid4(), subscription_model()
    guest = AgentRecord(id=uuid4(), name="A", creator_id=uuid4(), tenant_id=tenant, primary_model_id=new.id)
    path = guest_dir(guest_root, guest.id) / "openclaw.json"
    _ = await agent_manager.write_guest_config_async(guest, primary=api_key_model("old"))
    blocking.reset()
    monkeypatch.setattr(push.agent_dao, "list_for_tenant", AsyncMock(return_value=[guest]))
    monkeypatch.setattr(push.agent_dao, "get", AsyncMock(return_value=guest))
    monkeypatch.setattr(push, "load_agent_model_bundle", AsyncMock(return_value=ModelBundle(primary=new)))
    monkeypatch.setattr(openclaw_update_exclusion, "assert_no_active_run", AsyncMock())
    monkeypatch.setattr(openclaw_update_exclusion, "assert_transfer_ready", AsyncMock())
    await push.push_company_models_to_guests(tenant)
    blocking.assert_only_on_the_lane()
    assert json.loads(path.read_text())["agents"]["defaults"]["model"]["primary"] == "xai/grok-4.8"


async def test_an_mcp_restore_writes_the_missing_guest_config_on_the_lane(
    blocking: BlockingCalls, guest_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, server = uuid4(), {"transport": "streamable-http", "url": "https://mcp.test/"}
    model = subscription_model(tenant)
    guest = AgentRecord(id=uuid4(), name="A", creator_id=uuid4(), tenant_id=tenant, primary_model_id=model.id)
    path = guest_root / str(guest.id) / "openclaw.json"
    monkeypatch.setattr(agent_mcp_sync, "desired_servers", AsyncMock(return_value={"docs": server}))
    monkeypatch.setattr(llm_model_dao, "get_many", AsyncMock(return_value=[model]))
    with forbid_shared_threads(monkeypatch):
        await agent_mcp_sync.restore_existing_guest(agent_manager, guest)
    blocking.assert_only_on_the_lane()
    assert json.loads(path.read_text())["mcp"]["servers"] == {"docs": server}


async def test_a_saturated_lane_refuses_a_claim_and_an_mcp_publication_before_anything_starts(
    agent: AgentRecord, blocking: BlockingCalls, guest_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server: JsonObject = {"transport": "streamable-http", "url": "https://mcp.test/"}
    path = guest_dir(guest_root, agent.id) / "openclaw.json"
    bundle = ModelBundle(primary=api_key_model("opus"))
    monkeypatch.setattr(agent_mcp_sync, "desired_servers", AsyncMock(return_value={"docs": server}))
    monkeypatch.setattr(agent_mcp.agent_mcp_server_dao, "save", AsyncMock())
    monkeypatch.setattr(agent_mcp, "flush_request_transaction", AsyncMock())
    held = saturate(GUEST_CONFIG_LANE, GUEST_CONFIG_LANE.size * (1 + WAITERS_PER_THREAD))
    try:
        with pytest.raises(GuestConfigWriteError) as claim:
            await apply_guest_model(agent, bundle, None)
        with pytest.raises(HTTPException) as publication:
            _ = await agent_mcp._publish(agent, "docs", server)
    finally:
        await held.release()
    assert isinstance(claim.value.__cause__, SlotsBusyError)
    assert (publication.value.status_code, publication.value.detail, publication.value.headers) == (
        503,
        {"code": "mcp_saved_sync_pending", "saved": True, "sync_error": "mcp_config_busy"},
        {"Retry-After": str(SlotsBusyError.retry_after_seconds)},
    )
    assert (blocking.threads, path.exists()) == ([], False)
    await apply_guest_model(agent, bundle, None)
    blocking.assert_off_the_loop()
    assert path.is_file()


async def test_a_start_rehearses_then_installs_the_guest_state_on_the_lane(
    env: tuple[AgentManager, Docker, AgentRecord], blocking: BlockingCalls
) -> None:
    manager, _, agent = env
    assert await manager.replace_container(agent) == agent.container_id
    blocking.assert_off_the_loop()
    live = manager._agent_dir(agent.id) / "openclaw.json"
    staged = [i for i, path in enumerate(blocking.written) if path.parent.name.startswith("maraclaw-guest-stage-")]
    assert staged
    assert staged[0] < blocking.written.index(live)


async def test_a_start_refused_by_a_saturated_lane_is_a_retried_preflight_that_touches_nothing(
    env: tuple[AgentManager, Docker, AgentRecord], blocking: BlockingCalls
) -> None:
    manager, docker, agent = env
    held = saturate(GUEST_CONFIG_LANE, GUEST_CONFIG_LANE.size * (1 + WAITERS_PER_THREAD))
    try:
        with pytest.raises(GuestStartPreflightError) as refused:
            _ = await manager.replace_container(agent)
    finally:
        await held.release()
    assert isinstance(refused.value.__cause__, SlotsBusyError)
    assert refused.value.code == "runtime_failed"
    assert (agent.container_id, docker.removed, docker.runs, blocking.threads) == ("old", [], [], [])
