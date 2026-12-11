"""The OpenClaw floor: the version an agent's state records and the schema its databases are at, against the image a
guest runs on it."""

import json
import sqlite3
from collections.abc import Mapping
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from pywhales import DockerClient
from pywhales.exceptions import DockerException

import test_guest_start_safety as start_fixtures
from app.config import get_settings
from app.services import guest_start, openclaw_update_floor as floor, openclaw_update_preflight as preflight
from app.services.agent_state_snapshot import AGENT_DB
from app.services.guest_admission import GuestStartPreflightError
from app.services.openclaw_update_floor import (
    CONFIG,
    STATE_DB,
    Stamp,
    config_version,
    image_version,
    newest_stamp,
    schema_versions,
    state_version,
)
from openclaw_update_fakes import SCHEMA_PROBE_1205, SCHEMA_PROBE_1206, write_agent_db, write_config, write_state_db

env = start_fixtures.env
PIN = "sha256:" + "a" * 64
# The schemas OpenClaw 2026.12.5 runs: its state database at 41 and its agent database at 43.
SCHEMAS_1205 = {STATE_DB: 41, AGENT_DB: 43}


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


def test_schema_versions_are_the_user_versions_of_the_databases_the_agent_has(tmp_path: Path):
    # Given the state and agent databases a 2026.12.6 gateway migrated, whose stamp stayed 2026.12.5.
    write_state_db(tmp_path, "2026.12.5", user_version=42)
    write_agent_db(tmp_path, user_version=45)
    before = {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}
    # Then both are read, and reading leaves the files and the directory exactly as they were.
    assert schema_versions(tmp_path) == {STATE_DB: 42, AGENT_DB: 45}
    assert {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()} == before


def test_an_agent_without_databases_has_no_schema_versions(tmp_path: Path):
    assert schema_versions(tmp_path) == {}


def test_a_database_at_version_zero_or_unreadable_gives_no_evidence(tmp_path: Path):
    # Given a state database nobody migrated (user_version 0) and an agent database that is no database at all.
    write_state_db(tmp_path, "2026.12.5")
    (tmp_path / AGENT_DB).parent.mkdir(parents=True)
    _ = (tmp_path / AGENT_DB).write_bytes(b"not a database" * 100)
    # Then neither is evidence of a schema.
    assert schema_versions(tmp_path) == {}


def test_an_unreadable_database_does_not_hide_the_other_one(tmp_path: Path):
    (tmp_path / STATE_DB).parent.mkdir(parents=True)
    _ = (tmp_path / STATE_DB).write_bytes(b"not a database" * 100)
    write_agent_db(tmp_path, user_version=45)
    assert schema_versions(tmp_path) == {AGENT_DB: 45}


def test_config_version_is_the_version_that_last_wrote_the_config(tmp_path: Path):
    write_config(tmp_path, "2026.12.7")
    assert config_version(tmp_path) == (2026, 12, 7)


@pytest.mark.parametrize(
    "text", [" 2026.12.7 ", "\t2026.12.7\n", "2026.12.7-1", "2026.12.7-beta.1", "2026.12.7+build.5"]
)
def test_config_version_reads_the_main_version_of_a_stamp_the_gateway_parses(tmp_path: Path, text: str):
    write_config(tmp_path, text)
    assert config_version(tmp_path) == (2026, 12, 7)


@pytest.mark.parametrize(
    "text",
    [
        "2026.12.7.1",
        "2026.13",
        "2026.12.07",
        "2026.12.7-01",
        "2026.12.7-00",
        "2026.12.7-beta..1",
        "2026.12.7-beta.1.01",
        "2026.12.7-beta.1.",
        "2026.12.7-.1",
        "2026.12.8.1",
        "99999999999999999999.1.1",
        "9007199254740992.1.1",
        "\u0662\u0660\u0662\u0666.\u0661\u0662.\u0667",
        "\x1c2026.12.7",
        "\x852026.12.7",
        "2026.12.8-" + "a" * 300,
    ],
)
def test_a_stamp_the_gateway_cannot_parse_gives_no_evidence(tmp_path: Path, text: str):
    # Given a stamp the gateway's strict semver parse rejects, so the gateway treats it as no stamp and starts on it.
    write_config(tmp_path, text)
    assert config_version(tmp_path) is None


def test_an_agent_without_a_config_has_no_config_version(tmp_path: Path):
    assert config_version(tmp_path) is None


@pytest.mark.parametrize(
    "document",
    [
        {},
        {"meta": {}},
        {"meta": "2026.12.7"},
        {"meta": {"lastTouchedVersion": 20261207}},
        {"meta": {"lastTouchedVersion": ""}},
        {"meta": {"lastTouchedVersion": "latest"}},
    ],
)
def test_a_config_without_a_version_gives_no_evidence(tmp_path: Path, document: dict[str, object]):
    _ = (tmp_path / CONFIG).write_text(json.dumps(document), encoding="utf-8")
    assert config_version(tmp_path) is None


@pytest.mark.parametrize(
    "content",
    [
        b"{",
        b"[]",
        b'"2026.12.7"',
        b"\xff\xfe\x00",
        b"[" * (floor._CONFIG_LIMIT_BYTES // 4) + b"]" * (floor._CONFIG_LIMIT_BYTES // 4),
    ],
    ids=["truncated", "array", "string", "not text", "nested far deeper than the parser's limit"],
)
def test_a_config_that_is_not_a_json_object_gives_no_evidence(tmp_path: Path, content: bytes):
    _ = (tmp_path / CONFIG).write_bytes(content)
    assert config_version(tmp_path) is None


def test_an_oversized_config_gives_no_evidence(tmp_path: Path):
    # Given a config that carries a version but is larger than the read bound, as a guest can make it.
    document = {"meta": {"lastTouchedVersion": "2026.12.7"}, "padding": "x" * floor._CONFIG_LIMIT_BYTES}
    _ = (tmp_path / CONFIG).write_text(json.dumps(document), encoding="utf-8")
    assert config_version(tmp_path) is None


def test_a_config_that_is_a_link_is_not_followed(tmp_path: Path):
    # Given an openclaw.json the guest replaced with a link to a file outside its directory.
    outside = tmp_path / "outside.json"
    _ = outside.write_text(json.dumps({"meta": {"lastTouchedVersion": "2026.12.7"}}), encoding="utf-8")
    agent_dir = tmp_path / "agent"
    agent_dir.mkdir()
    (agent_dir / CONFIG).symlink_to(outside)
    # Then it gives no evidence.
    assert config_version(agent_dir) is None


@pytest.mark.parametrize(
    ("state", "config", "expected"),
    [
        ("2026.12.6", "2026.12.7", Stamp((2026, 12, 7), CONFIG)),
        ("2026.12.7", "2026.12.6", Stamp((2026, 12, 7), STATE_DB)),
        ("2026.12.6", "2026.12.6", Stamp((2026, 12, 6), STATE_DB)),
        ("2026.12.6", None, Stamp((2026, 12, 6), STATE_DB)),
        (None, "2026.12.7", Stamp((2026, 12, 7), CONFIG)),
        (None, None, None),
    ],
)
def test_the_newest_stamp_is_the_newer_of_the_state_database_and_the_config(
    tmp_path: Path, state: str | None, config: str | None, expected: Stamp | None
):
    if state is not None:
        write_state_db(tmp_path, state)
    if config is not None:
        write_config(tmp_path, config)
    assert newest_stamp(tmp_path) == expected


def test_a_config_nothing_stamped_is_no_stamp(tmp_path: Path):
    write_config(tmp_path)
    assert newest_stamp(tmp_path) is None


@pytest.fixture
def fresh_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(floor, "_image_versions", {})


@pytest.fixture
def fresh_targets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(preflight, "_image_targets", {})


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

    def forbidden_schemas(*_args: object) -> Mapping[str, int]:
        raise AssertionError("an agent that never ran needs no schema probe")

    monkeypatch.setattr(guest_start, "image_version", forbidden)
    monkeypatch.setattr(guest_start, "schema_targets", forbidden_schemas)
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

    def forbidden_schemas(*_args: object) -> Mapping[str, int]:
        raise AssertionError("starting an existing container needs no schema probe")

    def start(reference: str) -> None:
        docker.guests[reference].state.status = "running"

    monkeypatch.setattr(guest_start, "image_version", forbidden)
    monkeypatch.setattr(guest_start, "schema_targets", forbidden_schemas)
    monkeypatch.setattr(guest_start, "guest_ready", AsyncMock(return_value=True))
    monkeypatch.setattr(docker, "start", start, raising=False)
    # When Start starts it, as for any restart of a stopped agent.
    assert await manager.start_container(agent) == "old"
    assert docker.runs == []


def _agent_with(env, *, state: int | None, agent: int | None):
    """The env fixture with no guest and an agent whose databases are at the given schemas (None: no such database).

    The state database carries the stamp a 2026.12.6 gateway leaves after it migrated the state: 2026.12.5.
    """
    manager, docker, record = env
    docker.guests.clear()
    record.container_id = None
    if state is not None:
        write_state_db(manager._agent_dir(record.id), "2026.12.5", user_version=state)
    if agent is not None:
        write_agent_db(manager._agent_dir(record.id), user_version=agent)
    return manager, docker, record


@pytest.mark.parametrize(("state", "agent"), [(42, None), (None, 45), (41, 45), (42, 45)])
async def test_a_guest_is_not_created_from_an_image_whose_schema_is_older_than_a_database(
    env, monkeypatch: pytest.MonkeyPatch, state: int | None, agent: int | None
):
    # Given an image that runs the 2026.12.5 schemas, whose version the stamp of the state does not exceed.
    manager, docker, record = _agent_with(env, state=state, agent=agent)
    monkeypatch.setattr(guest_start, "image_version", lambda *_args: (2026, 12, 5))
    monkeypatch.setattr(guest_start, "schema_targets", lambda *_args: SCHEMAS_1205)
    # When Start has to create the guest, a database of which a newer gateway migrated (the state, the agent or both).
    with pytest.raises(GuestStartPreflightError) as refusal:
        await manager.start_container(record)
    # Then it is refused as a configuration failure, which no retry repairs, and no container was run.
    assert refusal.value.code == "configuration_failed"
    assert docker.runs == []


@pytest.mark.parametrize(("state", "agent"), [(41, 43), (40, 42), (41, None), (None, 43)])
async def test_a_guest_is_created_when_no_database_is_newer_than_the_schema_of_the_image(
    env, monkeypatch: pytest.MonkeyPatch, state: int | None, agent: int | None
):
    # Given databases at the schemas of the image (41, 43) or older.
    manager, docker, record = _agent_with(env, state=state, agent=agent)
    monkeypatch.setattr(guest_start, "image_version", lambda *_args: (2026, 12, 5))
    monkeypatch.setattr(guest_start, "schema_targets", lambda *_args: SCHEMAS_1205)
    monkeypatch.setattr(guest_start, "guest_ready", AsyncMock(return_value=True))
    # When Start creates the guest.
    _ = await manager.start_container(record)
    # Then it ran.
    assert docker.images == [get_settings().MARACLAW_OPENCLAW_IMAGE]


async def test_the_stamp_floor_refuses_on_its_own_when_the_schemas_agree(env, monkeypatch: pytest.MonkeyPatch):
    # Given a state at the schema of the image, written by a 2026.12.1 gateway, and an image running 2026.11.13.
    manager, docker, record = _agent_with(env, state=None, agent=None)
    write_state_db(manager._agent_dir(record.id), "2026.12.1", user_version=41)
    monkeypatch.setattr(guest_start, "image_version", lambda *_args: (2026, 11, 13))
    monkeypatch.setattr(guest_start, "schema_targets", lambda *_args: SCHEMAS_1205)
    # When Start has to create the guest.
    with pytest.raises(GuestStartPreflightError) as refusal:
        await manager.start_container(record)
    # Then the stamp refuses it.
    assert refusal.value.code == "configuration_failed"
    assert docker.runs == []


@pytest.mark.parametrize("failure", [OSError("no document"), DockerException(["docker", "run"], 125)])
async def test_a_failed_schema_probe_gives_no_evidence_and_the_guest_is_created(
    env, monkeypatch: pytest.MonkeyPatch, failure: Exception
):
    # Given a state ahead of the image and a probe whose container failed.
    manager, docker, record = _agent_with(env, state=42, agent=None)

    def probe(*_args: object) -> Mapping[str, int]:
        raise failure

    monkeypatch.setattr(guest_start, "image_version", lambda *_args: (2026, 12, 5))
    monkeypatch.setattr(guest_start, "schema_targets", probe)
    monkeypatch.setattr(guest_start, "guest_ready", AsyncMock(return_value=True))
    # When Start creates the guest, the gateway's own exit 78 and the cutover preflight stay the backstop.
    _ = await manager.start_container(record)
    assert docker.images == [get_settings().MARACLAW_OPENCLAW_IMAGE]


@pytest.mark.parametrize("targets", [{}, {STATE_DB: 41}])
async def test_an_image_that_names_no_schema_for_a_database_gives_no_evidence_about_it(
    env, monkeypatch: pytest.MonkeyPatch, targets: dict[str, int]
):
    # Given an agent database ahead of every schema the image names (it printed no usable document, or none for it).
    manager, docker, record = _agent_with(env, state=None, agent=45)
    monkeypatch.setattr(guest_start, "schema_targets", lambda *_args: targets)
    monkeypatch.setattr(guest_start, "guest_ready", AsyncMock(return_value=True))
    # Then the guest is created.
    _ = await manager.start_container(record)
    assert docker.images == [get_settings().MARACLAW_OPENCLAW_IMAGE]


async def test_databases_that_give_no_evidence_need_no_schema_probe(env, monkeypatch: pytest.MonkeyPatch):
    # Given an unreadable state database, where the one-off container would not be needed.
    manager, docker, record = _agent_with(env, state=None, agent=None)
    state_path = manager._agent_dir(record.id) / STATE_DB
    state_path.parent.mkdir(parents=True)
    _ = state_path.write_bytes(b"not a database" * 100)

    def forbidden(*_args: object) -> Mapping[str, int]:
        raise AssertionError("a database that gives no evidence needs no schema probe")

    monkeypatch.setattr(guest_start, "schema_targets", forbidden)
    monkeypatch.setattr(guest_start, "guest_ready", AsyncMock(return_value=True))
    _ = await manager.start_container(record)
    assert docker.images == [get_settings().MARACLAW_OPENCLAW_IMAGE]


async def test_a_state_at_version_zero_needs_no_schema_probe(env, monkeypatch: pytest.MonkeyPatch):
    # Given a stamped state nobody migrated (user_version 0).
    manager, docker, record = _agent_with(env, state=0, agent=None)

    def forbidden(*_args: object) -> Mapping[str, int]:
        raise AssertionError("user_version 0 needs no schema probe")

    monkeypatch.setattr(guest_start, "image_version", lambda *_args: (2026, 12, 5))
    monkeypatch.setattr(guest_start, "schema_targets", forbidden)
    monkeypatch.setattr(guest_start, "guest_ready", AsyncMock(return_value=True))
    _ = await manager.start_container(record)
    assert docker.images == [get_settings().MARACLAW_OPENCLAW_IMAGE]


# The lab's two images by tag, each with the id Docker resolves it to.
IMAGE_1205, IMAGE_1206 = "arm64-openclaw:2026.12.5", "arm64-openclaw:2026.12.6"
IDS = {IMAGE_1205: "sha256:" + "5" * 64, IMAGE_1206: "sha256:" + "6" * 64}


def _one_off_images(monkeypatch: pytest.MonkeyPatch, docker) -> list[tuple[str, str]]:
    """Play both one-off probes with what each lab image really printed; what ran, as (image id, role), is returned."""
    outputs = {
        IDS[IMAGE_1205]: ("OpenClaw 2026.12.5 (3b1c5d4)\n", SCHEMA_PROBE_1205),
        IDS[IMAGE_1206]: ("OpenClaw 2026.12.6 (7f2e9a1)\n", SCHEMA_PROBE_1206),
    }
    ran: list[tuple[str, str]] = []

    def run_one_off(_client: object, image: str, _script: str, *, role: str, **_options: object) -> str:
        ran.append((image, role))
        banner, schemas = outputs[image]
        return banner if role == floor.PROBE_ROLE else schemas

    images = SimpleNamespace(
        exists=docker.exists, pull=docker.pull, inspect=lambda reference: SimpleNamespace(id=IDS[reference])
    )
    monkeypatch.setattr(docker, "image", images)
    monkeypatch.setattr(floor, "run_one_off", run_one_off)
    monkeypatch.setattr(preflight, "run_one_off", run_one_off)
    return ran


@pytest.mark.usefixtures("fresh_cache", "fresh_targets")
async def test_state_migrated_by_2026_12_6_is_refused_on_the_2026_12_5_image_though_its_stamp_allows_it(
    env, monkeypatch: pytest.MonkeyPatch
):
    # Given the state a 2026.12.6 gateway migrated to schema 42 (its stamp stayed 2026.12.5) and the 2026.12.5 image.
    manager, docker, record = _agent_with(env, state=42, agent=None)
    record.openclaw_image_id = IMAGE_1205
    ran = _one_off_images(monkeypatch, docker)
    # When Start has to create the guest.
    with pytest.raises(GuestStartPreflightError) as refusal:
        await manager.start_container(record)
    # Then the schema refuses it, with no guest created to exit 78, after the image's two probes.
    assert refusal.value.code == "configuration_failed"
    assert docker.runs == []
    assert ran == [(IDS[IMAGE_1205], floor.PROBE_ROLE), (IDS[IMAGE_1205], preflight.PREFLIGHT_ROLE)]


@pytest.mark.usefixtures("fresh_cache", "fresh_targets")
async def test_the_same_state_starts_on_the_2026_12_6_image(env, monkeypatch: pytest.MonkeyPatch):
    manager, docker, record = _agent_with(env, state=42, agent=45)
    record.openclaw_image_id = IMAGE_1206
    _ = _one_off_images(monkeypatch, docker)
    monkeypatch.setattr(guest_start, "guest_ready", AsyncMock(return_value=True))
    _ = await manager.start_container(record)
    assert docker.images == [IMAGE_1206]


@pytest.mark.usefixtures("fresh_cache", "fresh_targets")
async def test_each_image_id_is_probed_once_across_guest_creations(env, monkeypatch: pytest.MonkeyPatch):
    # Given an agent on schemas 42 and 45 whose guest is created four times, twice on each image.
    manager, docker, record = _agent_with(env, state=42, agent=45)
    ran = _one_off_images(monkeypatch, docker)
    monkeypatch.setattr(guest_start, "guest_ready", AsyncMock(return_value=True))
    outcomes: list[str] = []
    for image in (IMAGE_1206, IMAGE_1206, IMAGE_1205, IMAGE_1205):
        docker.guests.clear()
        record.container_id = None
        record.openclaw_image_id = image
        try:
            _ = await manager.start_container(record)
        except GuestStartPreflightError as refusal:
            outcomes.append(refusal.code)
        else:
            outcomes.append("started")
    # Then the newer image started and the older was refused each time, and each image id ran both probes once.
    assert outcomes == ["started", "started", "configuration_failed", "configuration_failed"]
    assert ran == [
        (IDS[IMAGE_1206], floor.PROBE_ROLE),
        (IDS[IMAGE_1206], preflight.PREFLIGHT_ROLE),
        (IDS[IMAGE_1205], floor.PROBE_ROLE),
        (IDS[IMAGE_1205], preflight.PREFLIGHT_ROLE),
    ]


# OpenClaw 2026.12.7 changes neither the schemas nor the stamp of a state database 2026.12.6 created, but `openclaw config
# set` and the doctor of a login import write `meta.lastTouchedVersion` into openclaw.json, and a gateway of an older image
# then exits 1 (`Refusing to run gateway state preparation ...`): the config's version is a stamp of its own.


def _directory_of_2026_12_6(env, *, config: str | None):
    """The env fixture with no guest and the directory a 2026.12.6 gateway creates: stamp 2026.12.6, schemas 42 and 45.

    ``config`` is the version of the OpenClaw that last wrote its openclaw.json; None is a config nothing stamped, as after a boot.
    """
    manager, docker, record = _agent_with(env, state=None, agent=None)
    agent_dir = manager._agent_dir(record.id)
    write_state_db(agent_dir, "2026.12.6", user_version=42)
    write_agent_db(agent_dir, user_version=45)
    write_config(agent_dir, config)
    return manager, docker, record


@pytest.mark.usefixtures("fresh_cache", "fresh_targets")
async def test_a_guest_is_not_created_from_an_image_older_than_the_config_a_newer_one_wrote(
    env, monkeypatch: pytest.MonkeyPatch
):
    # Given that directory, a config 2026.12.7 wrote since, and the 2026.12.6 image.
    manager, docker, record = _directory_of_2026_12_6(env, config="2026.12.7")
    record.openclaw_image_id = IMAGE_1206
    ran = _one_off_images(monkeypatch, docker)
    monkeypatch.setattr(guest_start, "guest_ready", AsyncMock(return_value=True))
    # When Start has to create the guest.
    with pytest.raises(GuestStartPreflightError) as refusal:
        await manager.start_container(record)
    # Then it is refused as a configuration failure before a container exists to exit 1, though the database stamp and both
    # schemas allow the image, and only the version probe ran.
    assert refusal.value.code == "configuration_failed"
    assert docker.runs == []
    assert ran == [(IDS[IMAGE_1206], floor.PROBE_ROLE)]


async def test_a_config_alone_is_enough_to_refuse_an_older_image(env, monkeypatch: pytest.MonkeyPatch):
    # Given an agent whose only trace of OpenClaw is a config 2026.12.7 wrote (the doctor of its first login import).
    manager, docker, record = _agent_with(env, state=None, agent=None)
    write_config(manager._agent_dir(record.id), "2026.12.7")
    monkeypatch.setattr(guest_start, "image_version", lambda *_args: (2026, 12, 6))
    monkeypatch.setattr(guest_start, "guest_ready", AsyncMock(return_value=True))
    # When Start has to create the guest from an image running 2026.12.6.
    with pytest.raises(GuestStartPreflightError) as refusal:
        await manager.start_container(record)
    # Then it is refused.
    assert refusal.value.code == "configuration_failed"
    assert docker.runs == []


@pytest.mark.usefixtures("fresh_cache", "fresh_targets")
@pytest.mark.parametrize("config", [None, "2026.12.5", "2026.12.6"])
async def test_the_same_directory_starts_on_the_2026_12_6_image_when_no_newer_config_wrote_it(
    env, monkeypatch: pytest.MonkeyPatch, config: str | None
):
    # Given a config that nothing stamped, an older one wrote, or the image's own version wrote.
    manager, docker, record = _directory_of_2026_12_6(env, config=config)
    record.openclaw_image_id = IMAGE_1206
    _ = _one_off_images(monkeypatch, docker)
    monkeypatch.setattr(guest_start, "guest_ready", AsyncMock(return_value=True))
    # When Start creates the guest.
    _ = await manager.start_container(record)
    # Then it ran on the image.
    assert docker.images == [IMAGE_1206]


async def test_the_image_that_wrote_the_config_starts_on_it(env, monkeypatch: pytest.MonkeyPatch):
    # Given the directory whose config 2026.12.7 wrote, and the image running 2026.12.7 (schemas 42 and 45 as well).
    manager, docker, record = _directory_of_2026_12_6(env, config="2026.12.7")
    monkeypatch.setattr(guest_start, "image_version", lambda *_args: (2026, 12, 7))
    monkeypatch.setattr(guest_start, "schema_targets", lambda *_args: {STATE_DB: 42, AGENT_DB: 45})
    monkeypatch.setattr(guest_start, "guest_ready", AsyncMock(return_value=True))
    # When Start creates the guest.
    _ = await manager.start_container(record)
    # Then it ran.
    assert docker.images == [get_settings().MARACLAW_OPENCLAW_IMAGE]
