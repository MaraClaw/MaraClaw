"""Ordinary Start must not be a destructive configuration replacement."""

import asyncio
import json
import sqlite3
import threading
from collections.abc import Callable
from contextlib import closing, suppress
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import anyio
import anyio.lowlevel
import pytest
from pywhales.exceptions import DockerException, DockerTimeout, NoSuchContainer

import test_guest_start_safety as start_fixtures
from app.core.thread_lanes import ThreadLane
from app.records.agent import AgentRecord
from app.records.llm import LLMModelRecord
from app.services import agent_manager as manager_module, enterprise_llm, guest_identity, guest_readiness, guest_start
from app.services.agent_manager import AgentManager
from app.services.agent_start_store import start_store
from app.services.guest_admission import GuestStartPreflightError, GuestStartStoppedError
from app.services.guest_environment import GATEWAY_AUTH_ENV, GUEST_STATE_PATH
from app.services.guest_identity import (
    AGENT_LABEL,
    OAUTH_DOCTOR_LABEL,
    GuestOwnershipError,
    guest_container_name,
    oauth_doctor_container_name,
)
from app.services.guest_limits import GuestLimits
from guest_config_fakes import (
    HAND_OFF_FILES,
    ROW_ACCESS,
    STALE_XAI,
    STATE_DATABASE,
    archive_hand_off,
    auth_store_row,
    import_hand_off,
    store_profiles,
    stored_profiles,
    write_auth_store,
)
from skill_replacement_fixtures import NEW, interrupt_replacement, make_world, tree

env = start_fixtures.env


@pytest.fixture(autouse=True)
def ready_guest(env, monkeypatch):
    _manager, docker, _agent = env
    docker.probes = []
    docker.starts = []
    monkeypatch.setattr(guest_readiness, "READY_INTERVAL_SECONDS", 0)

    def probe(_client, reference, timeout, _child):
        docker.probes.append(reference)
        assert timeout > 0
        return True

    def start(reference):
        docker.starts.append(reference)
        docker.inspect(reference).state.status = "running"

    monkeypatch.setattr(guest_readiness, "probe_guest", probe)
    monkeypatch.setattr(docker, "start", start, raising=False)


async def test_repeated_start_adopts_ready_guest_without_disk_writes(env, monkeypatch):
    # Given an owned running guest and a workspace that must not be rewritten.
    manager, docker, agent = env

    async def forbidden(_id, *, restored=frozenset()):
        pytest.fail("adoption rewrote the workspace")

    monkeypatch.setattr(manager, "_materialize_agent_dir", forbidden)
    # When the same guest is started repeatedly.
    results = [await manager.start_container(agent), await manager.start_container(agent)]
    # Then both requests adopt it after two independent successful probes.
    assert results == ["old", "old"]
    assert docker.probes == ["old"] * 4
    assert docker.runs == docker.removed == docker.starts == []


async def test_stopped_guest_resumes_same_id(env):
    # Given an owned stopped guest.
    manager, docker, agent = env
    docker.guests["old"].state.status = "exited"
    agent.status = "stopped"
    # When Start resumes it.
    result = await manager.start_container(agent)
    # Then its identity and mounted files survive.
    assert result == "old"
    assert docker.starts == ["old"]
    assert docker.runs == docker.removed == []


async def test_resuming_a_stopped_guest_inspects_twice_before_docker_start(env, monkeypatch):
    # Given an owned stopped guest, recording every reference inspected.
    manager, docker, agent = env
    docker.guests["old"].state.status = "exited"
    agent.status = "stopped"
    inspected: list[str] = []
    before_start: list[str] = []
    inspect, start = docker.inspect, docker.start

    def recording_inspect(reference):
        inspected.append(reference)
        return inspect(reference)

    def recording_start(reference):
        before_start.extend(inspected)
        start(reference)

    monkeypatch.setattr(docker, "inspect", recording_inspect)
    monkeypatch.setattr(docker, "start", recording_start)
    # When Start resumes it.
    result = await manager.start_container(agent)
    # Then the ownership check is all that was asked about the guest before Docker starts it.
    assert result == "old"
    assert before_start == ["old", f"maraclaw-agent-{str(agent.id)[:8]}"]
    assert docker.runs == docker.removed == []


@pytest.mark.parametrize("conflict", [False, True])
async def test_resume_never_starts_a_stopped_guest_on_a_half_replaced_skill(env, tmp_path, monkeypatch, conflict):
    # Given a stopped guest whose mounted directory was being updated when the installer died.
    manager, docker, agent = env
    world = await make_world(monkeypatch, tmp_path, shared=True)
    agent.id = world.agent_id
    docker.add(agent, status="exited")
    monkeypatch.setattr(manager, "_agent_dir", lambda _id: world.ws)
    await interrupt_replacement(world, 1, "after")

    # When an editor has removed the entry point, the start must leave that deletion alone.
    if conflict:
        (world.guest / "SKILL.md").unlink()
        with pytest.raises(GuestStartPreflightError) as refusal:
            await manager.start_container(agent)
        assert refusal.value.code == "runtime_failed"
        assert not (world.guest / "SKILL.md").exists()
        assert docker.starts == []
    else:
        # Otherwise the same container resumes with all the new files, and none of the old ones.
        assert await manager.start_container(agent) == "old"
        assert tree(world.guest) == NEW
        assert docker.starts == ["old"]


@pytest.mark.parametrize("status", ["running", "exited"])
async def test_legacy_state_mount_requires_explicit_replacement_without_mutation(env, monkeypatch, status):
    manager, docker, agent = env
    docker.guests["old"].state.status = status
    docker.guests["old"].mounts[0].destination = "/home/node/.openclaw"

    async def forbidden(_id, *, restored=frozenset()):
        pytest.fail("legacy mount refusal rewrote the workspace")

    monkeypatch.setattr(manager, "_materialize_agent_dir", forbidden)
    with pytest.raises(GuestStartPreflightError, match=r"recreate.*OpenClaw update"):
        await manager.start_container(agent)

    assert (agent.container_id, agent.container_port) == ("old", 18888)
    assert docker.guests["old"].state.status == status
    assert docker.runs == docker.removed == docker.starts == docker.probes == []
    manager._prepare_tavily_proxy_token.assert_not_awaited()


@pytest.mark.parametrize("status", ["running", "exited"])
async def test_existing_guest_registers_before_reuse(env, status):
    manager, docker, agent = env
    docker.guests["old"].state.status = status
    await manager.start_container(agent)
    manager._prepare_tavily_proxy_token.assert_awaited_once_with(agent.id)
    assert docker.runs == docker.removed == []


@pytest.mark.parametrize("status", ["running", "exited"])
async def test_existing_guest_is_not_reused_when_registration_fails(env, status):
    manager, docker, agent = env
    docker.guests["old"].state.status = status
    manager._prepare_tavily_proxy_token.side_effect = RuntimeError("registration failed")
    with pytest.raises(RuntimeError, match="registration failed"):
        await manager.start_container(agent)
    assert docker.starts == docker.probes == docker.runs == docker.removed == []


async def test_stale_record_adopts_canonical_guest(env):
    # Given Docker created a guest before its reference was committed.
    manager, docker, agent = env
    agent.container_id = "missing"
    # When replay discovers the canonical exact-label-owned candidate.
    result = await manager.start_container(agent)
    # Then no second writer is created.
    assert result == "old"
    assert docker.runs == docker.removed == []


async def test_multiple_owned_candidates_fail_before_workspace_writes(env, monkeypatch):
    # Given a recorded old guest and a distinct canonical candidate.
    manager, docker, agent = env
    docker.guests["old"].name = "parked"
    docker.add(replace(agent, container_id="second"))

    async def forbidden(_id, *, restored=frozenset()):
        pytest.fail("conflict rewrote the workspace")

    monkeypatch.setattr(manager, "_materialize_agent_dir", forbidden)
    # When ordinary Start cannot choose a unique writer.
    with pytest.raises(GuestStartPreflightError):
        await manager.start_container(agent)
    # Then neither owned guest is destroyed.
    assert set(docker.guests) == {"old", "second"}
    assert docker.removed == docker.runs == []


async def test_foreign_canonical_candidate_fails_before_writes(env, monkeypatch):
    # Given an unrecorded canonical name owned by another agent.
    manager, docker, agent = env
    agent.container_id = None
    docker.guests["old"].config.labels[AGENT_LABEL] = str(uuid4())

    async def forbidden(_id, *, restored=frozenset()):
        pytest.fail("foreign ownership rewrote the workspace")

    monkeypatch.setattr(manager, "_materialize_agent_dir", forbidden)
    # When Start inspects the canonical name.
    with pytest.raises(GuestOwnershipError):
        await manager.start_container(agent)
    # Then the foreign guest remains untouched.
    assert docker.removed == docker.runs == docker.starts == []


async def test_absent_guest_is_created_with_replay_label(env):
    # Given no guest and an already persisted operation identity.
    manager, docker, agent = env
    docker.guests.clear()
    agent.container_id = None
    operation = uuid4()
    token = guest_start.start_operation_id.set(operation)
    # When Start creates its only candidate.
    try:
        result = await manager.start_container(agent)
    finally:
        guest_start.start_operation_id.reset(token)
    # Then it is discoverable after a crash and ready before returning.
    assert result == "created-1"
    assert docker.runs[0]["labels"]["maraclaw.start_operation"] == str(operation)
    assert docker.probes == [result, result]


async def test_ready_passes_must_be_consecutive(env, monkeypatch):
    # Given a guest that briefly loses readiness between successful probes.
    manager, _docker, agent = env
    outcomes = iter((True, False, True, True))
    probes = []

    def probe(_client, reference, timeout, _child):
        probes.append(reference)
        assert timeout > 0
        return next(outcomes)

    monkeypatch.setattr(guest_readiness, "probe_guest", probe)
    # When Start waits for readiness.
    result = await manager.start_container(agent)
    # Then the failure resets the consecutive-pass count.
    assert result == "old"
    assert probes == ["old"] * 4


@pytest.mark.parametrize("existing", [True, False])
async def test_unready_guest_is_preserved_and_new_writer_quiesced(env, monkeypatch, existing):
    # Given a guest that cannot pass readiness before its deadline.
    manager, docker, agent = env
    if not existing:
        docker.guests.clear()
        agent.container_id = None

    async def unready(_client, _reference, *, halted=None):
        return False

    monkeypatch.setattr(guest_start, "guest_ready", unready)
    # When readiness fails.
    with pytest.raises(GuestStartPreflightError) as failure:
        await manager.start_container(agent)
    # Then existing guests survive, while a newly created writer is stopped, never orphaned.
    assert failure.value.code == "readiness_failed"
    reference = "old" if existing else "created-1"
    assert docker.guests[reference].state.status == ("running" if existing else "exited")
    assert docker.removed == []


@pytest.mark.parametrize("existing", [True, False])
async def test_stop_during_readiness_ends_the_start_and_quiesces_only_its_new_writer(env, monkeypatch, existing):
    # Given a start polling a guest that is not ready yet, under a durable operation.
    manager, docker, agent = env
    if not existing:
        docker.guests.clear()
        agent.container_id = None
    operation = uuid4()
    stopped = False

    def probe(_client, reference, _timeout, _child):
        nonlocal stopped
        docker.probes.append(reference)
        # The stop commits while this probe is in flight.
        stopped = True
        return False

    async def halted(operation_id):
        assert operation_id == operation
        return "cancelled" if stopped else None

    monkeypatch.setattr(guest_readiness, "probe_guest", probe)
    monkeypatch.setattr(start_store, "halted", halted)
    monkeypatch.setattr(start_store, "observe", AsyncMock(return_value=True))
    token = guest_start.start_operation_id.set(operation)
    # When readiness reaches its next poll.
    try:
        with pytest.raises(GuestStartStoppedError) as stop:
            await manager.start_container(agent)
    finally:
        guest_start.start_operation_id.reset(token)
    # Then the stop is reported at that poll, apart from a readiness failure, and only a writer this start
    # created is stopped.
    reference = "old" if existing else "created-1"
    assert stop.value.reason == "cancelled"
    assert docker.probes == [reference]
    assert docker.guests[reference].state.status == ("running" if existing else "exited")
    assert agent.status != "error"
    assert docker.removed == []


async def test_superseded_resume_is_a_stop_and_never_starts_the_guest(env, monkeypatch):
    # Given an owned stopped guest whose start operation was cancelled before its candidate was recorded.
    manager, docker, agent = env
    docker.guests["old"].state.status = "exited"
    agent.status = "stopped"
    monkeypatch.setattr(start_store, "observe", AsyncMock(return_value=False))
    token = guest_start.start_operation_id.set(uuid4())
    # When Start reaches the resume.
    try:
        with pytest.raises(GuestStartStoppedError) as stop:
            await manager.start_container(agent)
    finally:
        guest_start.start_operation_id.reset(token)
    # Then the superseded refusal is the same stop outcome and the guest stays stopped.
    assert stop.value.reason == "cancelled"
    assert docker.starts == docker.probes == []
    assert docker.guests["old"].state.status == "exited"


async def test_ready_probe_cannot_succeed_after_deadline(env, monkeypatch):
    # Given two passes whose second completion exceeds the bounded deadline.
    _manager, docker, _agent = env
    late = guest_readiness.READY_TIMEOUT_SECONDS + 1.0
    ticks = iter((0.0, 0.0, 0.1, 0.2, late, late, late))
    monkeypatch.setattr(guest_readiness, "monotonic", lambda: next(ticks))
    # When the readiness deadline expires during the second probe.
    result = await guest_readiness.guest_ready(docker, "old")
    # Then late completion is not readiness publication permission.
    assert result is False


GUEST_IMAGE = "registry.example/openclaw:2026.12.3"
DOCTOR_COMMAND = ["openclaw", "doctor", "--fix", "--non-interactive"]


class Doctor:
    """The one-shot `openclaw doctor --fix` container: it reads the hand-off files, imports them and archives them.

    Its container has a name, which Docker allows once. A run whose CLI failed (a timeout or any other error) leaves
    the container alive on the daemon until it is force-removed, as `docker run` does when only the local CLI ends.
    It imports like the real doctor (`import_hand_off`): only the profiles its store lacks, never a replacement.
    `access` is the token it stores instead of the staged one and `crashes` ends its run after the import.
    """

    def __init__(
        self,
        docker,
        directory: Path,
        *,
        imports: bool = True,
        failure: DockerException | None = None,
        leftover: bool = False,
        removal_failure: DockerException | None = None,
        access: str | None = None,
        crashes: DockerException | None = None,
    ) -> None:
        self.docker = docker
        self.directory = directory
        self.imports = imports
        self.failure = failure
        self.access = access
        self.crashes = crashes
        self.stored_when_run: set[str] = set()
        self.stamp_when_run = 0
        self.name = oauth_doctor_container_name(UUID(directory.name))
        self.exists = leftover
        self.removal_failure = removal_failure
        self.removals: list[tuple[list[str], bool]] = []
        self.calls: list[tuple[str, list[str], dict[str, Any]]] = []
        self.files_seen: list[bool] = []
        self.legacy: dict[str, dict[str, str]] = {}
        # `client.container.remove` of the doctor; the guests are removed through the class method.
        docker.remove = self.remove

    def remove(self, references: list[str], *, force: bool = False) -> None:
        self.removals.append((list(references), force))
        if not self.exists:
            raise NoSuchContainer(["docker", "container", "rm", *references], 1)
        if self.removal_failure is not None:
            raise self.removal_failure
        self.exists = False

    def __call__(self, image: str, command: list[str], **kwargs: Any) -> str:
        self.docker.events.append("doctor")
        self.calls.append((image, command, kwargs))
        if self.exists:
            raise DockerException(["docker", "run"], 125, stderr=b"the container name is already in use")
        self.exists = True
        files = [self.directory / name for name in HAND_OFF_FILES]
        self.files_seen = [path.exists() for path in files]
        self.stored_when_run = set(stored_profiles(self.directory))
        if (self.directory / STATE_DATABASE).exists():
            # A state database without the auth store table has no stamp.
            with suppress(sqlite3.OperationalError):
                self.stamp_when_run = auth_store_row(self.directory)[1]
        if files[1].exists():
            self.legacy = json.loads(files[1].read_text(encoding="utf-8"))
        if self.failure is not None:
            raise self.failure
        if self.imports:
            import_hand_off(self.directory)
            if self.access is not None:
                profiles = stored_profiles(self.directory)
                profiles["xai:default"]["access"] = self.access
                write_auth_store(self.directory, {"version": 1, "profiles": profiles})
        else:
            archive_hand_off(self.directory)
        if self.crashes is not None:
            raise self.crashes
        self.exists = False
        return ""


@pytest.fixture
def login(env, monkeypatch):
    """A stopped guest whose agent is assigned a Grok subscription that the guest's state does not hold yet."""
    _manager, docker, agent = env
    tenant = uuid4()
    row = LLMModelRecord(
        id=uuid4(),
        tenant_id=tenant,
        provider="grok",
        model="grok-4.8",
        label="SuperGrok",
        api_key_encrypted="engine-test-access",
        refresh_token_encrypted="engine-test-refresh",
        token_expires_at=datetime.now(UTC) + timedelta(hours=2),
        auth_kind="grok_subscription",
    )
    agent.tenant_id, agent.primary_model_id = tenant, row.id
    docker.guests["old"].state.status = "exited"
    docker.guests["old"].image = GUEST_IMAGE
    limits = GuestLimits(memory_bytes=20, cpus=1.0, cpu_shares=None, pids_limit=512, tier=None)
    refresh = AsyncMock(return_value=row)
    monkeypatch.setattr(manager_module, "get_model_api_key", lambda model: model.api_key_encrypted)
    monkeypatch.setattr(manager_module.llm_model_dao, "get_many", AsyncMock(return_value=[row]))
    monkeypatch.setattr(manager_module, "ensure_fresh_access_token", refresh)
    monkeypatch.setattr(manager_module, "resolve_guest_limits", AsyncMock(return_value=limits))
    monkeypatch.setattr(guest_start, "resolve_guest_limits", AsyncMock(return_value=limits))
    monkeypatch.setattr(enterprise_llm, "ensure_agent_company_models", AsyncMock(return_value=agent))
    monkeypatch.setattr(enterprise_llm, "company_provider_catalog", AsyncMock(return_value=()))
    start = docker.start

    def recording_start(reference):
        docker.events.append("start")
        start(reference)

    monkeypatch.setattr(docker, "start", recording_start)
    return SimpleNamespace(row=row, refresh=refresh, limits=limits)


def handoff_files(manager, agent) -> list[bool]:
    return [(manager._agent_dir(agent.id) / name).exists() for name in HAND_OFF_FILES]


async def test_resume_imports_the_pending_login_with_the_doctor_before_the_gateway_starts(env, login, monkeypatch):
    # Given a stopped guest whose state lacks the Grok login its agent is assigned.
    manager, docker, agent = env
    directory = manager._agent_dir(agent.id)
    doctor = Doctor(docker, directory)
    monkeypatch.setattr(docker, "run", doctor)
    monkeypatch.setattr(start_fixtures.admission.settings, "OPENCLAW_GUEST_AGGREGATE_MEMORY_LIMIT_BYTES", 40)
    # When Start resumes it.
    result = await manager.start_container(agent)
    # Then the token was refreshed, the files were there when the doctor ran, and the doctor ran after admission and
    # before the container started.
    assert result == "old"
    login.refresh.assert_awaited_once()
    assert doctor.files_seen == [True, True]
    assert doctor.legacy["xai"]["access"] == "engine-test-access"
    assert doctor.legacy["xai"]["refresh"] == ""
    assert docker.events.index("list") < docker.events.index("doctor") < docker.events.index("start")
    assert docker.events.count("doctor") == 1
    # And it ran in the guest's own image, state mount, environment and limits.
    ((image, command, kwargs),) = doctor.calls
    assert (image, command) == (GUEST_IMAGE, DOCTOR_COMMAND)
    assert kwargs["volumes"] == [(str(directory), GUEST_STATE_PATH, "rw")]
    assert kwargs["pull"] == "never"
    assert kwargs["remove"] is True
    envs = kwargs["envs"]
    assert envs["OPENCLAW_STATE_DIR"] == GUEST_STATE_PATH
    assert envs[GATEWAY_AUTH_ENV]
    assert (kwargs["memory"], kwargs["memory_swap"], kwargs["cpus"], kwargs["pids_limit"]) == (20, 20, 1.0, 512)
    # And the login is stored with its access token and no refresh token, no hand-off file is left, and the guest
    # runs on its own container.
    assert manager._stored_oauth_providers(agent.id) == {"xai"}
    stored = stored_profiles(directory)["xai:default"]
    assert stored["access"] == ROW_ACCESS
    assert "refresh" not in stored
    assert handoff_files(manager, agent) == [False, False]
    assert docker.starts == ["old"]
    assert (docker.runs, docker.removed) == ([], [])


GONE_IMAGE = f"sha256:{'a' * 64}"


async def test_resume_runs_the_doctor_from_the_creation_tag_when_the_guests_image_id_is_gone(env, login, monkeypatch):
    # Given a stopped guest whose image id the daemon no longer lists, created from a tag that names a rebuilt image.
    manager, docker, agent = env
    docker.guests["old"].image = GONE_IMAGE
    docker.guests["old"].config.image = GUEST_IMAGE
    monkeypatch.setattr(docker, "exists", lambda reference: reference == GUEST_IMAGE)
    doctor = Doctor(docker, manager._agent_dir(agent.id))
    monkeypatch.setattr(docker, "run", doctor)
    # When Start resumes it.
    result = await manager.start_container(agent)
    # Then the doctor ran from the tag before the gateway started, and the login is stored.
    assert result == "old"
    ((image, _command, _kwargs),) = doctor.calls
    assert image == GUEST_IMAGE
    assert docker.events.index("doctor") < docker.events.index("start")
    assert manager._stored_oauth_providers(agent.id) == {"xai"}


async def test_resume_keeps_the_guests_own_image_for_the_doctor_while_the_daemon_lists_it(env, login, monkeypatch):
    # Given a stopped guest whose image the daemon still lists, created from a tag that names another image now.
    manager, docker, agent = env
    docker.guests["old"].config.image = "arm64-openclaw:rebuilt"
    monkeypatch.setattr(docker, "exists", lambda _reference: True)
    doctor = Doctor(docker, manager._agent_dir(agent.id))
    monkeypatch.setattr(docker, "run", doctor)
    # When Start resumes it.
    result = await manager.start_container(agent)
    # Then the doctor ran from the guest's own image, never from the tag, and the login is stored.
    assert result == "old"
    ((image, _command, _kwargs),) = doctor.calls
    assert image == GUEST_IMAGE
    assert manager._stored_oauth_providers(agent.id) == {"xai"}


async def test_resume_keeps_the_guests_own_image_for_the_doctor_when_its_tag_is_gone_too(env, login, monkeypatch):
    # Given a stopped guest whose image id and creation tag the daemon no longer lists.
    manager, docker, agent = env
    docker.guests["old"].image = GONE_IMAGE
    docker.guests["old"].config.image = GUEST_IMAGE
    monkeypatch.setattr(docker, "exists", lambda _reference: False)
    doctor = Doctor(
        docker, manager._agent_dir(agent.id), imports=False, failure=DockerException(["docker", "run"], 125)
    )
    monkeypatch.setattr(docker, "run", doctor)
    # When Start resumes it.
    result = await manager.start_container(agent)
    # Then the doctor was still tried from the guest's own image, and the guest starts without the login.
    assert result == "old"
    ((image, _command, _kwargs),) = doctor.calls
    assert image == GONE_IMAGE
    assert handoff_files(manager, agent) == [False, False]
    assert docker.starts == ["old"]


@pytest.mark.parametrize("state", ["login stored", "no subscription slot"])
async def test_resume_without_a_pending_login_runs_no_doctor_and_refreshes_no_token(env, login, monkeypatch, state):
    # Given a stopped guest that already holds its login, or whose agent has no subscription slot.
    manager, docker, agent = env
    if state == "login stored":
        store_profiles(manager._agent_dir(agent.id), "xai:default")
    else:
        agent.primary_model_id = None
    monkeypatch.setattr(docker, "run", lambda *_args, **_kwargs: pytest.fail("the doctor ran"))
    # When Start resumes it.
    result = await manager.start_container(agent)
    # Then it starts as before: no doctor, no token refresh, no hand-off file.
    assert result == "old"
    login.refresh.assert_not_awaited()
    assert handoff_files(manager, agent) == [False, False]
    assert docker.starts == ["old"]


@pytest.mark.parametrize("failure", ["doctor fails", "doctor stores nothing"])
async def test_a_failed_import_removes_the_hand_off_files_and_still_starts_the_guest(env, login, monkeypatch, failure):
    # Given a doctor that fails, or that returns without storing the login.
    manager, docker, agent = env
    doctor = Doctor(
        docker,
        manager._agent_dir(agent.id),
        imports=False,
        failure=DockerException(["docker", "run"], 1, stderr=b"doctor failed") if failure == "doctor fails" else None,
    )
    monkeypatch.setattr(docker, "run", doctor)
    log = MagicMock()
    monkeypatch.setattr(manager_module, "logger", log)
    # When Start resumes the guest.
    result = await manager.start_container(agent)
    # Then the files are gone, the error is logged without a secret, and the guest still starts without the login.
    assert result == "old"
    assert docker.events.count("doctor") == 1
    assert handoff_files(manager, agent) == [False, False]
    assert manager._stored_oauth_providers(agent.id) == frozenset()
    assert docker.starts == ["old"]
    log.error.assert_called()
    logged = repr(log.error.call_args_list)
    assert "engine-test-access" not in logged
    assert "engine-test-refresh" not in logged


@pytest.mark.parametrize("state", ["no subscription slot", "login stored"])
async def test_resume_deletes_hand_off_files_from_the_old_behaviour_without_running_the_doctor(
    env, login, monkeypatch, state
):
    # Given a stopped guest with leftover hand-off files and no login to import: no subscription slot, or it is stored.
    manager, docker, agent = env
    directory = manager._agent_dir(agent.id)
    if state == "login stored":
        store_profiles(directory, "xai:default")
    else:
        agent.primary_model_id = None
    for name in HAND_OFF_FILES:
        (directory / name).parent.mkdir(parents=True, exist_ok=True)
    (directory / HAND_OFF_FILES[0]).write_text('{"version": 1, "profiles": {}}', encoding="utf-8")
    (directory / HAND_OFF_FILES[1]).write_text('{"xai": {"access": "leftover-access"}}', encoding="utf-8")
    monkeypatch.setattr(docker, "run", lambda *_args, **_kwargs: pytest.fail("the doctor ran"))
    # When Start resumes it.
    result = await manager.start_container(agent)
    # Then the leftovers were deleted without being imported, and the guest started.
    assert result == "old"
    assert handoff_files(manager, agent) == [False, False]
    assert manager._stored_oauth_providers(agent.id) == ({"xai"} if state == "login stored" else frozenset())
    assert docker.starts == ["old"]


async def test_a_stop_seen_before_the_doctor_removes_the_files_and_never_starts_the_guest(env, login, monkeypatch):
    # Given a start whose operation is cancelled only once the hand-off files are staged, which no earlier checkpoint sees.
    manager, docker, agent = env
    monkeypatch.setattr(docker, "run", lambda *_args, **_kwargs: pytest.fail("the doctor ran"))
    monkeypatch.setattr(start_store, "observe", AsyncMock(return_value=True))

    async def halted_once_staged(_operation_id):
        return "cancelled" if handoff_files(manager, agent) == [True, True] else None

    monkeypatch.setattr(start_store, "halted", halted_once_staged)
    token = guest_start.start_operation_id.set(uuid4())
    # When the import reaches its checkpoint.
    try:
        with pytest.raises(GuestStartStoppedError):
            await manager.start_container(agent)
    finally:
        guest_start.start_operation_id.reset(token)
    # Then no hand-off file is left behind and the guest stays stopped.
    assert handoff_files(manager, agent) == [False, False]
    assert docker.starts == []
    assert docker.guests["old"].state.status == "exited"


async def test_the_doctor_runs_under_the_agents_own_name_and_a_label_no_ownership_reader_matches(
    env, login, monkeypatch
):
    # Given a resume that imports a login.
    manager, docker, agent = env
    doctor = Doctor(docker, manager._agent_dir(agent.id))
    monkeypatch.setattr(docker, "run", doctor)
    _ = await manager.start_container(agent)
    # Then the doctor's name is derived from the agent and is not the guest's, and the label key is its own.
    ((_image, _command, kwargs),) = doctor.calls
    assert kwargs["name"] == oauth_doctor_container_name(agent.id) != guest_container_name(agent.id)
    labels = kwargs["labels"]
    assert labels == {OAUTH_DOCTOR_LABEL: str(agent.id)}
    assert AGENT_LABEL not in labels
    # And the engine's reader of the guest label sees no owner on it, so no guest scan counts it as the agent's guest.
    stranger = SimpleNamespace(
        id="doctor-1",
        name=kwargs["name"],
        config=SimpleNamespace(labels=labels),
        host_config=None,
        state=None,
        mounts=None,
        image=None,
    )
    client: Any = SimpleNamespace(container=SimpleNamespace(inspect=lambda _reference: stranger))
    identity = guest_identity._inspect(client, kwargs["name"])
    assert identity is not None
    assert identity.identity.agent_id is None


async def test_a_leftover_doctor_of_that_name_is_force_removed_before_the_next_run(env, login, monkeypatch):
    # Given a doctor container of the agent's doctor name that an earlier timeout left on the daemon.
    manager, docker, agent = env
    doctor = Doctor(docker, manager._agent_dir(agent.id), leftover=True)
    monkeypatch.setattr(docker, "run", doctor)
    # When Start resumes the guest.
    result = await manager.start_container(agent)
    # Then it was force-removed first, so the new doctor could take the name and import the login.
    assert result == "old"
    assert doctor.removals == [([doctor.name], True)]
    assert manager._stored_oauth_providers(agent.id) == {"xai"}
    assert docker.starts == ["old"]


async def test_a_leftover_doctor_that_cannot_be_removed_runs_no_second_doctor_and_starts_no_guest(
    env, login, monkeypatch
):
    # Given a leftover doctor whose removal fails.
    manager, docker, agent = env
    doctor = Doctor(
        docker,
        manager._agent_dir(agent.id),
        leftover=True,
        removal_failure=DockerException(["docker", "container", "rm"], 1),
    )
    monkeypatch.setattr(docker, "run", doctor)
    # When Start resumes the guest.
    with pytest.raises(GuestStartPreflightError) as refused:
        _ = await manager.start_container(agent)
    # Then the start fails as a runtime failure, no second doctor ran and the guest stays stopped.
    assert refused.value.code == "runtime_failed"
    assert docker.events.count("doctor") == 0
    assert handoff_files(manager, agent) == [False, False]
    assert docker.starts == []
    assert docker.guests["old"].state.status == "exited"


FAILED_DOCTOR_RUNS = pytest.mark.parametrize(
    "failure",
    [DockerTimeout(["docker", "run"], -9), DockerException(["docker", "run"], 125)],
    ids=["timeout", "daemon-error"],
)


@FAILED_DOCTOR_RUNS
async def test_a_failed_doctor_run_force_removes_the_named_doctor_and_the_guest_resumes_without_the_login(
    env, login, monkeypatch, failure
):
    # Given a doctor whose local CLI ends with an error and leaves its container running.
    manager, docker, agent = env
    doctor = Doctor(docker, manager._agent_dir(agent.id), imports=False, failure=failure)
    monkeypatch.setattr(docker, "run", doctor)
    # When Start resumes the guest.
    result = await manager.start_container(agent)
    # Then the named doctor was force-removed before the run and again after the failure, nothing of that name is left,
    # and the guest still starts, without the login.
    assert result == "old"
    assert doctor.removals == [([doctor.name], True), ([doctor.name], True)]
    assert doctor.exists is False
    assert handoff_files(manager, agent) == [False, False]
    assert manager._stored_oauth_providers(agent.id) == frozenset()
    assert docker.starts == ["old"]


@FAILED_DOCTOR_RUNS
async def test_a_failed_doctor_that_cannot_be_removed_never_lets_the_guest_start(env, login, monkeypatch, failure):
    # Given a doctor whose CLI ended with an error and whose container cannot be removed.
    manager, docker, agent = env
    doctor = Doctor(
        docker,
        manager._agent_dir(agent.id),
        imports=False,
        failure=failure,
        removal_failure=DockerException(["docker", "container", "rm"], 1),
    )
    monkeypatch.setattr(docker, "run", doctor)
    # When Start resumes the guest.
    with pytest.raises(GuestStartPreflightError) as refused:
        _ = await manager.start_container(agent)
    # Then the start fails as a runtime failure, the hand-off files are gone and no container ever starts beside it.
    assert refused.value.code == "runtime_failed"
    assert docker.events.count("doctor") == 1
    assert doctor.exists is True
    assert handoff_files(manager, agent) == [False, False]
    assert docker.starts == []
    assert docker.guests["old"].state.status == "exited"


async def test_resume_runs_no_doctor_when_staging_finds_nothing_to_import(env, login, monkeypatch):
    # Given a gate that read an unrefreshed row and asks for an import, while the state already holds the login.
    manager, docker, agent = env
    store_profiles(manager._agent_dir(agent.id), "xai:default")
    monkeypatch.setattr(manager, "oauth_import_needed", lambda *_args: True)
    monkeypatch.setattr(docker, "run", lambda *_args, **_kwargs: pytest.fail("the doctor ran"))
    # When Start resumes the guest.
    result = await manager.start_container(agent)
    # Then staging found no pending login and no hand-off file, so no doctor ran and the guest starts.
    assert result == "old"
    assert handoff_files(manager, agent) == [False, False]
    assert docker.starts == ["old"]


async def test_a_stop_seen_while_the_doctor_ran_removes_the_files_and_does_not_resume_the_guest(
    env, login, monkeypatch
):
    # Given a start whose operation is cancelled only once the doctor has run.
    manager, docker, agent = env
    doctor = Doctor(docker, manager._agent_dir(agent.id))
    monkeypatch.setattr(docker, "run", doctor)
    monkeypatch.setattr(start_store, "observe", AsyncMock(return_value=True))

    async def halted_once_the_doctor_ran(_operation_id):
        return "cancelled" if doctor.calls else None

    monkeypatch.setattr(start_store, "halted", halted_once_the_doctor_ran)
    token = guest_start.start_operation_id.set(uuid4())
    # When the import returns from the doctor.
    try:
        with pytest.raises(GuestStartStoppedError):
            await manager.start_container(agent)
    finally:
        guest_start.start_operation_id.reset(token)
    # Then no hand-off file is left behind, the guest never started and stays stopped.
    assert docker.events.count("doctor") == 1
    assert handoff_files(manager, agent) == [False, False]
    assert docker.starts == []
    assert docker.guests["old"].state.status == "exited"


def chatgpt_row(tenant: UUID) -> LLMModelRecord:
    return LLMModelRecord(
        id=uuid4(),
        tenant_id=tenant,
        provider="openai",
        model="gpt-5.6-terra",
        label="ChatGPT",
        api_key_encrypted="engine-test-chatgpt-access",
        refresh_token_encrypted="engine-test-chatgpt-refresh",
        token_expires_at=datetime.now(UTC) + timedelta(hours=2),
        auth_kind="chatgpt_subscription",
        oauth_account_id="acct-test",
    )


async def import_login(manager: AgentManager, docker: Any, agent: AgentRecord) -> bool:
    return await manager.import_guest_oauth(docker, agent, GUEST_IMAGE, operation_id=None)


async def test_resume_replaces_only_the_stale_login_and_leaves_the_current_one_alone(env, login, monkeypatch):
    # Given a guest that stores a stale Grok login beside the current ChatGPT one, both assigned to its agent.
    manager, docker, agent = env
    directory = manager._agent_dir(agent.id)
    chatgpt = chatgpt_row(login.row.tenant_id)
    monkeypatch.setattr(manager_module.llm_model_dao, "get_many", AsyncMock(return_value=[login.row, chatgpt]))
    login.refresh.side_effect = lambda model: model
    agent.fallback_model_id = chatgpt.id
    current = {
        "type": "oauth",
        "provider": "openai",
        "access": chatgpt.api_key_encrypted,
        "expires": 1,
        "clientId": "client",
        "accountId": "acct-test",
    }
    write_auth_store(directory, {"version": 1, "profiles": {"xai:default": STALE_XAI, "openai:default": current}})
    stamp = auth_store_row(directory)[1]
    doctor = Doctor(docker, directory)
    monkeypatch.setattr(docker, "run", doctor)
    # When Start resumes it.
    result = await manager.start_container(agent)
    # Then only the Grok login was staged, and the doctor ran once the stale profile was out of the store.
    assert result == "old"
    assert doctor.files_seen == [True, True]
    assert set(doctor.legacy) == {"xai"}
    assert doctor.stored_when_run == {"openai:default"}
    # And the removal stamped the store, the Grok login is the row's current one without a refresh token, and the
    # ChatGPT profile is untouched.
    assert doctor.stamp_when_run > stamp
    profiles = stored_profiles(directory)
    assert profiles["xai:default"]["access"] == ROW_ACCESS
    assert "refresh" not in profiles["xai:default"]
    assert profiles["openai:default"] == current
    assert handoff_files(manager, agent) == [False, False]
    assert docker.starts == ["old"]


async def test_resume_replaces_a_login_that_still_holds_a_refresh_token_even_when_its_access_token_is_current(
    env, login, monkeypatch
):
    # Given a guest whose Grok login has the row's access token and the refresh token an older import left in it.
    manager, docker, agent = env
    directory = manager._agent_dir(agent.id)
    write_auth_store(
        directory,
        {"version": 1, "profiles": {"xai:default": {**STALE_XAI, "access": ROW_ACCESS}}},
    )
    doctor = Doctor(docker, directory)
    monkeypatch.setattr(docker, "run", doctor)
    # When Start resumes it.
    result = await manager.start_container(agent)
    # Then the doctor ran and the guest holds no refresh token any more.
    assert result == "old"
    assert docker.events.count("doctor") == 1
    stored = stored_profiles(directory)["xai:default"]
    assert stored["access"] == ROW_ACCESS
    assert "refresh" not in stored


@pytest.mark.parametrize(
    "failure",
    [
        pytest.param(DockerException(["docker", "run"], 1, stderr=b"doctor failed"), id="doctor fails"),
        pytest.param(None, id="doctor imports nothing"),
    ],
)
async def test_a_doctor_that_replaces_nothing_gets_the_stale_login_back(env, login, monkeypatch, failure):
    # Given a guest that stores a stale login, and a doctor that fails or archives the files without importing.
    manager, docker, agent = env
    directory = manager._agent_dir(agent.id)
    write_auth_store(directory, {"version": 1, "profiles": {"xai:default": STALE_XAI}})
    monkeypatch.setattr(docker, "run", Doctor(docker, directory, imports=False, failure=failure))
    log = MagicMock()
    monkeypatch.setattr(manager_module, "logger", log)
    # When the import runs.
    imported = await import_login(manager, docker, agent)
    # Then it failed, the stale login is back as it was, no hand-off file is left, and no error line holds a token.
    assert imported is False
    assert stored_profiles(directory) == {"xai:default": STALE_XAI}
    assert handoff_files(manager, agent) == [False, False]
    log.error.assert_called()
    logged = repr(log.error.call_args_list)
    assert all(secret not in logged for secret in (ROW_ACCESS, "engine-test-refresh", "older-access", "older-refresh"))


async def test_a_doctor_that_crashes_after_importing_keeps_what_it_imported(env, login, monkeypatch):
    # Given a guest that stores a stale login, and a doctor that imports the new one and then fails.
    manager, docker, agent = env
    directory = manager._agent_dir(agent.id)
    write_auth_store(directory, {"version": 1, "profiles": {"xai:default": STALE_XAI}})
    doctor = Doctor(docker, directory, crashes=DockerException(["docker", "run"], 1))
    monkeypatch.setattr(docker, "run", doctor)
    # When the import runs.
    imported = await import_login(manager, docker, agent)
    # Then it failed, and putting the removed profile back did not overwrite the one the doctor imported.
    assert imported is False
    stored = stored_profiles(directory)["xai:default"]
    assert stored["access"] == ROW_ACCESS
    assert "refresh" not in stored


async def test_an_import_is_checked_by_the_stored_token_not_by_the_provider_being_present(env, login, monkeypatch):
    # Given a doctor that stores a Grok login whose access token is not the staged one.
    manager, docker, agent = env
    directory = manager._agent_dir(agent.id)
    write_auth_store(directory, {"version": 1, "profiles": {"xai:default": STALE_XAI}})
    monkeypatch.setattr(docker, "run", Doctor(docker, directory, access="unexpected-access"))
    log = MagicMock()
    monkeypatch.setattr(manager_module, "logger", log)
    # When the import runs.
    imported = await import_login(manager, docker, agent)
    # Then the import failed although the provider is stored, and the doctor's profile was not overwritten.
    assert imported is False
    assert stored_profiles(directory)["xai:default"]["access"] == "unexpected-access"
    log.error.assert_called()


@pytest.mark.parametrize(
    "breakage",
    [
        "symlinked database",
        "symlinked -wal",
        "symlinked -shm",
        "symlinked -journal",
        "unparsable store",
        "store without profiles",
        "deeply nested store",
        "locked database",
    ],
)
async def test_a_store_that_cannot_be_edited_fails_the_import_before_the_doctor_and_stays_untouched(
    env, login, monkeypatch, tmp_path, breakage
):
    # Given a guest that stores a stale login in a store the engine must not, or cannot, edit.
    manager, docker, agent = env
    directory = manager._agent_dir(agent.id)
    watched = directory
    held = None
    if breakage == "symlinked database":
        watched = tmp_path / "elsewhere"
        write_auth_store(watched, {"version": 1, "profiles": {"xai:default": STALE_XAI}})
        (directory / "state").mkdir()
        (directory / STATE_DATABASE).symlink_to(watched / STATE_DATABASE)
    else:
        write_auth_store(directory, {"version": 1, "profiles": {"xai:default": STALE_XAI}})
    if breakage.startswith("symlinked -"):
        (directory / f"{STATE_DATABASE}{breakage.removeprefix('symlinked ')}").symlink_to(tmp_path / "nowhere")
    elif breakage == "unparsable store":
        write_auth_store(directory, "{not json")
    elif breakage == "store without profiles":
        write_auth_store(directory, {"version": 1})
    elif breakage == "deeply nested store":
        # How deep a store must be to exhaust the parser depends on the build, so pin what the parser raises then.
        write_auth_store(directory, {"version": 1, "profiles": {"xai:default": STALE_XAI}})

        def too_deep(_value):
            raise RecursionError("maximum recursion depth exceeded while decoding a JSON array")

        monkeypatch.setattr(manager_module, "json_loads_value", too_deep)
    elif breakage == "locked database":
        monkeypatch.setattr(manager_module, "_AUTH_STORE_LOCK_SECONDS", 0)
        held = sqlite3.connect(directory / STATE_DATABASE, isolation_level=None)
        held.execute("BEGIN IMMEDIATE")
    before = auth_store_row(watched)
    doctor = Doctor(docker, directory)
    monkeypatch.setattr(docker, "run", doctor)
    # When the import runs.
    try:
        imported = await import_login(manager, docker, agent)
    finally:
        if held is not None:
            held.close()
    # Then it failed before the doctor ran, the store is as it was, and no hand-off file is left.
    assert imported is False
    assert doctor.calls == []
    assert auth_store_row(watched) == before
    assert handoff_files(manager, agent) == [False, False]


async def test_a_state_database_without_the_auth_store_table_imports_the_login_normally(env, login, monkeypatch):
    # Given a stopped guest whose state database has other tables but not the auth profile store's.
    manager, docker, agent = env
    directory = manager._agent_dir(agent.id)
    (directory / STATE_DATABASE).parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(directory / STATE_DATABASE)) as db, db:
        _ = db.execute("CREATE TABLE schema_meta (name TEXT PRIMARY KEY)")
    monkeypatch.setattr(docker, "run", Doctor(docker, directory))
    # When the import runs.
    imported = await import_login(manager, docker, agent)
    # Then there was no profile to remove, the doctor ran and imported the login, and no hand-off file is left.
    assert imported is True
    assert docker.events.count("doctor") == 1
    assert stored_profiles(directory)["xai:default"]["access"] == ROW_ACCESS
    assert handoff_files(manager, agent) == [False, False]


async def test_a_failed_doctor_on_resume_still_starts_the_guest_when_one_of_two_logins_was_absent(
    env, login, monkeypatch
):
    # Given a guest that stores a stale Grok login and lacks the ChatGPT login its agent is also assigned.
    manager, docker, agent = env
    directory = manager._agent_dir(agent.id)
    chatgpt = chatgpt_row(login.row.tenant_id)
    monkeypatch.setattr(manager_module.llm_model_dao, "get_many", AsyncMock(return_value=[login.row, chatgpt]))
    login.refresh.side_effect = lambda model: model
    agent.fallback_model_id = chatgpt.id
    write_auth_store(directory, {"version": 1, "profiles": {"xai:default": STALE_XAI}})
    failure = DockerException(["docker", "run"], 1, stderr=b"doctor failed")
    monkeypatch.setattr(docker, "run", Doctor(docker, directory, imports=False, failure=failure))
    # When Start resumes the guest.
    result = await manager.start_container(agent)
    # Then the guest starts on the login it had and no hand-off file is left.
    assert result == "old"
    assert docker.starts == ["old"]
    assert stored_profiles(directory) == {"xai:default": STALE_XAI}
    assert handoff_files(manager, agent) == [False, False]


async def test_a_restore_that_cannot_parse_the_store_does_not_hide_the_failed_import(env, login, monkeypatch):
    # Given a stale login, a doctor that fails, and a store the restore cannot parse.
    manager, docker, agent = env
    directory = manager._agent_dir(agent.id)
    write_auth_store(directory, {"version": 1, "profiles": {"xai:default": STALE_XAI}})
    monkeypatch.setattr(docker, "run", Doctor(docker, directory, imports=False, failure=DockerException(["docker"], 1)))

    def too_deep(_agent_dir, _removed):
        raise RecursionError

    monkeypatch.setattr(AgentManager, "_restore_stored_logins", staticmethod(too_deep))
    log = MagicMock()
    monkeypatch.setattr(manager_module, "logger", log)
    # When the import runs.
    imported = await import_login(manager, docker, agent)
    # Then it answers False like any failed import, and the lost restore is logged.
    assert imported is False
    assert "did not get its previous subscription login back" in repr(log.error.call_args_list)


class Blocked:
    """A step that parks on its lane thread until the test releases it, and wakes the loop once it is parked."""

    def __init__(self) -> None:
        self.entered = anyio.Event()
        self.release = threading.Event()
        self._token = anyio.lowlevel.current_token()

    def park(self) -> None:
        anyio.from_thread.run_sync(self.entered.set, token=self._token)
        assert self.release.wait(10)


class BusyLane:
    """A config lane whose every call begins with a cancellation point, as a call that has to wait for a free slot does."""

    def __init__(self, lane: ThreadLane) -> None:
        self._lane = lane

    async def run[Result](self, work: Callable[[], Result]) -> Result:
        await anyio.lowlevel.checkpoint()
        return await self._lane.run(work)


async def cancellable_import(manager, docker, agent, scopes: list[anyio.CancelScope]) -> bool:
    with anyio.CancelScope() as scope:
        scopes.append(scope)
        _ = await import_login(manager, docker, agent)
    return scope.cancelled_caught


async def test_a_start_cancelled_while_the_stale_login_is_being_removed_gets_it_back(env, login, monkeypatch):
    # Given a stale login, and a removal that parks on its thread once the profile is out of the store.
    manager, docker, agent = env
    directory = manager._agent_dir(agent.id)
    write_auth_store(directory, {"version": 1, "profiles": {"xai:default": STALE_XAI}})
    doctor = Doctor(docker, directory)
    monkeypatch.setattr(docker, "run", doctor)
    removal = Blocked()
    remove = AgentManager._remove_stored_logins

    def parked_removal(agent_dir, profile_ids, removed):
        _ = remove(agent_dir, profile_ids, removed)
        removal.park()
        return removed

    monkeypatch.setattr(AgentManager, "_remove_stored_logins", staticmethod(parked_removal))
    task = asyncio.create_task(import_login(manager, docker, agent))
    await asyncio.wait_for(removal.entered.wait(), 5)
    assert stored_profiles(directory) == {}
    # When the start is cancelled while that thread runs, and the thread then finishes.
    task.cancel()
    removal.release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)
    # Then the profile it took out is back, no doctor ran, and no hand-off file is left.
    assert stored_profiles(directory) == {"xai:default": STALE_XAI}
    assert doctor.calls == []
    assert handoff_files(manager, agent) == [False, False]


async def test_a_start_cancelled_while_the_doctor_runs_gets_the_stale_login_back_even_from_a_busy_lane(
    env, login, monkeypatch
):
    # Given a stale login, a doctor that parks on its thread and imports nothing, and a config lane whose every call
    # begins with a cancellation point (a call that has to wait for a free slot does).
    manager, docker, agent = env
    directory = manager._agent_dir(agent.id)
    write_auth_store(directory, {"version": 1, "profiles": {"xai:default": STALE_XAI}})
    doctor = Doctor(docker, directory, imports=False)
    parked = Blocked()

    def parked_doctor(image, command, **kwargs):
        parked.park()
        return doctor(image, command, **kwargs)

    monkeypatch.setattr(docker, "run", parked_doctor)
    monkeypatch.setattr(manager_module, "GUEST_CONFIG_LANE", BusyLane(manager_module.GUEST_CONFIG_LANE))
    scopes: list[anyio.CancelScope] = []
    task = asyncio.create_task(cancellable_import(manager, docker, agent, scopes))
    await asyncio.wait_for(parked.entered.wait(), 5)
    assert stored_profiles(directory) == {}
    # When the scope is cancelled while the doctor runs, and the doctor then returns.
    scopes[0].cancel()
    parked.release.set()
    cancelled = await asyncio.wait_for(task, 5)
    # Then the cancellation was delivered and the profile the import took out is back.
    assert cancelled is True
    assert stored_profiles(directory) == {"xai:default": STALE_XAI}


async def test_a_start_cancelled_while_a_failing_doctor_runs_still_deletes_the_hand_off_files_from_a_busy_lane(
    env, login, monkeypatch
):
    # Given a stale login, a doctor that parks on its thread and then fails without touching the hand-off files, and a
    # config lane whose every call begins with a cancellation point.
    manager, docker, agent = env
    directory = manager._agent_dir(agent.id)
    write_auth_store(directory, {"version": 1, "profiles": {"xai:default": STALE_XAI}})
    doctor = Doctor(docker, directory, imports=False, failure=DockerException(["docker", "run"], 125))
    parked = Blocked()

    def parked_doctor(image, command, **kwargs):
        parked.park()
        return doctor(image, command, **kwargs)

    monkeypatch.setattr(docker, "run", parked_doctor)
    monkeypatch.setattr(manager_module, "GUEST_CONFIG_LANE", BusyLane(manager_module.GUEST_CONFIG_LANE))
    scopes: list[anyio.CancelScope] = []
    task = asyncio.create_task(cancellable_import(manager, docker, agent, scopes))
    await asyncio.wait_for(parked.entered.wait(), 5)
    assert handoff_files(manager, agent) == [True, True]
    # When the scope is cancelled while the doctor runs, and the doctor then fails.
    scopes[0].cancel()
    parked.release.set()
    _ = await asyncio.wait_for(task, 5)
    # Then the profile the import took out is back and no hand-off file is left beside the stopped guest.
    assert stored_profiles(directory) == {"xai:default": STALE_XAI}
    assert handoff_files(manager, agent) == [False, False]
