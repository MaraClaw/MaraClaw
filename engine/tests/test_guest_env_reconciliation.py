"""Starts reconcile missing managed variables without replacing current or unverified guests."""

import hashlib
from collections.abc import AsyncGenerator, Sequence
from pathlib import Path, PurePosixPath
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from pywhales.components.container.models import ContainerConfig, Mount

from app.core.domain.agents import AgentStatus
from app.core.json_types import JsonObject
from app.dao.agent_dao import agent_dao
from app.dao.agent_mcp_dao import agent_mcp_server_dao
from app.records.agent import AgentRecord
from app.services import (
    agent_manager as module,
    agent_materialize,
    agent_mcp_config,
    guest_folder_copies,
    guest_start,
    openclaw_keys,
)
from app.services.agent_manager import AgentManager
from app.services.agent_mcp_sync import encrypted_record
from app.services.guest_admission import GuestStartPreflightError
from app.services.guest_identity import AGENT_LABEL
from app.services.openclaw_update_floor import state_version
from app.services.storage_runtime.base import StorageEntry
from app.services.storage_runtime.local import LocalStorageBackend
from app.services.workspace_mirror import ReconcileReport
from host_disk_fakes import FLOOR, fake_disk
from openclaw_update_fakes import write_state_db
from test_guest_folder_copies import docker_cli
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


@pytest.mark.parametrize("recreated", [False, True])
async def test_a_guest_whose_config_the_engine_cannot_read_starts_with_a_new_one(
    stopped_guest: tuple[AgentManager, Docker, AgentRecord], recreated: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager, docker, agent = stopped_guest
    if recreated:
        del docker.guests["old"].config.env[-2]
    saved: JsonObject = {"transport": "sse", "url": "https://mcp.invalid/sse"}
    record = encrypted_record(agent.id, "saved", saved)
    monkeypatch.setattr(agent_mcp_server_dao, "list_for_agent", AsyncMock(return_value=[record]))
    directory = manager._agent_dir(agent.id)
    _ = (directory / "openclaw.json").write_text('{"gateway": {}, // my own note\n}', encoding="utf-8")

    assert await manager.start_container(agent) == ("created-1" if recreated else "old")

    assert agent.status == AgentStatus.RUNNING
    config = agent_mcp_config.read_config(directory / "openclaw.json")
    assert "agents" in config
    assert agent_mcp_config.config_servers(config) == {"saved": saved}
    (aside,) = directory.glob(".maraclaw-displaced-*-openclaw.json")
    assert "my own note" in aside.read_text(encoding="utf-8")


@pytest.mark.parametrize("recreated", [False, True])
async def test_a_start_brings_back_what_the_guest_moved_into_its_container(
    stopped_guest: tuple[AgentManager, Docker, AgentRecord], recreated: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager, docker, agent = stopped_guest
    if recreated:
        del docker.guests["old"].config.env[-2]
    directory = manager._agent_dir(agent.id)
    (directory / "state").symlink_to("/home/node/state")

    def copy(
        _client: object, container: str, agent_dir: Path, path: PurePosixPath, **_options: object
    ) -> Sequence[PurePosixPath]:
        assert docker.removed == docker.runs == []
        assert (container, agent_dir, path) == ("old", directory, PurePosixPath("state"))
        (directory / "state").unlink()
        (directory / "state").mkdir()
        _ = (directory / "state/note").write_text("history", encoding="utf-8")
        return ()

    monkeypatch.setattr(guest_folder_copies, "bring_back_folder", copy)

    assert await manager.start_container(agent) == ("created-1" if recreated else "old")

    assert (directory / "state/note").read_text(encoding="utf-8") == "history"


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


def lose(path: Path, how: str, outside: Path) -> None:
    """Leave a guest without the file at ``path``, in one of the ways it can bring that about itself."""
    path.unlink(missing_ok=True)
    match how:
        case "link":
            _ = outside.write_text("theirs", encoding="utf-8")
            path.symlink_to(outside)
        case "folder":
            path.mkdir()
        case "other-content":
            _ = path.write_text("oc-something-else", encoding="utf-8")
        case "unreadable":
            _ = path.write_text("oc-something-else", encoding="utf-8")
            path.chmod(0)
        case _:
            assert how == "missing"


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


@pytest.mark.parametrize("recreated", [False, True])
@pytest.mark.parametrize("how", ["link", "folder", "other-content", "unreadable", "missing"])
async def test_a_guest_that_lost_its_key_gets_it_back_at_its_next_start(
    keyed_guest: tuple[AgentManager, Docker, AgentRecord, list[dict[str, object]]],
    tmp_path: Path,
    how: str,
    recreated: bool,
) -> None:
    manager, docker, agent, writes = keyed_guest
    key = manager._agent_dir(agent.id) / ".maraclaw-gateway-key"
    lose(key, how, tmp_path / "outside")
    if recreated:
        docker.guests["old"].config.env = [f"MARACLAW_GATEWAY_API_KEY={KEY}"]

    assert await manager.start_container(agent) == ("created-1" if recreated else "old")

    assert (key.read_text(encoding="utf-8"), key.lstat().st_mode & 0o777) == (KEY, 0o600)
    assert writes == []
    if recreated:
        envs = docker.runs[0]["envs"]
        assert isinstance(envs, dict)
        assert envs["MARACLAW_GATEWAY_API_KEY"] == KEY


@pytest.mark.parametrize("container", ["stopped", "gone"])
async def test_a_key_that_is_nowhere_left_is_replaced_by_a_new_one(
    keyed_guest: tuple[AgentManager, Docker, AgentRecord, list[dict[str, object]]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    container: str,
) -> None:
    manager, docker, agent, writes = keyed_guest
    dropped: list[UUID] = []
    monkeypatch.setattr(openclaw_keys, "drop_cached_agent", dropped.append)
    key = manager._agent_dir(agent.id) / ".maraclaw-gateway-key"
    lose(key, "link", tmp_path / "outside")
    _ = docker.guests["old"].config.env.pop()
    if container == "gone":
        docker.guests.clear()

    _ = await manager.start_container(agent)

    new = key.read_text(encoding="utf-8")
    assert new.startswith("oc-")
    assert new != KEY
    assert writes == [{"api_key_hash": hashlib.sha256(new.encode()).hexdigest()}]
    assert dropped == [agent.id]
    ((envs),) = [run["envs"] for run in docker.runs]
    assert isinstance(envs, dict)
    assert envs["MARACLAW_GATEWAY_API_KEY"] == new
    assert (tmp_path / "outside").read_text(encoding="utf-8") == "theirs"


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


async def test_an_agent_without_a_key_gets_none(
    keyed_guest: tuple[AgentManager, Docker, AgentRecord, list[dict[str, object]]],
) -> None:
    """A company transfer takes the key away; only a manager gives the agent another."""
    manager, docker, agent, writes = keyed_guest
    agent.api_key_hash = None
    key = manager._agent_dir(agent.id) / ".maraclaw-gateway-key"
    key.unlink()

    assert await manager.start_container(agent) == "old"

    assert not key.exists()
    assert writes == docker.runs == []


@pytest.mark.parametrize("how", ["link", "folder", "missing"])
async def test_a_resumed_guest_gets_back_the_token_its_gateway_runs_with(
    keyed_guest: tuple[AgentManager, Docker, AgentRecord, list[dict[str, object]]], tmp_path: Path, how: str
) -> None:
    manager, _docker, agent, _writes = keyed_guest
    token = manager._agent_dir(agent.id) / ".openclaw-gateway-token"
    lose(token, how, tmp_path / "outside")

    assert await manager.start_container(agent) == "old"

    assert (token.read_text(encoding="utf-8"), token.lstat().st_mode & 0o777) == (TOKEN, 0o600)


@pytest.fixture
def moved_state(
    stopped_guest: tuple[AgentManager, Docker, AgentRecord], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> tuple[AgentManager, Docker, AgentRecord, Path]:
    """A guest that its next start replaces, with its state in its container and a link to it; that container's files."""
    manager, docker, agent = stopped_guest
    del docker.guests["old"].config.env[-2]
    directory, container = manager._agent_dir(agent.id), tmp_path / "container"
    write_state_db(container / "home/node", "2026.11.13")
    (directory / "state").symlink_to("/home/node/state")
    monkeypatch.setattr(docker, "docker_cmd", docker_cli(tmp_path, container, directory), raising=False)
    _ = fake_disk(monkeypatch, free=2**40)
    return manager, docker, agent, container


@pytest.mark.parametrize("why", ["no-room", "no-docker"])
async def test_a_container_stays_while_a_folder_in_it_cannot_be_copied(
    moved_state: tuple[AgentManager, Docker, AgentRecord, Path],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    why: str,
) -> None:
    manager, docker, agent, _container = moved_state
    directory = manager._agent_dir(agent.id)

    with monkeypatch.context() as broken:
        if why == "no-room":
            _ = fake_disk(broken, free=FLOOR + 10)
        else:
            broken.setattr(docker, "docker_cmd", [str(tmp_path / "no-such-cli")])
        with pytest.raises(GuestStartPreflightError) as failed:
            _ = await manager.start_container(agent)

    assert failed.value.code == "runtime_failed"  # which is tried again, unlike a wrong configuration
    assert (agent.status, agent.container_id) == (AgentStatus.ERROR, None)
    assert (list(docker.guests), docker.removed, docker.runs) == (["old"], [], [])
    assert (directory / "state").readlink() == Path("/home/node/state")

    assert await manager.start_container(agent) == "created-1"
    assert docker.removed == ["old"]
    assert state_version(directory) == (2026, 11, 13)


async def test_a_folder_that_never_fits_does_not_stop_every_start_and_leaves_the_agent_its_history(
    moved_state: tuple[AgentManager, Docker, AgentRecord, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    manager, docker, agent, container = moved_state
    monkeypatch.setattr(guest_folder_copies, "_MOST_BYTES", 256 * 1024)
    _ = (container / "home/node/state/a-lot").write_bytes(bytes(512 * 1024))

    assert await manager.start_container(agent) == "created-1"

    directory = manager._agent_dir(agent.id)
    assert (agent.status, docker.removed) == (AgentStatus.RUNNING, ["old"])
    assert not (directory / "state").is_symlink()
    assert not (directory / "state/a-lot").exists()
    assert state_version(directory) == (2026, 11, 13)


@pytest.mark.parametrize("container", ["resumed", "recreated", "gone"])
async def test_a_start_puts_the_folders_of_the_engine_back(
    stopped_guest: tuple[AgentManager, Docker, AgentRecord],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    container: str,
) -> None:
    manager, docker, agent = stopped_guest
    directory, outside = manager._agent_dir(agent.id), tmp_path / "another-agent"
    outside.mkdir()
    (directory / "moved").mkdir()
    _ = (directory / "moved/openclaw.sqlite").write_bytes(b"")
    (directory / "state").symlink_to("/home/node/custom-state/moved")
    (directory / "workspace").symlink_to(outside)
    if container == "recreated":
        del docker.guests["old"].config.env[-2]
    elif container == "gone":
        docker.guests.clear()
    seen: list[bool] = []

    async def floor(*_: object) -> None:
        seen.append((directory / "state/openclaw.sqlite").is_file())

    monkeypatch.setattr(guest_start, "_require_state_floor", floor)
    # Docker finds nothing there: a container does not have the other agent's folder.
    monkeypatch.setattr(docker, "docker_cmd", docker_cli(tmp_path, tmp_path / "container", directory), raising=False)
    _ = fake_disk(monkeypatch, free=2**40)

    assert await manager.start_container(agent) == ("old" if container == "resumed" else "created-1")

    asked = (tmp_path / "calls").read_text(encoding="utf-8").split() if (tmp_path / "calls").exists() else []
    assert asked == ([] if container == "gone" else ["old:/home/node/custom-state/workspace/."])
    assert (directory / "state/openclaw.sqlite").is_file()
    assert not (directory / "state").is_symlink()
    assert not (directory / "workspace").is_symlink()
    assert list(outside.iterdir()) == []
    assert seen == ([True] if container == "gone" else [])
