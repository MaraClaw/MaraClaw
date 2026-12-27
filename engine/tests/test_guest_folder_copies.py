"""A folder a guest moved into its container, leaving a link, comes back before that container is gone."""

import errno
import os
import sys
import tarfile
from collections.abc import Awaitable, Callable
from functools import partial
from io import BytesIO
from itertools import count
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from typing import Any, cast

import pytest
from pywhales import DockerClient

from app.config import get_settings
from app.services import guest_folder_copies
from app.services.docker_capacity import run_docker
from app.services.guest_folder_copies import ContainerFate, put_back_with_container
from app.services.openclaw_update_docker import UpgradeDocker
from app.services.workspace_mirror_local import MARKER
from host_disk_fakes import FLOOR, fake_disk, measured_disk, private_ledger

# Answers as Docker 29 does: it follows the link inside the container, and names the archive after what it leads to.
DOCKER = r"""
import os, sys, tarfile
root, mine, calls, verb, flag, source, out = sys.argv[1:]
with open(calls, "a") as log:
    print(source, file=log)
assert (verb, flag, out) == ("cp", "--follow-link", "-")
path = source.removeprefix("stopped:")
for _ in range(255):
    here = mine + path[23:] if path.startswith("/home/node/custom-state") else root + path
    if not os.path.islink(here):
        break
    path = os.path.normpath(os.path.join(os.path.dirname(path), os.readlink(here)))
else:
    sys.exit(f"Error response from daemon: evalSymlinksInScope: too many links in {path}")
if os.path.basename(path) == "broken":
    sys.stdout.buffer.write(b"half of an archive")
    sys.exit("Error response from daemon: mount of the container failed")
if not os.path.lexists(here):
    sys.exit(f"Error response from daemon: Could not find the file {path} in container stopped")
name = os.path.basename(path)
with tarfile.open(fileobj=sys.stdout.buffer, mode="w|") as archive:
    archive.add(here, arcname=name, filter=lambda item: item if name else item.replace(name="/" + item.name))
"""


@pytest.fixture
def container(tmp_path: Path) -> Path:
    """The file system of the guest's stopped container."""
    folder = tmp_path / "container"
    (folder / "home/node").mkdir(parents=True)
    return folder


@pytest.fixture
def mine(tmp_path: Path) -> Path:
    folder = tmp_path / "agents" / "mine"
    folder.mkdir(parents=True)
    return folder


@pytest.fixture
def client(tmp_path: Path, container: Path, mine: Path, monkeypatch: pytest.MonkeyPatch) -> DockerClient:
    _ = private_ledger(monkeypatch)
    script = tmp_path / "docker.py"
    _ = script.write_text(DOCKER)
    command = [sys.executable, str(script), str(container), str(mine), str(tmp_path / "calls")]
    return cast("DockerClient", SimpleNamespace(docker_cmd=command))


def move_out(container: Path, mine: Path, name: str, content: dict[str, str]) -> Path:
    """What a guest does: the folder lives in its container, and a link to it in the agent's folder."""
    moved = container / "home/node" / f"moved-{name.replace('/', '-')}"
    for file, text in content.items():
        (moved / file).parent.mkdir(parents=True, exist_ok=True)
        _ = (moved / file).write_text(text)
    (mine / name).parent.mkdir(parents=True, exist_ok=True)
    (mine / name).symlink_to(f"/home/node/{moved.name}")
    return moved


def tree(folder: Path) -> dict[str, str]:
    return {
        path.relative_to(folder).as_posix(): path.readlink().as_posix() if path.is_symlink() else path.read_text()
        for path in sorted(folder.rglob("*"))
        if path.is_symlink() or path.is_file()
    }


def names(folder: Path) -> list[str]:
    return sorted(path.name for path in folder.iterdir())


async def test_folders_a_guest_keeps_in_its_container_come_back_with_all_that_is_in_them(
    client: DockerClient, container: Path, mine: Path
):
    _ = move_out(container, mine, "state", {"openclaw.sqlite": "history", "deep/er/note": "kept"})
    agents = move_out(container, mine, "agents", {"other/note": "kept"})
    inner = move_out(container, mine, "workspace", {"report.txt": "mine"})
    _ = (mine / MARKER).write_text("generation")
    # The folder that comes back holds a link of the same kind.
    (agents / "main").symlink_to("/home/node/moved-main")
    (container / "home/node/moved-main/agent").mkdir(parents=True)
    _ = (container / "home/node/moved-main/agent/openclaw-agent.sqlite").write_text("messages")

    await put_back_with_container(client, "stopped", mine)

    assert tree(mine) == {
        MARKER: "generation",
        "agents/main/agent/openclaw-agent.sqlite": "messages",
        "agents/other/note": "kept",
        "state/deep/er/note": "kept",
        "state/openclaw.sqlite": "history",
        "workspace/report.txt": "mine",
    }
    assert tree(inner) == {"report.txt": "mine"}


async def test_a_folder_in_its_place_asks_docker_nothing(client: DockerClient, mine: Path, tmp_path: Path):
    (mine / "state").mkdir()

    await put_back_with_container(client, "stopped", mine)

    assert not (tmp_path / "calls").exists()


@pytest.mark.parametrize("what", ["nothing", "a-file", "itself"])
async def test_a_link_to_no_folder_goes(client: DockerClient, container: Path, mine: Path, what: str):
    if what == "a-file":
        _ = (container / "home/node/a-file").write_text("no folder")
    if what == "itself":
        (container / "home/node/itself").symlink_to("/home/node/itself")
    (mine / "workspace").symlink_to(f"/home/node/{what}")
    _ = (mine / MARKER).write_text("generation")

    await put_back_with_container(client, "stopped", mine)

    assert tree(mine) == {}


@pytest.mark.parametrize(
    "why",
    [
        "docker-fails",
        "too-large",
        "too-many",
        "too-slow",
        "whole-container",
        "no-room",
        "no-room-for-files",
        "no-docker",
    ],
)
async def test_a_folder_that_cannot_be_copied_stays_in_its_container(
    client: DockerClient, container: Path, mine: Path, why: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    _ = move_out(container, mine, "state", {"openclaw.sqlite": "history" * 4096, "more": "of it"})
    _ = move_out(container, mine, "credentials", {"note": "kept"})
    match why:
        case "docker-fails":
            (mine / "state").unlink()
            (mine / "state").symlink_to("/home/node/broken")
        case "too-large":
            monkeypatch.setattr(guest_folder_copies, "_MOST_BYTES", 16384)
        case "too-many":
            monkeypatch.setattr(guest_folder_copies, "_MOST_ENTRIES", 1, raising=False)
        case "too-slow":
            monkeypatch.setattr(guest_folder_copies, "monotonic", partial(next, count(step=1000)), raising=False)
        case "whole-container":
            (mine / "state").unlink()
            (mine / "state").symlink_to("/")
        case "no-room":
            monkeypatch.setattr(get_settings(), "HOST_DISK_HEADROOM_BYTES", 2**62)
        case "no-room-for-files":  # each takes a block of the disk, however little is in it
            _ = fake_disk(monkeypatch, free=FLOOR + 1024**2)
        case _:
            monkeypatch.setattr(client, "docker_cmd", [str(tmp_path / "no-such-cli")])
    link = (mine / "state").readlink()

    await put_back_with_container(client, "stopped", mine)

    assert (mine / "state").readlink() == link
    assert (mine / "credentials").is_symlink() is (why in ("too-slow", "no-room", "no-room-for-files", "no-docker"))
    assert names(mine) == ["credentials", "state"]
    assert names(mine.parent) == ["mine"]


async def test_a_copy_that_takes_too_long_is_given_up(
    client: DockerClient, mine: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    script = tmp_path / "hangs.py"
    _ = script.write_text("import signal\nsignal.pause()\n")
    monkeypatch.setattr(client, "docker_cmd", [sys.executable, str(script)])
    monkeypatch.setattr(guest_folder_copies, "_COPY_SECONDS", 0.2)
    (mine / "state").symlink_to("/home/node/elsewhere")

    await put_back_with_container(client, "stopped", mine)

    assert (mine / "state").is_symlink()


async def test_a_slow_copy_leaves_the_unpacking_its_own_time(
    client: DockerClient, container: Path, mine: Path, monkeypatch: pytest.MonkeyPatch
):
    """A folder that is too slow is lost with a container that goes next, so an honest one must get through."""
    _ = move_out(container, mine, "state", {"note": "kept"})
    copy_out, now = guest_folder_copies._copy_out, [0.0]

    def slow(*given: Any) -> bool:
        there = copy_out(*given)
        now[0] = guest_folder_copies._COPY_SECONDS
        return there

    monkeypatch.setattr(guest_folder_copies, "_copy_out", slow)
    monkeypatch.setattr(guest_folder_copies, "monotonic", lambda: now[0])

    await put_back_with_container(client, "stopped", mine)

    assert tree(mine) == {"state/note": "kept"}


async def test_the_links_take_no_room_for_the_files_a_second_time(
    client: DockerClient, container: Path, mine: Path, monkeypatch: pytest.MonkeyPatch
):
    size = 4 * 1024**2
    moved = move_out(container, mine, "state", {"a": "x" * size, "b": "y"})
    (moved / "link").symlink_to("a")
    monkeypatch.setattr(guest_folder_copies, "_STEP", 1)
    # The archive has no name, so this disk does not show it.
    _ = measured_disk(monkeypatch, root=mine.parent, capacity=FLOOR + size + 64 * 1024)

    await put_back_with_container(client, "stopped", mine, fate=ContainerFate.REMOVED)

    assert tree(mine) == {"state/a": "x" * size, "state/b": "y", "state/link": "a"}


async def upgrade(client: DockerClient, mine: Path) -> None:
    _ = await run_docker(UpgradeDocker(client).bring_back, "stopped", mine, PurePosixPath("state"))


@pytest.mark.parametrize(
    "caller", [partial(put_back_with_container, container="stopped", fate=ContainerFate.REMOVED), upgrade]
)
async def test_a_full_disk_is_raised_while_the_container_is_still_there(
    client: DockerClient,
    container: Path,
    mine: Path,
    monkeypatch: pytest.MonkeyPatch,
    caller: Callable[..., Awaitable[None]],
):
    """It would be gone next, with the only copy of the folder. The start or upgrade can wait for room instead."""
    moved = move_out(container, mine, "state", {"openclaw.sqlite": "history"})
    _ = fake_disk(monkeypatch, free=FLOOR + 10)

    with pytest.raises(OSError) as full:
        await caller(client, agent_dir=mine) if caller is not upgrade else await caller(client, mine)

    assert full.value.errno == errno.ENOSPC
    assert (mine / "state").is_symlink()
    assert names(moved) == ["openclaw.sqlite"]
    assert names(mine) == ["state"]


async def test_what_comes_back_opens_no_file_of_the_engine(
    client: DockerClient, container: Path, mine: Path, tmp_path: Path
):
    """Links stay links, also one that has a second name, and no name or right in the container reaches further here."""
    secret = tmp_path / "engine.env"
    _ = secret.write_text("the engine's")
    moved = move_out(container, mine, "state", {"plain": "mine", "locked/inner": "mine"})
    (moved / "leads-out").symlink_to(secret)
    os.link(moved / "leads-out", moved / "leads-out-too", follow_symlinks=False)
    os.link(moved / "plain", moved / "plain-too")
    os.mkfifo(moved / "pipe")
    (moved / "plain").chmod(0o4000 | 0o444)
    (moved / "locked").chmod(0o500)
    links = secret.stat().st_nlink

    await put_back_with_container(client, "stopped", mine)

    back = mine / "state"
    assert tree(back) == {
        "leads-out": str(secret),
        "leads-out-too": str(secret),
        "locked/inner": "mine",
        "plain": "mine",
        "plain-too": "mine",
    }
    assert secret.stat().st_nlink == links
    assert not (back / "pipe").exists()
    assert (back / "plain").stat().st_mode & 0o7777 == 0o644
    _ = (back / "locked/new").write_text("the engine can write here")


def packed(*members: tuple[str, bytes, str]) -> bytes:
    """An archive as ``docker cp`` sends it, of members that no folder can hold together."""
    file = BytesIO()
    with tarfile.open(fileobj=file, mode="w") as archive:
        for name, kind, value in members:
            member = tarfile.TarInfo(name)
            member.type, member.mode = kind, 0o755
            if kind == tarfile.REGTYPE:
                member.size = len(value)
            else:
                member.linkname = value
            archive.addfile(member, BytesIO(value.encode()))
    return file.getvalue()


@pytest.mark.parametrize(
    "members",
    [
        [("s/d", tarfile.SYMTYPE, "{outside}"), ("s/d/planted", tarfile.REGTYPE, "guest")],
        [("s/d", tarfile.SYMTYPE, "{outside}"), ("s/d/planted", tarfile.DIRTYPE, "")],
        [("s/d", tarfile.SYMTYPE, "{outside}"), ("s/d/planted", tarfile.SYMTYPE, "/")],
        [("s/d", tarfile.SYMTYPE, "{outside}"), ("s/d", tarfile.DIRTYPE, "")],
        [("s/f", tarfile.SYMTYPE, "{outside}/theirs"), ("s/f", tarfile.REGTYPE, "guest")],
        [("s/f", tarfile.SYMTYPE, "{outside}/theirs"), ("s/g", tarfile.LNKTYPE, "s/f"), ("s/g", tarfile.REGTYPE, "x")],
        [("s/../../planted", tarfile.REGTYPE, "guest")],
        [("other/planted", tarfile.REGTYPE, "guest")],
        [("s/g", tarfile.LNKTYPE, "never/sent")],
    ],
)
async def test_an_archive_that_no_folder_makes_reaches_nothing_outside(
    client: DockerClient,
    mine: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    members: list[tuple[str, bytes, str]],
):
    """A name can come up twice where the disk of the host takes ``D`` and ``d`` for one, as that of a Mac does."""
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o500)
    _ = (tmp_path / "theirs").write_text("theirs")
    outside.chmod(0o700)
    _ = (outside / "theirs").write_text("theirs")
    outside.chmod(0o500)
    archive = tmp_path / "archive.tar"
    links = [(name, kind, value.format(outside=outside)) for name, kind, value in members]
    _ = archive.write_bytes(packed(("s", tarfile.DIRTYPE, ""), *links))
    (mine / "state").symlink_to("/home/node/state")
    sends = "import pathlib, sys; sys.stdout.buffer.write(pathlib.Path(sys.argv[1]).read_bytes())"
    monkeypatch.setattr(client, "docker_cmd", [sys.executable, "-c", sends, str(archive)])

    try:
        await put_back_with_container(client, "stopped", mine)

        assert outside.stat().st_mode & 0o777 == 0o500
        assert tree(outside) == {"theirs": "theirs"}
        assert names(mine.parent) == ["mine"]
    finally:
        outside.chmod(0o700)


async def test_a_docker_slot_is_free_again_between_two_folders(
    client: DockerClient, container: Path, mine: Path, monkeypatch: pytest.MonkeyPatch
):
    """One guest can link every folder out, and each may take minutes that other guests would wait for."""
    for name in ("state", "agents", "credentials"):
        _ = move_out(container, mine, name, {"note": name})
    calls = count()

    async def counted(*args: Any) -> Any:
        _ = next(calls)
        return await run_docker(*args)

    monkeypatch.setattr(guest_folder_copies, "run_docker", counted)

    await put_back_with_container(client, "stopped", mine)

    assert tree(mine) == {"agents/note": "agents", "credentials/note": "credentials", "state/note": "state"}
    assert next(calls) == 3
