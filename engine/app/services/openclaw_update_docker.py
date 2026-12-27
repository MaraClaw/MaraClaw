"""Blocking Docker operations used by the OpenClaw upgrade executor.

Every method blocks and is one Docker CLI call, except ``openclaw_version``: an inspection and, once per image id, a
one-off container, and ``preflight``: a one-off container. The executor admits each through
``docker_capacity.run_docker`` at background priority, so a call holds one slot of the Docker lane for its own duration
and never borrows anyio's default worker threads.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence
from contextlib import closing, suppress
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from uuid import UUID

from pywhales import DockerClient
from pywhales.exceptions import NoSuchContainer, NoSuchImage

from app.config import get_settings
from app.services.agent_resource_pressure_docker import GuestInspection, inspect_guests
from app.services.guest_folder_copies import ContainerFate, bring_back_folder
from app.services.guest_identity import AGENT_LABEL, GUEST_STOP_TIMEOUT_SECONDS
from app.services.guest_image import image_repository, is_local_reference
from app.services.guest_probe import probe_guest
from app.services.openclaw_update_floor import Version, image_version
from app.services.openclaw_update_preflight import Staged, run_preflight


@dataclass(frozen=True, slots=True)
class ContainerInfo:
    id: str
    name: str
    image_id: str
    agent_id: str | None
    env: tuple[str, ...] = field(default=(), repr=False)  # it holds the guest's secrets


_DIGEST_LINE = re.compile(r"^Digest: (sha256:[0-9a-f]{64})$")


def _is_iterator(value: object) -> bool:
    return isinstance(value, Iterator)


class UpgradeDocker:
    def __init__(self, client: DockerClient) -> None:
        self.client: DockerClient = client

    def pull(self, reference: str) -> str:
        """Freshly pull a registry reference; return the reference that names what was pulled.

        The SDK's returned ``Image`` is a lazy handle on the tag, so inspecting it (or the tag)
        after the pull can see a concurrently retargeted tag. The ``Digest:`` line the daemon
        prints names the pulled manifest; ``repo@digest`` cannot be retargeted, so that is what
        ``image_id`` must inspect next. A digest-pinned configuration is pulled too (it may not be
        cached locally) and is returned as is. Only the pull is launched here.
        """
        stream = self.client.image.pull(
            reference, stream_logs=True, timeout=get_settings().OPENCLAW_GUEST_IMAGE_PULL_TIMEOUT_SECONDS
        )
        if not _is_iterator(stream):
            raise OSError(f"docker pull of {reference} did not stream its log")
        digest: str | None = None
        with closing(stream):
            for _source, line in stream:
                matched = _DIGEST_LINE.match(line.decode(errors="replace").strip())
                if matched is not None:
                    digest = str(matched.group(1))
        if "@" in reference:
            return reference
        if digest is None:
            raise OSError(f"docker pull of {reference} reported no digest")
        return f"{image_repository(reference)}@{digest}"

    def image_id(self, reference: str) -> str:
        """One inspection: the immutable id of a local reference, or of the pin ``pull`` returned."""
        try:
            return self.client.image.inspect(reference).id
        except NoSuchImage as exc:
            if not is_local_reference(reference):
                raise
            raise OSError(
                f"Local OpenClaw image {reference} is missing; build it with the guest image project's "
                "build-openclaw-local-dockerfile.sh "
                "on the worker's Docker daemon before retrying the upgrade"
            ) from exc

    def inspect(self, reference: str) -> ContainerInfo | None:
        try:
            container = self.client.container.inspect(reference)
        except NoSuchContainer:
            return None
        name = container.name
        image = container.image
        config = container.config
        if name is None or image is None:
            raise OSError("Guest inspection is missing rollback metadata")
        return ContainerInfo(
            id=container.id,
            name=name,
            image_id=image,
            agent_id=(config.labels or {}).get(AGENT_LABEL) if config is not None else None,
            env=tuple(config.env or ()) if config is not None else (),
        )

    def openclaw_version(self, image: str, agent_id: UUID) -> Version:
        """The OpenClaw version the image runs; a one-off container, once per image id."""
        return image_version(self.client, image, agent_id)

    def preflight(self, image: str, agent_id: UUID, staged: Staged) -> str:
        """Both database preflights of the target image over the consolidated copies: one confined one-off container."""
        return run_preflight(self.client, image, agent_id, staged)

    def run_state(self, reference: str, timeout: float) -> GuestInspection | None:
        """One read of the container's run state; `None` when Docker could not answer.

        The exit code of a crash-looping guest is only visible while Docker waits to restart it (state `restarting`):
        it reads 0 again once the next start is running.
        """
        inspected = inspect_guests(self.client, [reference], timeout)
        return None if inspected is None else inspected.get(reference)

    def image_exists(self, image_id: str) -> bool:
        try:
            _ = self.client.image.inspect(image_id)
        except NoSuchImage:
            return False
        return True

    def stop(self, reference: str) -> None:
        self.client.container.stop(reference, time=GUEST_STOP_TIMEOUT_SECONDS)

    def start(self, reference: str) -> None:
        _ = self.client.container.start(reference)

    def bring_back(self, reference: str, agent_dir: Path, path: PurePosixPath) -> Sequence[PurePosixPath]:
        return bring_back_folder(self.client, reference, agent_dir, path, fate=ContainerFate.PARKED)

    def set_restart(self, reference: str, policy: str) -> None:
        self.client.container.update(reference, restart=policy)

    def rename(self, reference: str, name: str) -> None:
        self.client.container.rename(reference, name)

    def remove(self, reference: str) -> None:
        """Force-remove; an already-missing container is the desired end state."""
        with suppress(NoSuchContainer):
            # ty misbinds ContainerCLI.remove through DockerClient.container; call the descriptor explicitly.
            type(self.client.container).remove(self.client.container, [reference], force=True)

    def ready(self, reference: str, timeout: float) -> bool:
        """One in-guest ``/readyz`` probe; Docker liveness and engine-side HTTP prove nothing here."""
        return probe_guest(self.client, reference, timeout)
