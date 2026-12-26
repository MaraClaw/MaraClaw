"""Starts reconcile missing managed variables without replacing current or unverified guests."""

import hashlib
from collections.abc import AsyncGenerator
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from pywhales.components.container.models import ContainerConfig, Mount

from app.core.domain.agents import AgentStatus
from app.core.json_types import JsonObject
from app.dao.agent_dao import agent_dao
from app.dao.agent_mcp_dao import agent_mcp_server_dao
from app.records.agent import AgentRecord
from app.services import agent_manager as module, agent_materialize, agent_mcp_config
from app.services.agent_manager import AgentManager
from app.services.agent_mcp_sync import encrypted_record
from app.services.guest_admission import GuestStartPreflightError
from app.services.guest_identity import AGENT_LABEL
from app.services.storage_runtime.base import StorageEntry
from app.services.storage_runtime.local import LocalStorageBackend
from app.services.workspace_mirror import ReconcileReport
from test_guest_start_replay import env, ready_guest
from test_guest_start_safety import Docker

__all__ = ["env", "ready_guest"]

WORKSPACE_ID = "86c21f335599449fb992"
OLD_IMAGE = "sha256:" + "a" * 64


@pytest.fixture
def stopped_guest(
    env: tuple[AgentManager, Docker, AgentRecord], monkeypatch: pytest.MonkeyPatch
) -> tuple[AgentManager, Docker, AgentRecord]:
    manager, docker, agent = env
    monkeypatch.setattr(module.settings, "TAVILY_PROXY_ENABLED", False)
    agent.primary_workspace_id = WORKSPACE_ID
    agent.status = AgentStatus.STOPPED
    guest = docker.guests["old"]
    guest.image = OLD_IMAGE
    guest.state.status = "exited"
    guest.config = ContainerConfig(
        labels={AGENT_LABEL: str(agent.id)},
        env=[
            "OPENCLAW_GATEWAY_TOKEN=old-test-token",
            "HOME=/home/node",
            "OPENCLAW_HOME=/home/node",
            "OPENCLAW_STATE_DIR=/home/node/custom-state",
            "OPENCLAW_CONFIG_PATH=/home/node/custom-state/openclaw.json",
            "MARACLAW_API_BASE=http://legacy.example?x=y",
            f"PRIMARY_WORKSPACE_ID={WORKSPACE_ID}",
            "EXTRA_FROM_IMAGE=",
        ],
    )
    guest.mounts = [
        Mount(type="bind", source=str(manager._agent_dir(agent.id)), destination="/home/node/custom-state", rw=True)
    ]
    return manager, docker, agent


@pytest.mark.parametrize("missing", ["PRIMARY_WORKSPACE_ID", "MARACLAW_GATEWAY_API_KEY"])
async def test_stopped_guest_missing_managed_environment_recreates_on_same_image(
    stopped_guest: tuple[AgentManager, Docker, AgentRecord], missing: str
) -> None:
    manager, docker, agent = stopped_guest
    directory = manager._agent_dir(agent.id)
    marker = directory / "state-marker"
    _ = marker.write_bytes(b"keep agent state")
    guest = docker.guests["old"]
    if missing == "PRIMARY_WORKSPACE_ID":
        # A bare name unsets a variable in Docker; it is not equivalent to KEY=.
        guest.config.env[-2] = "PRIMARY_WORKSPACE_ID"
    else:
        _ = (directory / ".maraclaw-gateway-key").write_text("test-only-key", encoding="utf-8")

    result = await manager.start_container(agent)

    assert result == agent.container_id == "created-1"
    assert agent.status == AgentStatus.RUNNING
    assert docker.images == [OLD_IMAGE]
    assert docker.removed == ["old"]
    assert len(docker.runs) == 1
    sent = docker.runs[0]["envs"]
    assert isinstance(sent, dict)
    assert sent[missing] == (WORKSPACE_ID if missing == "PRIMARY_WORKSPACE_ID" else "test-only-key")
    volumes = docker.runs[0]["volumes"]
    assert isinstance(volumes, list)
    assert (str(directory), "/home/node/custom-state", "rw") in volumes
    assert marker.read_bytes() == b"keep agent state"


async def test_env_recreation_keeps_guest_edits_and_syncs_saved_mcp_config(
    stopped_guest: tuple[AgentManager, Docker, AgentRecord], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    manager, docker, agent = stopped_guest
    del docker.guests["old"].config.env[-2]
    directory = manager._agent_dir(agent.id)
    database = directory / "workspace/data.db"
    database.parent.mkdir()
    _ = database.write_bytes(b"newer guest contents")

    # Use a separate durable store to exercise the real out-of-mirror-scope materialization rule.
    store_path = tmp_path / "durable-storage"
    store_path.mkdir()
    store = LocalStorageBackend(str(store_path))
    await store.write_bytes(f"{agent.id}/workspace/data.db", b"older stored contents")

    async def list_files(prefix: str) -> AsyncGenerator[StorageEntry]:
        async for entry in store.walk(prefix.rstrip("/")):
            if not entry.is_dir:
                yield entry

    monkeypatch.setattr(store, "list_files_flat", list_files)
    monkeypatch.setattr(agent_materialize, "durable_store", lambda: store)
    monkeypatch.setattr(agent_materialize, "reconcile_agent", AsyncMock(return_value=ReconcileReport()))

    async def materialize(agent_id: UUID, *, restored: frozenset[str] = frozenset()) -> Path:
        _ = await agent_materialize.materialize_agent_files(store, str(agent_id), directory, restored=restored)
        return directory

    monkeypatch.setattr(manager, "_materialize_agent_dir", materialize)
    saved: JsonObject = {"transport": "sse", "url": "https://mcp.invalid/sse"}
    record = encrypted_record(agent.id, "saved", saved)
    monkeypatch.setattr(agent_mcp_server_dao, "list_for_agent", AsyncMock(return_value=[record]))

    assert await manager.start_container(agent) == "created-1"
    assert database.read_bytes() == b"newer guest contents"
    assert agent_mcp_config.config_servers(agent_mcp_config.read_config(directory / "openclaw.json"))["saved"] == saved


@pytest.mark.parametrize("scenario", ["current", "running", "different-mount"])
async def test_start_keeps_container_when_env_recreation_is_unneeded_or_unsafe(
    stopped_guest: tuple[AgentManager, Docker, AgentRecord], scenario: str, tmp_path: Path
) -> None:
    manager, docker, agent = stopped_guest
    guest = docker.guests["old"]
    if scenario != "current":
        del guest.config.env[-2]
    if scenario == "running":
        guest.state.status = "running"
    if scenario == "different-mount":
        guest.mounts[0].source = str(tmp_path / "not-this-agents-state")

    assert await manager.start_container(agent) == "old"
    assert agent.status == AgentStatus.RUNNING
    assert docker.runs == docker.removed == []


@pytest.mark.parametrize("recreated", [False, True])
async def test_a_link_at_the_key_file_neither_stops_a_start_nor_gives_the_guest_what_it_leads_to(
    stopped_guest: tuple[AgentManager, Docker, AgentRecord], recreated: bool, tmp_path: Path
) -> None:
    manager, docker, agent = stopped_guest
    if recreated:
        del docker.guests["old"].config.env[-2]
    outside, key = tmp_path / "outside-the-agent", manager._agent_dir(agent.id) / ".maraclaw-gateway-key"
    _ = outside.write_text("not a guest credential", encoding="utf-8")
    key.symlink_to(outside)

    assert await manager.start_container(agent) == ("created-1" if recreated else "old")

    assert agent.status == AgentStatus.RUNNING
    assert not key.is_symlink()
    assert "not a guest credential" not in str(docker.runs)
    assert outside.read_text(encoding="utf-8") == "not a guest credential"


async def test_missing_environment_preserves_original_when_preflight_fails(
    stopped_guest: tuple[AgentManager, Docker, AgentRecord],
) -> None:
    manager, docker, agent = stopped_guest
    del docker.guests["old"].config.env[-2]
    docker.image_present = False

    with pytest.raises(GuestStartPreflightError) as failure:
        await manager.start_container(agent)

    assert failure.value.code == "runtime_failed"
    assert agent.container_id == "old"
    assert docker.guests["old"].state.status == "exited"
    assert docker.removed == docker.runs == []


KEY = "oc-the-key-of-this-agent"
TOKEN = "old-test-token"


@pytest.fixture
def keyed_guest(
    stopped_guest: tuple[AgentManager, Docker, AgentRecord], monkeypatch: pytest.MonkeyPatch
) -> tuple[AgentManager, Docker, AgentRecord, list[dict[str, object]]]:
    """A stopped guest with its key, and the writes to its database row."""
    manager, docker, agent = stopped_guest
    agent.api_key_hash = hashlib.sha256(KEY.encode()).hexdigest()
    docker.guests["old"].config.env.append(f"MARACLAW_GATEWAY_API_KEY={KEY}")
    directory = manager._agent_dir(agent.id)
    _ = (directory / ".maraclaw-gateway-key").write_text(KEY, encoding="utf-8")
    _ = (directory / ".openclaw-gateway-token").write_text(TOKEN, encoding="utf-8")
    writes: list[dict[str, object]] = []

    async def update(*, db_obj: AgentRecord, obj_in: dict[str, object]) -> AgentRecord:
        writes.append(obj_in)
        return db_obj

    monkeypatch.setattr(agent_dao, "update", update)
    return manager, docker, agent, writes


async def test_a_regenerated_key_reaches_a_guest_that_is_stopped_and_started(
    keyed_guest: tuple[AgentManager, Docker, AgentRecord, list[dict[str, object]]],
) -> None:
    manager, docker, agent, writes = keyed_guest
    agent.api_key_hash = hashlib.sha256(b"oc-regenerated").hexdigest()
    _ = (manager._agent_dir(agent.id) / ".maraclaw-gateway-key").write_text("oc-regenerated", encoding="utf-8")

    assert await manager.start_container(agent) == "created-1"

    envs = docker.runs[0]["envs"]
    assert isinstance(envs, dict)
    assert envs["MARACLAW_GATEWAY_API_KEY"] == "oc-regenerated"
    assert writes == []
