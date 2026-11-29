"""Starts reconcile missing managed variables without replacing current or unverified guests."""

from pathlib import Path

import pytest
from pywhales.components.container.models import ContainerConfig, Mount

from app.core.domain.agents import AgentStatus
from app.records.agent import AgentRecord
from app.services import agent_manager as module
from app.services.agent_manager import AgentManager
from app.services.guest_admission import GuestStartPreflightError
from app.services.guest_identity import AGENT_LABEL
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


@pytest.mark.parametrize("refusal", ["missing-image", "unsafe-key-file"])
async def test_missing_environment_preserves_original_when_preflight_fails(
    stopped_guest: tuple[AgentManager, Docker, AgentRecord], refusal: str, tmp_path: Path
) -> None:
    manager, docker, agent = stopped_guest
    del docker.guests["old"].config.env[-2]
    if refusal == "missing-image":
        docker.image_present = False
    else:
        outside = tmp_path / "outside-the-agent"
        _ = outside.write_text("not a guest credential", encoding="utf-8")
        (manager._agent_dir(agent.id) / ".maraclaw-gateway-key").symlink_to(outside)

    with pytest.raises(GuestStartPreflightError) as failure:
        await manager.start_container(agent)

    assert failure.value.code == "runtime_failed"
    assert agent.container_id == "old"
    assert docker.guests["old"].state.status == "exited"
    assert docker.removed == docker.runs == []
