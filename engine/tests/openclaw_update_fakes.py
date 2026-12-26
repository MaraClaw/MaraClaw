"""In-memory Docker, manager and store doubles for the OpenClaw upgrade executor."""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Awaitable, Callable, Sequence
from contextlib import closing
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import anyio
import anyio.lowlevel
import pytest
from pywhales.exceptions import DockerException

from app.config import get_settings
from app.dao.openclaw_update_dao import SUCCEEDED_SWEEP_LIMIT
from app.records.agent import AgentRecord
from app.records.openclaw_update import OpenClawUpdateRunRecord, RunJournal
from app.services import openclaw_update_executor
from app.services.agent_manager import guest_container_name
from app.services.agent_resource_pressure_docker import GuestInspection, _inspection
from app.services.agent_state_snapshot import AGENT_DB
from app.services.docker_capacity import DockerBusyError, DockerPriority, docker_priority
from app.services.guest_folders import put_back_guest_folders
from app.services.guest_image import image_repository
from app.services.openclaw_update_docker import ContainerInfo
from app.services.openclaw_update_floor import CONFIG, STATE_DB, Version
from app.services.openclaw_update_preflight import Staged

NEW_IMAGE = "sha256:new-image"
OLD_IMAGE = "sha256:old-image"
PULLED_DIGEST = "sha256:" + "d" * 64
REGISTRY_IMAGE = "registry.example/ns/openclaw:2026.12.1"

# schema_meta as OpenClaw 2026.12.1 creates it in state/openclaw.sqlite (PRAGMA user_version 41), with the row its
# first boot leaves; copied from a real guest.
_SCHEMA_META = """CREATE TABLE schema_meta (
  meta_key TEXT NOT NULL PRIMARY KEY,
  role TEXT NOT NULL,
  schema_version INTEGER NOT NULL,
  agent_id TEXT,
  app_version TEXT,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL
) STRICT"""

# `docker inspect` State and RestartCount of arm64-openclaw:2026.11.13 started with restart policy unless-stopped on
# state 2026.12.1 had migrated, caught while Docker waits to restart the gateway that exited 78 (a real capture).
GATEWAY_REFUSED_STATE = {
    "Status": "restarting",
    "Running": True,
    "Paused": False,
    "Restarting": True,
    "OOMKilled": False,
    "Dead": False,
    "Pid": 0,
    "ExitCode": 78,
    "Error": "",
    "StartedAt": "2026-12-03T03:34:27.773636009Z",
    "FinishedAt": "2026-12-03T03:34:31.425889303Z",
}
GATEWAY_REFUSED_RESTARTS = 8

# What `openclaw database preflight` and `preflight-agent` really printed and exited with (OpenClaw 2026.12.1 and
# 2026.11.13, Lab-5 B2-DB; 2026.12.6 and 2026.12.5, Lab-2 s1 and s4), by case.
CAPTURED = json.loads(
    (Path(__file__).parent / "fixtures" / "openclaw_database_preflight.json").read_text(encoding="utf-8")
)


# What `openclaw database preflight` and `preflight-agent` really printed, in one removed one-off container of each image
# over files that do not exist (nothing mounted), with the exit marker the engine's script appends to each: 2026.12.5
# targets the state schema 41 and the agent schema 43, 2026.12.6 targets 42 and 45 (lab 2026-12-09).
SCHEMA_PROBE_1205 = """\
{
  "schema": "openclaw.state-schema-preflight.v1",
  "databasePath": "/pf/openclaw.sqlite",
  "targetVersion": 41,
  "foundVersion": null,
  "ownership": null,
  "issues": [],
  "status": "indeterminate",
  "requiresWrite": false,
  "reason": "ENOENT: no such file or directory, realpath '/pf/openclaw.sqlite'"
}
@@exit state 1
{
  "schema": "openclaw.agent-schema-preflight.v1",
  "databasePath": "/pf/openclaw-agent.sqlite",
  "agentId": "main",
  "targetVersion": 43,
  "requiresWrite": false,
  "issues": [],
  "foundVersion": null,
  "status": "indeterminate",
  "reason": "ENOENT: no such file or directory, realpath '/pf/openclaw-agent.sqlite'"
}
@@exit agent 1
"""
SCHEMA_PROBE_1206 = """\
{
  "schema": "openclaw.state-schema-preflight.v1",
  "databasePath": "/pf/openclaw.sqlite",
  "targetVersion": 42,
  "foundVersion": null,
  "ownership": null,
  "issues": [],
  "status": "indeterminate",
  "requiresWrite": false,
  "reason": "ENOENT: no such file or directory, realpath '/pf/openclaw.sqlite'"
}
@@exit state 1
{
  "schema": "openclaw.agent-schema-preflight.v1",
  "databasePath": "/pf/openclaw-agent.sqlite",
  "agentId": "main",
  "targetVersion": 45,
  "requiresWrite": false,
  "issues": [],
  "foundVersion": null,
  "status": "indeterminate",
  "reason": "ENOENT: no such file or directory, realpath '/pf/openclaw-agent.sqlite'"
}
@@exit agent 1
"""


def printed(case: str, *names: str) -> str:
    """What the preflight script prints for the named commands of a captured case: the CLI's stdout, then its marker."""
    return "".join(f"{CAPTURED[case][name]['stdout']}@@exit {name} {CAPTURED[case][name]['exit']}\n" for name in names)


def write_state_db(agent_dir: Path, app_version: str, user_version: int = 0) -> None:
    """The state database of a guest whose state records OpenClaw ``app_version`` and is at ``user_version``."""
    path = agent_dir / STATE_DB
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        _ = db.execute(_SCHEMA_META)
        _ = db.execute(
            "INSERT INTO schema_meta VALUES ('primary', 'global', 41, NULL, ?, 1796268560920, 1796268560920)",
            (app_version,),
        )
        _ = db.execute(f"PRAGMA user_version = {user_version}")


def write_agent_db(agent_dir: Path, user_version: int) -> None:
    """The agent database of a guest, at ``user_version``."""
    path = agent_dir / AGENT_DB
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db:
        _ = db.execute(f"PRAGMA user_version = {user_version}")


def write_config(agent_dir: Path, last_touched_version: str | None = None) -> None:
    """The ``openclaw.json`` of a guest whose last writer was OpenClaw ``last_touched_version``; None: a config with no stamp."""
    agent_dir.mkdir(parents=True, exist_ok=True)
    meta = {} if last_touched_version is None else {"lastTouchedVersion": last_touched_version}
    _ = (agent_dir / CONFIG).write_text(json.dumps({"meta": meta}), encoding="utf-8")


def refused_gateway(
    state: dict[str, object] | None = None, restarts: int = GATEWAY_REFUSED_RESTARTS
) -> GuestInspection:
    """What the adapter reads from a replacement whose gateway refused to start; ``state`` overrides captured fields."""
    return _inspection({"Id": "new", "State": {**GATEWAY_REFUSED_STATE, **(state or {})}, "RestartCount": restarts})


@dataclass(slots=True)
class FakeContainer:
    id: str
    name: str
    image_id: str
    running: bool = True
    restart: str = "unless-stopped"
    agent_id: str | None = None
    env: tuple[str, ...] = ()


@dataclass(slots=True)
class FakeDocker:
    containers: dict[str, FakeContainer] = field(default_factory=dict[str, FakeContainer])
    pull_error: bool = False
    pulled: list[str] = field(default_factory=list[str])
    resolved: list[str] = field(default_factory=list[str])
    inspected: list[str] = field(default_factory=list[str])
    ready_results: dict[str, list[bool]] = field(default_factory=dict[str, list[bool]])
    on_ready: Callable[[str], None] | None = None
    calls: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])
    probe_seconds: float = 1.0
    probe_clock: float = 0.0
    target_version: Version = (2026, 12, 1)
    versions_read: list[str] = field(default_factory=list[str])
    run_states: dict[str, GuestInspection] = field(default_factory=dict[str, GuestInspection])
    states_read: list[str] = field(default_factory=list[str])
    # What the target image's preflight prints: both databases current unless a test scripts otherwise or a failure.
    preflight_output: str | None = None
    moved_out: Path = Path("nowhere")
    preflight_error: Exception | None = None
    on_preflight: Callable[[Staged], None] | None = None
    preflighted: list[str] = field(default_factory=list[str])

    def clock(self) -> float:
        """Virtual time driven by the probes and any waits scripted by the test."""
        return self.probe_clock

    def _find(self, ref: str) -> FakeContainer | None:
        for container in self.containers.values():
            if ref in (container.id, container.name):
                return container
        return None

    def pull(self, reference: str) -> str:
        self.pulled.append(reference)
        if self.pull_error:
            raise DockerException(["docker", "pull", reference], 1)
        return f"{image_repository(reference)}@{PULLED_DIGEST}"

    def image_id(self, reference: str) -> str:
        self.resolved.append(reference)
        return NEW_IMAGE

    def inspect(self, reference: str) -> ContainerInfo | None:
        self.inspected.append(reference)
        found = self._find(reference)
        return ContainerInfo(found.id, found.name, found.image_id, found.agent_id, found.env) if found else None

    def stop(self, reference: str) -> None:
        self.calls.append(("stop", reference))
        found = self._find(reference)
        if found is not None:
            found.running = False

    def start(self, reference: str) -> None:
        self.calls.append(("start", reference))
        found = self._find(reference)
        if found is None:
            raise DockerException(["docker", "start", reference], 1)
        found.running = True

    def bring_back(self, reference: str, agent_dir: Path, path: PurePosixPath) -> Sequence[PurePosixPath]:
        """Copies what ``moved_out`` holds for a link, as the stopped container would."""
        self.calls.append(("bring_back", f"{reference}:{path}"))
        (agent_dir / path).unlink()
        _ = (self.moved_out / path).copy(agent_dir / path)
        return put_back_guest_folders(agent_dir, container_kept=True)

    def set_restart(self, reference: str, policy: str) -> None:
        self.calls.append(("restart", f"{reference}={policy}"))
        found = self._find(reference)
        if found is not None:
            found.restart = policy

    def rename(self, reference: str, name: str) -> None:
        self.calls.append(("rename", f"{reference}->{name}"))
        if any(c.name == name for c in self.containers.values()):
            raise DockerException(["docker", "rename"], 1)
        found = self._find(reference)
        if found is None:
            raise DockerException(["docker", "rename"], 1)
        found.name = name

    def remove(self, reference: str) -> None:
        self.calls.append(("remove", reference))
        found = self._find(reference)
        if found is not None:
            del self.containers[found.id]

    def openclaw_version(self, image: str, agent_id: uuid.UUID) -> Version:
        self.versions_read.append(image)
        return self.target_version

    def preflight(self, image: str, agent_id: uuid.UUID, staged: Staged) -> str:
        self.preflighted.append(image)
        if self.on_preflight is not None:
            self.on_preflight(staged)
        if self.preflight_error is not None:
            raise self.preflight_error
        return printed("exact", *staged.databases) if self.preflight_output is None else self.preflight_output

    def run_state(self, reference: str, timeout: float) -> GuestInspection | None:
        assert timeout > 0
        self.states_read.append(reference)
        return self.run_states.get(reference)

    def ready(self, reference: str, timeout: float) -> bool:
        assert timeout > 0
        self.probe_clock += self.probe_seconds
        if self.on_ready is not None:
            self.on_ready(reference)
        found = self._find(reference)
        script = self.ready_results.get(reference, [])
        if script:
            return script.pop(0)
        return found is not None and found.running


def use_target_image(monkeypatch: pytest.MonkeyPatch, image: str = REGISTRY_IMAGE) -> None:
    """Configure the upgrade target; a registry reference is pulled first, a bare local one is only inspected."""
    monkeypatch.setattr(get_settings(), "MARACLAW_OPENCLAW_IMAGE", image)


def use_probe_clock(monkeypatch: pytest.MonkeyPatch, docker: FakeDocker) -> None:
    """Measure the executor's readiness budget on ``docker.clock`` instead of the event loop's wall clock."""
    monkeypatch.setattr(openclaw_update_executor, "monotonic", docker.clock)


def record_backoff(monkeypatch: pytest.MonkeyPatch, docker: FakeDocker) -> list[float]:
    """Like ``use_probe_clock``, and the executor's sleeps are recorded instead of waited out."""
    delays: list[float] = []

    async def sleep(seconds: float) -> None:
        delays.append(seconds)
        docker.probe_clock += seconds
        await anyio.lowlevel.checkpoint()

    use_probe_clock(monkeypatch, docker)
    monkeypatch.setattr(openclaw_update_executor, "anyio", SimpleNamespace(sleep=sleep))
    return delays


class FakeManager:
    """Stands in for AgentManager: starts a named container and dirties the agent directory like a live writer."""

    def __init__(self, docker: FakeDocker, root: Path) -> None:
        self.docker: FakeDocker = docker
        self.docker_client: FakeDocker = docker
        self.root: Path = root
        self.starts: list[tuple[str, bool]] = []
        self.priorities: list[DockerPriority] = []
        self.busy_start: bool = False
        self.fail_start: bool = False
        self.on_start_failure: Callable[[], None] | None = None
        self.after_start: Callable[[], Awaitable[None]] | None = None

    def _agent_dir(self, agent_id: uuid.UUID) -> Path:
        return self.root / str(agent_id)

    async def start_container(
        self, agent: AgentRecord, *, image: str | None = None, rehydrate: bool = True
    ) -> str | None:
        self.starts.append((image or "", rehydrate))
        self.priorities.append(docker_priority.get())
        agent_dir = self._agent_dir(agent.id)
        (agent_dir / "workspace" / "written-by-new-writer.txt").write_text("new", encoding="utf-8")
        if self.busy_start:
            raise DockerBusyError
        if self.fail_start:
            if self.on_start_failure is not None:
                self.on_start_failure()
            return None
        name = guest_container_name(agent.id)
        for stale in [c for c in self.docker.containers.values() if c.name == name]:
            del self.docker.containers[stale.id]
        container = FakeContainer(
            id=f"new-{uuid.uuid4().hex[:6]}", name=name, image_id=image or "", agent_id=str(agent.id)
        )
        self.docker.containers[container.id] = container
        agent.container_id = container.id
        agent.container_port = 18900
        if self.after_start is not None:
            await self.after_start()
        return container.id


@dataclass(slots=True)
class FakeStore:
    agents: dict[uuid.UUID, AgentRecord]
    runs: dict[uuid.UUID, OpenClawUpdateRunRecord]
    updated_at: dict[uuid.UUID, datetime] = field(default_factory=dict[uuid.UUID, datetime])
    writes: list[uuid.UUID] = field(default_factory=list[uuid.UUID])

    async def list_active(self) -> list[OpenClawUpdateRunRecord]:
        return [run for run in self.runs.values() if run.active]

    async def list_recent_succeeded(self, since: datetime, after: uuid.UUID | None) -> list[OpenClawUpdateRunRecord]:
        return sorted(
            (
                run
                for run in self.runs.values()
                if run.state == "succeeded"
                and "artifacts_removed_at" not in run.journal
                and self.updated_at.get(run.id, run.created_at or since) >= since
                and (after is None or run.id > after)
            ),
            key=lambda run: run.id,
        )[:SUCCEEDED_SWEEP_LIMIT]

    async def mark_artifacts_removed(self, run_id: uuid.UUID) -> None:
        self.writes.append(run_id)
        run = self.runs[run_id]
        if run.state == "succeeded":
            journal: RunJournal = {**run.journal, "artifacts_removed_at": datetime.now(UTC).isoformat()}
            self.runs[run_id] = replace(run, journal=journal)

    async def active_for_agent(self, agent_id: uuid.UUID) -> OpenClawUpdateRunRecord | None:
        return next((run for run in self.runs.values() if run.agent_id == agent_id and run.active), None)

    async def get_run(self, run_id: uuid.UUID) -> OpenClawUpdateRunRecord | None:
        return self.runs.get(run_id)

    async def get_agent(self, agent_id: uuid.UUID) -> AgentRecord | None:
        agent = self.agents.get(agent_id)
        return replace(agent) if agent is not None else None

    async def begin_cutover(self, run_id: uuid.UUID, journal: RunJournal) -> bool:
        self.writes.append(run_id)
        run = self.runs[run_id]
        if run.state != "pending":
            return False
        self.runs[run_id] = replace(run, state="cutover", journal=journal)
        return True

    async def set_journal(self, run_id: uuid.UUID, journal: RunJournal) -> None:
        self.writes.append(run_id)
        self.runs[run_id] = replace(self.runs[run_id], journal=journal)

    async def finish_failed(self, run_id: uuid.UUID, code: str) -> None:
        self.writes.append(run_id)
        run = self.runs[run_id]
        if run.active:
            self.runs[run_id] = replace(run, state="failed", failure_code=code)

    async def fail_pending(self, run_id: uuid.UUID, code: str) -> bool:
        self.writes.append(run_id)
        run = self.runs[run_id]
        if run.state != "pending":
            return False
        self.runs[run_id] = replace(run, state="failed", failure_code=code)
        return True

    async def publish_success(
        self,
        run_id: uuid.UUID,
        agent_id: uuid.UUID,
        *,
        old_container_id: str,
        new_container_id: str,
        port: int | None,
        image_id: str,
        keep_stopped: bool = False,
    ) -> bool:
        self.writes.append(run_id)
        agent, run = self.agents.get(agent_id), self.runs.get(run_id)
        if (
            agent is None
            or run is None
            or run.state != "cutover"
            or agent.container_id != old_container_id
            or agent.status not in (("stopped",) if keep_stopped else ("running", "idle"))
            or agent.is_expired
        ):
            return False
        self.agents[agent_id] = replace(
            agent,
            container_id=new_container_id,
            container_port=port,
            openclaw_image_id=image_id,
            status="stopped" if keep_stopped else "running",
        )
        self.runs[run_id] = replace(run, state="succeeded")
        self.updated_at[run_id] = datetime.now(UTC)
        return True

    async def pin_image(self, agent_id: uuid.UUID, image_id: str) -> None:
        self.writes.append(agent_id)
        if agent_id in self.agents:
            self.agents[agent_id] = replace(self.agents[agent_id], openclaw_image_id=image_id)

    async def mark_rollback_failed(self, agent_id: uuid.UUID, image_id: str | None) -> None:
        self.writes.append(agent_id)
        if agent_id in self.agents:
            self.agents[agent_id] = replace(self.agents[agent_id], openclaw_image_id=image_id, status="error")
