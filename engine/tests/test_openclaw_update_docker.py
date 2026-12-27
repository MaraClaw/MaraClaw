"""Immutable upgrade image capture from local images or freshly pulled registry manifests."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast, override

import pytest
from pywhales import DockerClient, Image
from pywhales.exceptions import DockerException, NoSuchImage

from app.config import get_settings
from app.services import openclaw_update_executor as executor_module
from app.services.docker_capacity import DockerPriority
from app.services.guest_image import image_repository
from app.services.openclaw_update_docker import UpgradeDocker
from app.services.openclaw_update_executor import UpgradeExecutor
from app.services.openclaw_update_preflight import STATE, Staged
from docker_lane_fakes import BusyLane
from openclaw_update_fakes import printed
from state_snapshot_fakes import ScriptedDocker

DIGEST = "sha256:" + "a" * 64
PULLED_ID = "sha256:" + "1" * 64
RETARGETED_ID = "sha256:" + "2" * 64


class _KnownImage(Image):
    """An SDK image handle whose id is fixed instead of lazily inspected from the daemon."""

    def __init__(self, client: DockerClient, image_id: str) -> None:
        super().__init__(client.client_config, image_id, is_immutable_id=True)
        self._known_id: str = image_id

    @property
    @override
    def id(self) -> str:
        return self._known_id


@dataclass(slots=True)
class _Daemon:
    """What the real SDK client was asked to do; ``pull_lines`` is the daemon's pull log."""

    pull_lines: list[str]
    pulled: list[str] = field(default_factory=list[str])
    inspected: list[str] = field(default_factory=list[str])


def _docker(monkeypatch: pytest.MonkeyPatch, *pull_lines: str, cached: bool = True) -> tuple[UpgradeDocker, _Daemon]:
    """A real ``DockerClient`` whose pull and inspect are replaced by a daemon that retargeted the tag.

    Only a ``repo@digest`` reference still names the pulled image; the bare tag resolves elsewhere.
    ``cached=False`` models an image that does not exist locally until it has been pulled.
    """
    client = DockerClient()
    daemon = _Daemon(list(pull_lines))

    def pull(reference: str, *, stream_logs: bool, timeout: float) -> Iterator[tuple[str, bytes]]:
        assert stream_logs
        assert timeout == get_settings().OPENCLAW_GUEST_IMAGE_PULL_TIMEOUT_SECONDS
        daemon.pulled.append(reference)
        yield from ((reference, line.encode()) for line in daemon.pull_lines)

    def inspect(reference: str) -> Image:
        daemon.inspected.append(reference)
        if not cached and not daemon.pulled:
            raise NoSuchImage(["docker", "image", "inspect", reference], 1, stderr=b"No such image")
        return _KnownImage(client, PULLED_ID if "@" in reference else RETARGETED_ID)

    monkeypatch.setattr(client.image, "pull", pull)
    monkeypatch.setattr(client.image, "inspect", inspect)
    return UpgradeDocker(client), daemon


def _executor(monkeypatch: pytest.MonkeyPatch, docker: UpgradeDocker) -> tuple[UpgradeExecutor, BusyLane]:
    """The executor's own resolution of the configured image over the real adapter, with its lane admissions recorded."""
    lane = BusyLane(monkeypatch, executor_module)
    return UpgradeExecutor(cast("Any", None), docker, cast("Any", None)), lane


@pytest.mark.parametrize("reference", ["openclaw:2026.12.3", "openclaw"])
async def test_local_image_is_one_inspection_admission_without_a_pull(
    monkeypatch: pytest.MonkeyPatch, reference: str
) -> None:
    # Given a cached local image distinct from the registry's image.
    docker, daemon = _docker(monkeypatch, f"Digest: {DIGEST}")
    executor, lane = _executor(monkeypatch, docker)
    # When an upgrade resolves the local reference.
    image_id = await executor._target_image(reference)
    # Then one local inspection, admitted on its own, supplies the immutable id; no pull is launched or admitted.
    assert image_id == RETARGETED_ID
    assert lane.admitted == [("image_id", DockerPriority.BACKGROUND)]
    assert daemon.inspected == [reference]
    assert daemon.pulled == []


@pytest.mark.parametrize("reference", ["openclaw:2026.12.3", "openclaw"])
async def test_missing_local_image_requires_build_without_pulling(
    monkeypatch: pytest.MonkeyPatch, reference: str
) -> None:
    # Given a local target absent from the worker's Docker daemon.
    docker, daemon = _docker(monkeypatch, f"Digest: {DIGEST}", cached=False)
    executor, lane = _executor(monkeypatch, docker)
    # When an upgrade resolves the missing reference.
    with pytest.raises(OSError, match=r"build-openclaw-local-dockerfile\.sh") as raised:
        _ = await executor._target_image(reference)
    # Then the error identifies the target and its cause; no registry pull is attempted.
    assert reference in str(raised.value)
    assert isinstance(raised.value.__cause__, NoSuchImage)
    assert lane.admitted == [("image_id", DockerPriority.BACKGROUND)]
    assert daemon.inspected == [reference]
    assert daemon.pulled == []


@pytest.mark.parametrize("reference", ["ns/openclaw:1", "ns/openclaw", "registry.example:5000/ns/openclaw:1"])
async def test_cached_registry_image_is_still_pulled_and_its_pin_inspected_in_a_second_admission(
    monkeypatch: pytest.MonkeyPatch, reference: str
) -> None:
    # Given a cached namespaced image whose tag differs from the registry manifest.
    docker, daemon = _docker(monkeypatch, f"Digest: {DIGEST}")
    executor, lane = _executor(monkeypatch, docker)
    # When an upgrade resolves the registry reference.
    image_id = await executor._target_image(reference)
    # Then it uses the freshly pulled manifest rather than the cached mutable tag, one CLI call per admission.
    assert image_id == PULLED_ID
    assert lane.admitted == [("pull", DockerPriority.BACKGROUND), ("image_id", DockerPriority.BACKGROUND)]
    assert daemon.pulled == [reference]
    assert daemon.inspected == [f"{image_repository(reference)}@{DIGEST}"]


@pytest.mark.parametrize("reference", ["ns/openclaw:1", "registry.example:5000/ns/openclaw:1"])
async def test_registry_pull_failure_does_not_use_cached_image(monkeypatch: pytest.MonkeyPatch, reference: str) -> None:
    # Given a cached registry image and a failing registry pull.
    docker, daemon = _docker(monkeypatch)
    executor, lane = _executor(monkeypatch, docker)
    failure = DockerException(["docker", "pull", reference], 1, stderr=b"pull access denied")

    def pull(reference: str, *, stream_logs: bool, timeout: float) -> Iterator[tuple[str, bytes]]:
        assert stream_logs
        assert timeout == get_settings().OPENCLAW_GUEST_IMAGE_PULL_TIMEOUT_SECONDS
        daemon.pulled.append(reference)
        raise failure

    monkeypatch.setattr(docker.client.image, "pull", pull)
    # When an upgrade attempts the required fresh pull.
    with pytest.raises(DockerException) as raised:
        _ = await executor._target_image(reference)
    # Then the registry failure propagates without a second admission or a cached fallback.
    assert raised.value is failure
    assert lane.admitted == [("pull", DockerPriority.BACKGROUND)]
    assert daemon.pulled == [reference]
    assert daemon.inspected == []


async def test_a_pinned_registry_image_missing_after_the_pull_is_not_blamed_on_the_local_build(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given the pin's inspection finds no image although the pull succeeded.
    docker, daemon = _docker(monkeypatch, f"Digest: {DIGEST}")
    executor, _lane = _executor(monkeypatch, docker)
    missing = NoSuchImage(["docker", "image", "inspect", "ns/openclaw"], 1, stderr=b"No such image")

    def inspect(reference: str) -> Image:
        daemon.inspected.append(reference)
        raise missing

    monkeypatch.setattr(docker.client.image, "inspect", inspect)
    # When the upgrade resolves the registry reference.
    with pytest.raises(NoSuchImage) as raised:
        _ = await executor._target_image("ns/openclaw:1")
    # Then the daemon's own error propagates, not the local-image build instruction.
    assert raised.value is missing


async def test_the_pulled_digests_image_is_inspected_even_if_the_tag_moved(
    monkeypatch: pytest.MonkeyPatch,
):
    docker, daemon = _docker(
        monkeypatch, "1.2.3: Pulling from ns/openclaw", f"Digest: {DIGEST}", "Status: Downloaded newer image"
    )
    executor, _lane = _executor(monkeypatch, docker)
    assert await executor._target_image("registry.example:5000/ns/openclaw:1.2.3") == PULLED_ID
    assert daemon.inspected == [f"registry.example:5000/ns/openclaw@{DIGEST}"]


async def test_pull_without_a_reported_digest_fails_instead_of_trusting_the_tag(monkeypatch: pytest.MonkeyPatch):
    docker, daemon = _docker(monkeypatch, "Status: Image is up to date")
    executor, lane = _executor(monkeypatch, docker)
    with pytest.raises(OSError, match="no digest"):
        _ = await executor._target_image("ns/openclaw:1")
    assert lane.admitted == [("pull", DockerPriority.BACKGROUND)]
    assert daemon.inspected == []


@pytest.mark.parametrize("reference", [f"ns/openclaw@{DIGEST}", f"openclaw@{DIGEST}"])
async def test_digest_pinned_reference_is_pulled_before_it_is_inspected(
    monkeypatch: pytest.MonkeyPatch, reference: str
) -> None:
    # Given a digest-pinned image that is not cached locally: inspect only succeeds after a pull.
    docker, daemon = _docker(monkeypatch, f"Digest: {DIGEST}", cached=False)
    executor, lane = _executor(monkeypatch, docker)
    # When an upgrade resolves either a bare or namespaced digest pin.
    image_id = await executor._target_image(reference)
    # Then it pulls in one admission, then inspects the exact pinned manifest in another.
    assert image_id == PULLED_ID
    assert lane.admitted == [("pull", DockerPriority.BACKGROUND), ("image_id", DockerPriority.BACKGROUND)]
    assert daemon.pulled == [reference]
    assert daemon.inspected == [reference]


@pytest.mark.parametrize(
    ("reference", "repository"),
    [
        ("openclaw:2026.10.5", "openclaw"),
        ("ns/openclaw", "ns/openclaw"),
        ("registry.example:5000/ns/openclaw", "registry.example:5000/ns/openclaw"),
        ("registry.example:5000/ns/openclaw:tag", "registry.example:5000/ns/openclaw"),
    ],
)
def test_repository_strips_only_the_tag(reference: str, repository: str):
    assert image_repository(reference) == repository


@pytest.mark.parametrize("owner", ["deadbeef-0000-4000-8000-000000000001", None])
def test_inspect_carries_the_full_owner_label_and_the_environment(
    monkeypatch: pytest.MonkeyPatch, owner: str | None
) -> None:
    # Given the SDK's inspected container metadata, with or without an owner label.
    client = DockerClient()
    labels = {"maraclaw.agent_id": owner} if owner is not None else None
    container = SimpleNamespace(
        id="guest-id", name="legacy-name", image=PULLED_ID, config=SimpleNamespace(labels=labels, env=["KEY=secret"])
    )
    monkeypatch.setattr(client.container, "inspect", lambda _ref: container)
    # When the adapter captures rollback metadata.
    info = UpgradeDocker(client).inspect("guest-id")
    # Then the executor receives the complete label rather than inferring ownership from its name.
    assert info is not None
    assert info.agent_id == owner
    # And the environment, for the secrets only the container may still hold, which no log of the metadata shows.
    assert info.env == ("KEY=secret",)
    assert "secret" not in repr(info)


def test_preflight_is_one_confined_one_off_container_of_the_target_image(tmp_path: Path) -> None:
    # Given the consolidated copy of a state database, and a target image that prints what its preflight prints.
    staged = Staged(tmp_path, (STATE,))
    daemon = ScriptedDocker(lambda _mounts: printed("exact", STATE))
    # When the adapter runs the target image's preflight over it.
    output = UpgradeDocker(cast("DockerClient", daemon)).preflight("sha256:target", uuid.uuid4(), staged)
    # Then one container of that image read the directory and nothing else, and its output is what comes back.
    (run,) = daemon.runs
    assert (run.image, run.mounts, output) == ("sha256:target", {"/pf": tmp_path}, printed("exact", STATE))
    assert (run.options["read_only"], run.options["cap_drop"]) == (True, ["ALL"])
