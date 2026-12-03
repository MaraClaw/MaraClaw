"""The OpenClaw version floor: the version that last wrote an agent's state against the image a guest runs on it."""

import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from pywhales import DockerClient

import test_guest_start_safety as start_fixtures
from app.config import get_settings
from app.services import guest_start, openclaw_update_floor as floor
from app.services.guest_admission import GuestStartPreflightError
from app.services.openclaw_update_floor import STATE_DB, image_version, state_version
from openclaw_update_fakes import write_state_db

env = start_fixtures.env
PIN = "sha256:" + "a" * 64


def test_state_version_is_the_app_version_the_state_database_records(tmp_path: Path):
    write_state_db(tmp_path, "2026.12.1")
    assert state_version(tmp_path) == (2026, 12, 1)


def test_an_agent_that_never_ran_has_no_state_version(tmp_path: Path):
    assert state_version(tmp_path) is None


def test_a_state_database_without_schema_meta_gives_no_evidence(tmp_path: Path):
    # Given a database that predates the table.
    (tmp_path / STATE_DB).parent.mkdir(parents=True)
    with closing(sqlite3.connect(tmp_path / STATE_DB)) as db, db:
        _ = db.execute("CREATE TABLE config_machine_state (state_key TEXT PRIMARY KEY, value_json TEXT)")
    # Then the guard has nothing to compare against.
    assert state_version(tmp_path) is None


@pytest.fixture
def fresh_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(floor, "_image_versions", {})


def _client(ids: dict[str, str]) -> DockerClient:
    def inspect(reference: str) -> SimpleNamespace:
        return SimpleNamespace(id=ids[reference])

    return cast("DockerClient", SimpleNamespace(image=SimpleNamespace(inspect=inspect)))


@pytest.mark.usefixtures("fresh_cache")
def test_an_image_id_is_probed_once_however_many_tags_or_agents_ask(monkeypatch: pytest.MonkeyPatch):
    # Given two tags of one image and an image of another version; banners are the lab images' `openclaw --version`.
    banners = {"sha256:one": "OpenClaw 2026.12.1 (6a27c35)\n", "sha256:two": "OpenClaw 2026.11.13 (4325eea)\n"}
    probed: list[str] = []

    def run_one_off(_client: object, image: str, _script: str, **_options: object) -> str:
        probed.append(image)
        return banners[image]

    monkeypatch.setattr(floor, "run_one_off", run_one_off)
    client = _client({"arm64-openclaw:2026.12.1": "sha256:one", "openclaw:latest": "sha256:one", "old": "sha256:two"})
    # When several agents ask.
    versions = [
        image_version(client, "arm64-openclaw:2026.12.1", uuid4()),
        image_version(client, "openclaw:latest", uuid4()),
        image_version(client, "old", uuid4()),
        image_version(client, "old", uuid4()),
    ]
    # Then each image id ran one container.
    assert versions == [(2026, 12, 1), (2026, 12, 1), (2026, 11, 13), (2026, 11, 13)]
    assert probed == ["sha256:one", "sha256:two"]


@pytest.mark.usefixtures("fresh_cache")
def test_an_image_that_prints_no_version_is_an_error_and_is_not_cached(monkeypatch: pytest.MonkeyPatch):
    outputs = iter(["", "OpenClaw 2026.12.1 (6a27c35)\n"])
    monkeypatch.setattr(floor, "run_one_off", lambda *_args, **_options: next(outputs))
    client = _client({"image": "sha256:one"})
    with pytest.raises(OSError, match="printed no OpenClaw version"):
        _ = image_version(client, "image", uuid4())
    assert image_version(client, "image", uuid4()) == (2026, 12, 1)


async def test_a_guest_is_not_created_from_an_image_older_than_its_state(env, monkeypatch: pytest.MonkeyPatch):
    # Given an agent whose state a 2026.12.1 gateway wrote, and a guest to create from an image running 2026.11.13.
    manager, docker, agent = env
    docker.guests.clear()
    agent.container_id = None
    write_state_db(manager._agent_dir(agent.id), "2026.12.1")
    monkeypatch.setattr(guest_start, "image_version", lambda *_args: (2026, 11, 13))
    # When Start has to create the guest.
    with pytest.raises(GuestStartPreflightError) as refusal:
        await manager.start_container(agent)
    # Then it is refused as a configuration failure, which no retry repairs, and no container was run.
    assert refusal.value.code == "configuration_failed"
    assert docker.runs == []


@pytest.mark.parametrize("written_by", ["2026.11.12", "2026.12.1"])
async def test_a_guest_is_created_from_the_pinned_image_when_it_is_not_older_than_the_state(
    env, monkeypatch: pytest.MonkeyPatch, written_by: str
):
    # Given a pinned agent and an image running 2026.12.1.
    manager, docker, agent = env
    docker.guests.clear()
    agent.container_id = None
    agent.openclaw_image_id = PIN
    write_state_db(manager._agent_dir(agent.id), written_by)
    probed: list[str] = []

    def version(_client: object, image: str, _agent_id: object) -> tuple[int, ...]:
        probed.append(image)
        return (2026, 12, 1)

    monkeypatch.setattr(guest_start, "image_version", version)
    monkeypatch.setattr(guest_start, "guest_ready", AsyncMock(return_value=True))
    # When Start creates the guest.
    _ = await manager.start_container(agent)
    # Then the pin, not the configured default, was checked and run.
    assert probed == [PIN]
    assert docker.images == [PIN]


async def test_an_agent_without_state_is_created_without_a_version_probe(env, monkeypatch: pytest.MonkeyPatch):
    manager, docker, agent = env
    docker.guests.clear()
    agent.container_id = None

    def forbidden(*_args: object) -> tuple[int, ...]:
        raise AssertionError("an agent that never ran needs no version probe")

    monkeypatch.setattr(guest_start, "image_version", forbidden)
    monkeypatch.setattr(guest_start, "guest_ready", AsyncMock(return_value=True))
    _ = await manager.start_container(agent)
    assert docker.images == [get_settings().MARACLAW_OPENCLAW_IMAGE]


@pytest.mark.parametrize("status", ["running", "exited"])
async def test_an_existing_guest_is_started_without_a_version_probe(env, monkeypatch: pytest.MonkeyPatch, status: str):
    # Given an existing guest, state a newer OpenClaw wrote than the default image runs, and a probe that must not run.
    manager, docker, agent = env
    docker.guests["old"].state.status = status
    write_state_db(manager._agent_dir(agent.id), "2099.1.1")

    def forbidden(*_args: object) -> tuple[int, ...]:
        raise AssertionError("starting an existing container needs no version probe")

    def start(reference: str) -> None:
        docker.guests[reference].state.status = "running"

    monkeypatch.setattr(guest_start, "image_version", forbidden)
    monkeypatch.setattr(guest_start, "guest_ready", AsyncMock(return_value=True))
    monkeypatch.setattr(docker, "start", start, raising=False)
    # When Start starts it, as for any restart of a stopped agent.
    assert await manager.start_container(agent) == "old"
    assert docker.runs == []
