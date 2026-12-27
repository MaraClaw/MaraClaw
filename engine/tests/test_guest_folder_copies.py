"""A folder a guest moved into its container, leaving a link, comes back before that container is gone."""

import asyncio
import errno
import os
import re
import resource
import select
import shutil
import sys
import tarfile
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator, Iterator
from contextlib import contextmanager, nullcontext
from functools import partial
from io import BytesIO
from itertools import chain, count, repeat
from pathlib import Path, PurePosixPath
from threading import Event, Thread
from types import SimpleNamespace
from typing import Any, cast

import pytest
from pywhales import DockerClient

from app.config import get_settings
from app.services import guest_folder_copies, guest_folders
from app.services.docker_capacity import run_docker
from app.services.guest_environment import AGENT_DB, STATE_DB
from app.services.guest_folder_copies import ContainerFate, bring_back_folders, put_back_with_container
from app.services.guest_folders import put_back_guest_folders
from app.services.openclaw_update_docker import UpgradeDocker
from app.services.storage_runtime.local_contained import MAX_DEPTH
from app.services.workspace_mirror_local import MARKER
from host_disk_fakes import FLOOR, fake_disk, measured_disk, private_ledger

# Answers as Docker 29 does: the kernel follows the links on the way, and no more than 40 of them. One at the end of the
# path is copied as it is, but Docker looks where it leads, in no more than 255 steps. It leaves out what has a path of
# PATH_MAX bytes or more from the one it was asked for, which is lower here, as is that of a Mac.
DOCKER = r"""
import contextlib, os, sys, tarfile
PATH_MAX = 700
root, mine, calls, verb, source, out = sys.argv[1:]
with open(calls, "a") as log:
    print(source, file=log)
assert (verb, out) == ("cp", "-")
asked = source.partition(":")[2]
def host(path):
    return mine + path[23:] if path.startswith("/home/node/custom-state") else root + path
def walk(steps=0):
    path, ahead, links, taken = "/", asked.split("/")[::-1], 0, 0
    while ahead:
        step, taken = os.path.normpath(os.path.join(path, ahead.pop())), taken + 1
        if steps and taken > steps:
            sys.exit(f"Error response from daemon: evalSymlinksInScope: too many links in {asked}")
        if not os.path.islink(host(step)) or not (ahead or steps):
            path = step
            continue
        links += 1
        if not steps and links > 40:
            sys.exit(f"Error response from daemon: lstat {asked}: too many levels of symbolic links")
        link = os.readlink(host(step))
        ahead += link.split("/")[::-1]
        path = "/" if link.startswith("/") else path
    return path
path = walk()
name = "." if asked.endswith("/.") else os.path.basename(path)
if "broken" in (name, os.path.basename(path)):
    sys.stdout.buffer.write(b"half of an archive")
    sys.exit("Error response from daemon: mount of the container failed")
try:
    if os.path.islink(host(path)):
        with contextlib.suppress(FileNotFoundError):
            os.lstat(host(walk(255)))
    os.lstat(host(path) + "/." * (name == "."))
except FileNotFoundError:
    sys.exit(f"Error response from daemon: Could not find the file {asked} in container stopped")
except OSError as exc:
    sys.exit(f"Error response from daemon: lstat {asked}: {exc.strerror.lower()}")
def pack(item):
    if len(os.fsencode(asked.removesuffix("/.") + item.name[len(name):])) >= PATH_MAX:
        return None
    own = 0 if path == "/" and item.name == "./.dockerenv" else item.uid
    return item.replace(mtime=int(item.mtime), uid=own, deep=False)
with tarfile.open(fileobj=sys.stdout.buffer, mode="w|") as archive:
    archive.add(host(path), arcname=name, filter=pack)
"""
# Docker, but for what ends so it sends the archive in a file, which can be empty. When there is a FIFO it says there that
# it hangs then, as its daemon does over a folder of sockets, and hangs from then on, whatever it is asked: the daemon
# goes on with that folder after its CLI was killed, and has the container locked.
INSTEAD = r"""
import os, pathlib, signal, sys
archive, ending, hangs, *docker = sys.argv[1:]
locked = pathlib.Path(archive + ".locked")
if not locked.exists():
    if not docker[-2].endswith(ending):
        os.execv(docker[0], docker)
    sys.stdout.buffer.write(pathlib.Path(archive).read_bytes())
    sys.stdout.buffer.flush()
if hangs:
    locked.touch()
    with open(hangs, "w") as fifo:
        fifo.write(".")
    signal.pause()
"""


@pytest.fixture
def container(tmp_path: Path) -> Path:
    """The file system of the guest's stopped container."""
    folder = tmp_path / "container"
    (folder / "home/node").mkdir(parents=True)
    (folder / ".dockerenv").touch()
    return folder


@pytest.fixture
def mine(tmp_path: Path) -> Path:
    folder = tmp_path / "agents" / "mine"
    folder.mkdir(parents=True)
    return folder


def docker_cli(tmp_path: Path, container: Path, mine: Path) -> list[str]:
    """The command of a Docker that has one container, ``stopped``, with the files in ``container``."""
    script = tmp_path / "docker.py"
    _ = script.write_text(DOCKER)
    return [sys.executable, str(script), str(container), str(mine), str(tmp_path / "calls")]


@pytest.fixture
def client(tmp_path: Path, container: Path, mine: Path, monkeypatch: pytest.MonkeyPatch) -> DockerClient:
    _ = private_ledger(monkeypatch)
    return cast("DockerClient", SimpleNamespace(docker_cmd=docker_cli(tmp_path, container, mine)))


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

    def slow(*given: Any) -> bytes:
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
        [("./d", tarfile.SYMTYPE, "{outside}"), ("./d/planted", tarfile.REGTYPE, "guest")],
        [("./d", tarfile.SYMTYPE, "{outside}"), ("./d/planted", tarfile.DIRTYPE, "")],
        [("./d", tarfile.SYMTYPE, "{outside}"), ("./d/planted", tarfile.SYMTYPE, "/")],
        [("./d", tarfile.SYMTYPE, "{outside}"), ("./d", tarfile.DIRTYPE, "")],
        [("./f", tarfile.SYMTYPE, "{outside}/theirs"), ("./f", tarfile.REGTYPE, "guest")],
        [("./f", tarfile.SYMTYPE, "{outside}/theirs"), ("./g", tarfile.LNKTYPE, "./f"), ("./g", tarfile.REGTYPE, "x")],
        [("./../../planted", tarfile.REGTYPE, "guest")],
        [("/{outside}/planted", tarfile.REGTYPE, "guest")],
        [("./g", tarfile.LNKTYPE, "./never/sent")],
    ],
)
@pytest.mark.parametrize("fate", [ContainerFate.RESUMED, ContainerFate.REMOVED])
async def test_an_archive_that_no_folder_makes_reaches_nothing_outside(
    client: DockerClient,
    mine: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    members: list[tuple[str, bytes, str]],
    fate: ContainerFate,
):
    """A name can come up twice where the disk of the host takes ``D`` and ``d`` for one, as that of a Mac does."""
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o500)
    _ = (tmp_path / "theirs").write_text("theirs")
    outside.chmod(0o700)
    _ = (outside / "theirs").write_text("theirs")
    outside.chmod(0o500)
    archive = tmp_path / "archive.tar"
    links = [(name.format(outside=outside), kind, value.format(outside=outside)) for name, kind, value in members]
    _ = archive.write_bytes(packed((".", tarfile.DIRTYPE, ""), *links))
    (mine / "state").symlink_to("/home/node/state")
    sends = "import pathlib, sys; sys.stdout.buffer.write(pathlib.Path(sys.argv[1]).read_bytes())"
    monkeypatch.setattr(client, "docker_cmd", [sys.executable, "-c", sends, str(archive)])

    try:
        await put_back_with_container(client, "stopped", mine, fate=fate)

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


MOST = 128 * 1024
# What is sorted after ``big`` does not come any more once that file is too much.
CROWDED = {
    "a-note": "kept",
    "big": "x" * 2 * MOST,
    "openclaw.sqlite": "history",
    "openclaw.sqlite-wal": "newest",
    "z-note": "too late",
}


def crowd(container: Path, mine: Path) -> Path:
    moved = move_out(container, mine, "state", CROWDED)
    (moved / "a-link").symlink_to("a-note")
    return moved


class UntilItHangs:
    """In place of the timer of a copy: the time is up once `INSTEAD` says over a FIFO that it hangs, and not before."""

    def __init__(self, fifo: Path, give_up: Callable[[], None]) -> None:
        self.hangs, (self.over, self.done), self.give_up = os.open(fifo, os.O_RDWR), os.pipe(), give_up
        self.thread = Thread(target=self.wait)
        self.start = self.thread.start

    def wait(self) -> None:
        if self.hangs in select.select([self.hangs, self.over], [], [])[0]:
            self.give_up()

    def cancel(self) -> None:
        _ = os.write(self.done, b".")
        self.thread.join()
        for end in (self.hangs, self.over, self.done):
            os.close(end)


def send_instead(
    client: DockerClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    archive: bytes,
    ending: str = "/.",
    *,
    hangs: bool = False,
) -> None:
    """Have Docker send ``archive`` for what ends so, which is any folder, and all else as it is in the container."""
    (script := tmp_path / "instead.py").write_text(INSTEAD)
    (file := tmp_path / "archive.tar").write_bytes(archive)
    fifo = tmp_path / "hangs"
    if hangs:
        os.mkfifo(fifo)
        monkeypatch.setattr(guest_folder_copies, "Timer", lambda _, give_up: UntilItHangs(fifo, give_up))
    prefix = [sys.executable, str(script), str(file), ending, str(fifo) if hangs else ""]
    monkeypatch.setattr(client, "docker_cmd", [*prefix, *(str(part) for part in client.docker_cmd)])


# Each ends the copy of `crowd` at its file ``big``.
SPOILS = (
    "bytes",
    "entries",
    "unpacking-time",
    "copying-time",
    "ends-in-a-file",
    "ends-in-a-header",
    "ends-between-files",
    "leads-out",
    "bad-header",
)


def spoil(why: str, client: DockerClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    match why:
        case "bytes":
            monkeypatch.setattr(guest_folder_copies, "_MOST_BYTES", MOST)
        case "entries":
            monkeypatch.setattr(guest_folder_copies, "_MOST_ENTRIES", 2)
        case "unpacking-time":
            now = chain([0.0] * 4, repeat(1e9))
            monkeypatch.setattr(guest_folder_copies, "monotonic", lambda: next(now))
        case _:
            spoil_archive(why, client, tmp_path, monkeypatch)


def spoil_archive(why: str, client: DockerClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    file = BytesIO()
    with tarfile.open(fileobj=file, mode="w") as archive:
        archive.add(tmp_path / "container/home/node/moved-state", ".")
    sent = file.getvalue()
    with tarfile.open(fileobj=BytesIO(sent)) as archive:
        big = archive.getmember("./big")
    match why:
        case "copying-time":
            send_instead(client, tmp_path, monkeypatch, sent[: big.offset_data + 1000], hangs=True)
        case "ends-in-a-file":
            send_instead(client, tmp_path, monkeypatch, sent[: big.offset_data + 1000])
        case "ends-in-a-header":
            send_instead(client, tmp_path, monkeypatch, sent[: big.offset + 100])
        case "ends-between-files":
            send_instead(client, tmp_path, monkeypatch, sent[: big.offset])
        case "leads-out":
            out = packed(("./../planted", tarfile.REGTYPE, "guest"))
            send_instead(client, tmp_path, monkeypatch, sent[: big.offset] + out[:1024] + sent[big.offset :])
        case _:
            assert why == "bad-header"
            send_instead(client, tmp_path, monkeypatch, sent[: big.offset] + b"?" * 512 + sent[big.offset :])


@pytest.fixture
def said(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """What the engine logs of the copies."""
    lines: list[str] = []
    logger = SimpleNamespace(warning=lambda text, *given: lines.append(text.format(*given)))
    monkeypatch.setattr(guest_folder_copies, "logger", logger)
    return lines


async def remove(client: DockerClient, mine: Path) -> None:
    await put_back_with_container(client, "stopped", mine, fate=ContainerFate.REMOVED)


@pytest.mark.parametrize("why", SPOILS)
@pytest.mark.parametrize("fate", [ContainerFate.RESUMED, ContainerFate.PARKED])
async def test_a_folder_that_does_not_come_back_whole_stays_in_a_container_that_is_kept(
    client: DockerClient,
    container: Path,
    mine: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    said: list[str],
    fate: ContainerFate,
    why: str,
):
    """A start goes on without it. An upgrade must not: it removes that container once it has succeeded."""
    moved = crowd(container, mine)
    before, link = tree(moved), (mine / "state").readlink()
    spoil(why, client, tmp_path, monkeypatch)

    if fate is ContainerFate.PARKED:
        with pytest.raises((OSError, tarfile.TarError, ValueError)):
            await upgrade(client, mine)
    else:
        await put_back_with_container(client, "stopped", mine, fate=fate)

    assert (mine / "state").readlink() == link
    assert (names(mine), names(mine.parent), tree(moved)) == (["state"], ["mine"], before)
    assert [line.partition(" back: ")[0] for line in said] == ["[GuestFolders] could not bring state of guest mine"]


@pytest.mark.parametrize("why", SPOILS)
async def test_what_fits_of_a_folder_and_its_database_come_back_before_the_container_goes(
    client: DockerClient,
    container: Path,
    mine: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    said: list[str],
    why: str,
):
    """It cannot be kept for a folder that will never fit, so what does not come back now is lost with it."""
    _ = crowd(container, mine)
    spoil(why, client, tmp_path, monkeypatch)

    await remove(client, mine)

    assert tree(mine) == {
        **({} if why == "unpacking-time" else {"state/a-link": "a-note"}),
        "state/a-note": "kept",
        "state/openclaw.sqlite": "history",
        "state/openclaw.sqlite-wal": "newest",
    }
    assert (names(mine), names(mine.parent)) == (["state"], ["mine"])
    limits = {"bytes": str(MOST), "entries": "2 entries", "unpacking-time": "300", "copying-time": "300"}
    ((line),) = said
    assert "only a part of state of guest mine" in line
    assert limits.get(why, "") in line
    assert ("cannot be unpacked" in line) is (why not in limits)
    assert "big" not in line
    assert "planted" not in line


async def test_a_database_comes_back_that_does_not_fit_beside_the_rest(
    client: DockerClient, container: Path, mine: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    files = {"a-lot": "x" * (MOST // 2), "openclaw.sqlite": "h" * (MOST * 3 // 4), "openclaw.sqlite-journal": "newest"}
    _ = move_out(container, mine, "state", files)
    spoil("bytes", client, tmp_path, monkeypatch)

    await remove(client, mine)

    assert tree(mine / "state") == files


async def test_a_database_is_never_put_together_from_two_copies(
    client: DockerClient, container: Path, mine: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """What only the copy of the folder has of it goes: a journal of another state would damage the database."""
    _ = crowd(container, mine)
    older = [(f"./openclaw.sqlite{suffix}", tarfile.REGTYPE, "older") for suffix in ("", "-wal", "-shm", "-journal")]
    archive = packed((".", tarfile.DIRTYPE, ""), *older, ("./../out", tarfile.REGTYPE, "too much"))
    send_instead(client, tmp_path, monkeypatch, archive)

    await remove(client, mine)

    assert tree(mine / "state") == {"openclaw.sqlite": "history", "openclaw.sqlite-wal": "newest"}


@pytest.mark.parametrize("file", ["openclaw.sqlite", "openclaw.sqlite-wal"])
async def test_a_database_that_is_over_the_limit_itself_is_left_out_whole(
    client: DockerClient,
    container: Path,
    mine: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    said: list[str],
    file: str,
):
    """Without its newest pages it would be damaged, and nothing says so."""
    files = {"openclaw.sqlite": "history", "openclaw.sqlite-journal": "of it", "openclaw.sqlite-wal": "newest"}
    _ = move_out(container, mine, "state", {"a-note": "kept", **files, file: "x" * 2 * MOST})
    spoil("bytes", client, tmp_path, monkeypatch)

    await remove(client, mine)

    assert tree(mine) == {"state/a-note": "kept"}
    ((left_out),) = [line for line in said if "state/openclaw.sqlite" in line]
    assert str(MOST) in left_out


@pytest.mark.parametrize("file", ["openclaw.sqlite", "openclaw.sqlite-wal"])
@pytest.mark.parametrize("what", ["link", "link-to-itself", "folder"])
async def test_what_a_guest_put_where_a_database_belongs_comes_back_as_it_is(
    client: DockerClient,
    container: Path,
    mine: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    file: str,
    what: str,
):
    secret = tmp_path / "engine.env"
    _ = secret.write_text("the engine's")
    (container / str(tmp_path).lstrip("/")).mkdir(parents=True)
    _ = (container / str(secret).lstrip("/")).write_text("behind the link")
    files = {"a-note": "kept", "openclaw.sqlite": "history", "openclaw.sqlite-wal": "newest"}
    moved = move_out(container, mine, "state", {**files, "z-big": "x" * 2 * MOST})
    (moved / file).unlink()
    if what == "link":
        (moved / file).symlink_to(secret)
        files[file] = str(secret)
    elif what == "link-to-itself":
        (moved / file).symlink_to(file)
        files[file] = file
    else:
        (moved / file).mkdir()
        files[f"{file}/inner"] = files.pop(file)
        _ = (moved / file / "inner").write_text(files[f"{file}/inner"])
    spoil("bytes", client, tmp_path, monkeypatch)

    await remove(client, mine)

    assert tree(mine / "state") == files
    assert secret.read_text() == "the engine's"


@pytest.mark.parametrize("main", ["comes-too-late", "leads-out", "leads-to-what-comes-too-late"])
async def test_the_database_of_the_agent_comes_back_whatever_leads_to_it(
    client: DockerClient, container: Path, mine: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, main: str
):
    too_much = "x" * 2 * MOST
    if main == "comes-too-late":
        _ = move_out(container, mine, "agents", {"big": too_much, "main/agent/openclaw-agent.sqlite": "messages"})
    elif main == "leads-out":
        moved = move_out(container, mine, "agents", {"z-big": too_much})
        (moved / "main").symlink_to("/home/node/moved-main")
        (container / "home/node/moved-main/agent").mkdir(parents=True)
        _ = (container / "home/node/moved-main/agent/openclaw-agent.sqlite").write_text("messages")
    else:
        moved = move_out(
            container, mine, "agents", {"n-big": too_much, "other/agent/openclaw-agent.sqlite": "messages"}
        )
        (moved / "main").symlink_to("other")
    spoil("bytes", client, tmp_path, monkeypatch)

    await remove(client, mine)

    assert tree(mine) == {AGENT_DB: "messages"}


@pytest.mark.parametrize(("code", "keeps"), [(errno.EIO, True), (errno.ENAMETOOLONG, False)])
async def test_only_a_fault_of_the_host_keeps_a_container_with_a_file_that_cannot_be_written(
    client: DockerClient,
    container: Path,
    mine: Path,
    monkeypatch: pytest.MonkeyPatch,
    said: list[str],
    code: int,
    keeps: bool,
):
    """The host can be mended. A name that is too long here is the guest's, and stays too long: all else comes back."""
    moved = crowd(container, mine)
    (moved / "a-link").unlink()
    extract = tarfile.TarFile.extract

    def failing(self: tarfile.TarFile, member: tarfile.TarInfo, folder: Path, **named: Any) -> None:
        extract(self, member, folder, **named)
        if member.name == "a-note":
            _ = (folder / member.name).write_text("ke")
            raise OSError(code, os.strerror(code), member.name)

    monkeypatch.setattr(tarfile.TarFile, "extract", failing)

    with pytest.raises(OSError) if keeps else nullcontext():
        await remove(client, mine)

    if keeps:
        assert (mine / "state").is_symlink()
        assert names(mine) == ["state"]
    else:
        assert tree(mine / "state") == {file: text for file, text in CROWDED.items() if file != "a-note"}
        ((line),) = said
        assert "only a part of state of guest mine" in line
        assert "a-note" not in line


@contextmanager
def few_open_files() -> Generator[None]:
    """Let the engine open fewer files than `DEEP` has levels, as its usual 1,024 are for a deeper folder."""
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    os.close(free := os.open("/", os.O_RDONLY))
    resource.setrlimit(resource.RLIMIT_NOFILE, (free + 100, hard))
    try:
        yield
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


DEEP = "/".join("d" * 300)


@pytest.mark.parametrize("fate", ContainerFate)
async def test_a_folder_of_the_allowed_depth_comes_back_whole(
    client: DockerClient, container: Path, mine: Path, fate: ContainerFate
):
    deep = "/".join("d" * MAX_DEPTH)
    moved = move_out(container, mine, "state", {f"{deep}/note": "kept"})
    (moved / deep / "link").symlink_to("note")

    with few_open_files():
        await start_or_upgrade(client, mine, fate)

    assert tree(mine) == {f"state/{deep}/link": "note", f"state/{deep}/note": "kept"}


@pytest.mark.parametrize("fate", ContainerFate)
@pytest.mark.parametrize("what", ["file", "link", "folder"])
async def test_a_guest_cannot_refuse_every_start_or_fill_the_disk_with_a_deep_folder(
    client: DockerClient, container: Path, mine: Path, said: list[str], fate: ContainerFate, what: str
):
    """The engine would run out of files to open, take that for a fault of the host, and fail to remove its copy."""
    moved = move_out(container, mine, "state", {"openclaw.sqlite": "history", "openclaw.sqlite-wal": "newest"})
    (moved / "/".join("d" * MAX_DEPTH) / ("d" if what == "folder" else "")).mkdir(parents=True)
    match what:
        case "file":
            (moved / DEEP).mkdir(parents=True)
            _ = (moved / DEEP / "note").write_text("too deep")
        case "link":
            (moved / f"{'d/' * MAX_DEPTH}d").mkdir()
            (moved / f"{'d/' * MAX_DEPTH}d/link").symlink_to("/")
        case _:
            pass

    for _ in range(3):
        with few_open_files(), pytest.raises(OSError) if fate is ContainerFate.PARKED else nullcontext():
            await start_or_upgrade(client, mine, fate)

    assert (names(mine), names(mine.parent)) == (["state"], ["mine"])
    if fate is ContainerFate.REMOVED:
        assert tree(mine) == {"state/openclaw.sqlite": "history", "state/openclaw.sqlite-wal": "newest"}
    else:
        assert (mine / "state").readlink() == Path("/home/node/moved-state")
    assert len(said) == (1 if fate is ContainerFate.REMOVED else 3)
    assert f"deeper than {MAX_DEPTH} levels" in said[0]


@pytest.mark.parametrize("levels", [40, 100, 300])
@pytest.mark.parametrize("fate", ContainerFate)
async def test_a_database_comes_back_from_any_depth_before_the_container_goes(
    client: DockerClient, container: Path, mine: Path, fate: ContainerFate, levels: int
):
    """It can lie in a folder that the engine would not unpack, behind a link that has the place of `agents/main/agent`."""
    deep = "/".join("d" * levels)
    moved = move_out(container, mine, "agents", {f"store/{deep}/openclaw-agent.sqlite": "messages", "a-note": "kept"})
    (moved / "main").mkdir()
    (moved / "main/agent").symlink_to(f"../store/{deep}")

    for _ in range(3):
        fails = fate is ContainerFate.PARKED and levels > MAX_DEPTH
        with few_open_files(), pytest.raises(OSError) if fails else nullcontext():
            await start_or_upgrade(client, mine, fate)

    if fate is ContainerFate.REMOVED or levels < MAX_DEPTH:
        assert tree(mine) == {AGENT_DB: "messages", "agents/a-note": "kept"}
    else:
        assert tree(mine) == {"agents": "/home/node/moved-agents"}
    assert (names(mine), names(mine.parent)) == (["agents"], ["mine"])


@pytest.mark.parametrize("comes", ["whole", "in-part"])
async def test_storage_restores_what_does_not_come_back_of_a_workspace(
    client: DockerClient, container: Path, mine: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, comes: str
):
    """With its marker the mirror would take that for deleted by the guest, and delete it in storage."""
    _ = move_out(container, mine, "workspace", {"a-note": "kept", "big": "x" * 2 * MOST})
    _ = (mine / MARKER).write_text("generation")
    if comes == "in-part":
        spoil("bytes", client, tmp_path, monkeypatch)

    await remove(client, mine)

    assert (mine / "workspace/a-note").read_text() == "kept"
    assert names(mine) == ([MARKER, "workspace"] if comes == "whole" else ["workspace"])


@pytest.mark.parametrize("fails", ["at-once", "at-the-folder", "at-the-database", "no-answer", "hangs", "no-docker"])
async def test_a_container_is_kept_while_docker_fails_and_the_next_try_brings_the_folder_back(
    client: DockerClient, container: Path, mine: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fails: str
):
    _ = crowd(container, mine)
    spoil("bytes", client, tmp_path, monkeypatch)
    script = tmp_path / "fails.py"
    _ = script.write_text(
        "import os, signal, sys\n"
        "how, ending, *docker = sys.argv[1:]\n"
        "if not docker[-2].endswith(ending): os.execv(docker[0], docker)\n"
        "if how == 'hangs': signal.pause()\n"
        "if how != 'no-answer': sys.exit('Error response from daemon: mount of the container failed')\n"
    )
    ending = {"at-the-folder": "/.", "at-the-database": "openclaw.sqlite"}.get(fails, "")
    command = [str(tmp_path / "no-such-cli")] if fails == "no-docker" else [sys.executable, str(script), fails, ending]

    with monkeypatch.context() as broken:
        broken.setattr(client, "docker_cmd", [*command, *client.docker_cmd])
        if fails == "hangs":
            broken.setattr(guest_folder_copies, "_COPY_SECONDS", 0.2)
        with pytest.raises(OSError):
            await remove(client, mine)

    assert (mine / "state").readlink() == Path("/home/node/moved-state")
    assert (names(mine), names(mine.parent)) == (["state"], ["mine"])
    await remove(client, mine)
    files = {"a-note": "kept", "openclaw.sqlite": "history", "openclaw.sqlite-wal": "newest"}
    assert tree(mine / "state") == {"a-link": "a-note", **files}


async def test_a_folder_of_which_docker_sends_no_archive_is_not_taken_for_an_empty_one(
    client: DockerClient, container: Path, mine: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _ = move_out(container, mine, "credentials", {"login": "kept"})
    send_instead(client, tmp_path, monkeypatch, b"no archive" * 1000)

    with pytest.raises(OSError):
        await remove(client, mine)

    assert tree(mine) == {"credentials": "/home/node/moved-credentials"}


async def bring_back(client: DockerClient, mine: Path, fate: ContainerFate) -> None:
    if fate is ContainerFate.PARKED:
        await upgrade(client, mine)
    else:
        await put_back_with_container(client, "stopped", mine, fate=fate)


@pytest.mark.parametrize("fate", ContainerFate)
@pytest.mark.parametrize("leads_to", ["a-file/under", "a" * 300, "itself/under"])
async def test_a_link_that_can_lead_to_nothing_goes_and_refuses_nothing(
    client: DockerClient, container: Path, mine: Path, fate: ContainerFate, leads_to: str
):
    """Docker has another answer for each, and would give it for ever."""
    _ = (container / "home/node/a-file").write_text("no folder")
    (container / "home/node/itself").symlink_to("/home/node/itself")
    (mine / "state").symlink_to(f"/home/node/{leads_to}")

    await bring_back(client, mine, fate)

    assert names(mine) == []


@pytest.mark.parametrize("fate", ContainerFate)
async def test_a_link_to_the_whole_container_stays_and_refuses_nothing(
    client: DockerClient, container: Path, mine: Path, said: list[str], fate: ContainerFate
):
    (mine / "credentials").symlink_to("/")
    _ = move_out(container, mine, "state", {"note": "kept"})

    await put_back_with_container(client, "stopped", mine, fate=fate)

    assert tree(mine) == {"credentials": "/", "state/note": "kept"}
    ((line),) = said
    assert "whole container" in line


@pytest.mark.parametrize("why", ["full-disk", "stopped"])
@pytest.mark.parametrize("call", [1, 4], ids=["database", "folder"])
async def test_nothing_stays_of_a_folder_that_did_not_come_with_its_database(
    client: DockerClient,
    container: Path,
    mine: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    why: str,
    call: int,
):
    _ = crowd(container, mine)
    spoil("bytes", client, tmp_path, monkeypatch)
    disk, calls = fake_disk(monkeypatch, free=2**40), count()

    async def docker(*given: Any) -> Any:
        if next(calls) == call:
            if why == "stopped":
                raise asyncio.CancelledError
            disk.free = FLOOR
        return await run_docker(*given)

    monkeypatch.setattr(guest_folder_copies, "run_docker", docker)

    with pytest.raises(OSError if why == "full-disk" else asyncio.CancelledError) as failed:
        await remove(client, mine)

    assert getattr(failed.value, "errno", None) == (errno.ENOSPC if why == "full-disk" else None)
    assert (mine / "state").readlink() == Path("/home/node/moved-state")
    assert (names(mine), names(mine.parent)) == (["state"], ["mine"])


@pytest.mark.parametrize("code", [errno.ENOSPC, errno.EACCES])
async def test_a_database_that_cannot_be_put_in_its_place_keeps_the_container_only_for_a_fault_of_the_host(
    client: DockerClient,
    container: Path,
    mine: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    said: list[str],
    code: int,
):
    _ = crowd(container, mine)
    spoil("bytes", client, tmp_path, monkeypatch)
    stage = guest_folder_copies.open_guest_stage

    def fails(agent_dir: Path, file: str) -> Any:
        if file.endswith("-wal"):
            raise OSError(code, os.strerror(code))
        return stage(agent_dir, file)

    monkeypatch.setattr(guest_folder_copies, "open_guest_stage", fails)

    with pytest.raises(OSError) if code == errno.ENOSPC else nullcontext():
        await remove(client, mine)

    came = {"state/a-link": "a-note", "state/a-note": "kept"}
    assert tree(mine) == ({"state": "/home/node/moved-state"} if code == errno.ENOSPC else came)
    assert (names(mine), names(mine.parent)) == (["state"], ["mine"])
    assert any("left the database state/openclaw.sqlite" in line for line in said) is (code == errno.EACCES)


async def test_a_start_that_is_stopped_late_does_not_remove_what_the_link_leads_to_by_then(
    client: DockerClient, container: Path, mine: Path, monkeypatch: pytest.MonkeyPatch
):
    """Nothing leads to the folder in the container any more."""
    _ = move_out(container, mine, "state", {"openclaw.sqlite": "history"})
    lead_to, loop, stopped = guest_folder_copies._lead_to, asyncio.get_running_loop(), Event()

    def stop() -> None:
        _ = running.cancel()
        stopped.set()

    def late(*given: Any) -> None:
        lead_to(*given)
        _ = loop.call_soon_threadsafe(stop)
        assert stopped.wait(5)

    monkeypatch.setattr(guest_folder_copies, "_lead_to", late)
    running = asyncio.create_task(remove(client, mine))

    with pytest.raises(asyncio.CancelledError):
        await running

    assert tree(mine) == {"state/openclaw.sqlite": "history"}


def nameless(source: str) -> str:
    """What Docker is asked for, without the random name in it that tells a file from a folder."""
    return re.sub("/[0-9a-f]{32}$", "/", source)


async def test_each_file_of_a_database_takes_a_docker_slot_of_its_own(
    client: DockerClient, container: Path, mine: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    _ = crowd(container, mine)
    spoil("bytes", client, tmp_path, monkeypatch)
    calls = count()

    async def counted(*args: Any) -> Any:
        _ = next(calls)
        return await run_docker(*args)

    monkeypatch.setattr(guest_folder_copies, "run_docker", counted)

    await remove(client, mine)

    state = "stopped:/home/node/custom-state/state"
    asked = [
        "/.dockerenv",
        "openclaw.sqlite/",
        "openclaw.sqlite",
        "openclaw.sqlite-wal/",
        "openclaw.sqlite-wal",
        "openclaw.sqlite-journal/",
        ".",
    ]
    said = map(nameless, (tmp_path / "calls").read_text().splitlines())
    assert [line.removeprefix(f"{state}/").removeprefix("stopped:") for line in said] == asked
    assert next(calls) == 5


async def start_or_upgrade(client: DockerClient, mine: Path, fate: ContainerFate) -> None:
    """All that a start or an upgrade does to put the folders back."""
    if fate is not ContainerFate.PARKED:
        return await put_back_with_container(client, "stopped", mine, fate=fate)
    links = put_back_guest_folders(mine, container_kept=True)
    docker = UpgradeDocker(client)
    return await bring_back_folders(lambda path: run_docker(docker.bring_back, "stopped", mine, path), links)


def keep(folder: Path, content: dict[str, str]) -> None:
    """Lay out ``content`` in ``folder``; what starts with ``->`` is a link."""
    for name, text in content.items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        if text.startswith("->"):
            (folder / name).symlink_to(text[2:])
        else:
            _ = (folder / name).write_text(text)


# What the guest left in its own folder, what it has in its container, and what has to be there afterwards.
CHAINS: dict[str, tuple[dict[str, str], dict[str, str], dict[str, str]]] = {
    "a-second-link": (
        {"state": "->state2", "state2": "->/opt/st"},
        {"opt/st/note": "history"},
        {"state/note": "history", "state2": "/opt/st"},
    ),
    "through-another-folder": (
        {"workspace": "->/opt/ws", "state": "->workspace/st"},
        {"opt/ws/st/note": "history", "opt/ws/report": "mine"},
        {"state/note": "history", "workspace/report": "mine"},
    ),
    "through-a-link-in-another-folder": (
        {"workspace": "->/opt/ws", "state": "->workspace/st"},
        {"opt/ws/st": "->../st", "opt/st/note": "history", "opt/ws/report": "mine"},
        {"state/note": "history", "workspace/report": "mine", "workspace/st": "../st"},
    ),
    "beside-another-folder": (
        {"workspace": "->/opt/ws", "state": "->workspace/../st", "st/note": "not this one"},
        {"opt/st/note": "history", "opt/ws/report": "mine"},
        {"state/note": "history", "st/note": "not this one", "workspace/report": "mine"},
    ),
    "from-a-folder-that-comes-back": (
        {"agents": "->/opt/ag"},
        {"opt/ag/main": "->../m", "opt/m/agent": "->deeper/a", "opt/m/deeper/a/note": "messages", "opt/ag/b": "mine"},
        {"agents/main/agent/note": "messages", "agents/b": "mine"},
    ),
    "from-a-folder-it-moved-in-its-own": (
        {"agents": "->a/b/ag", "a/b/ag/main": "->../../../../m", "a/b/ag/note": "mine"},
        {"home/node/m/note": "messages"},
        {"agents/main/note": "messages", "agents/note": "mine"},
    ),
    "both-the-same-folder": (
        {"agents": "->/opt/all", "state": "->agents"},
        {"opt/all/openclaw.sqlite": "history", "opt/all/main/note": "messages"},
        {
            "agents/main/note": "messages",
            "agents/openclaw.sqlite": "history",
            "state/main/note": "messages",
            "state/openclaw.sqlite": "history",
        },
    ),
    "both-the-same-folder-in-another": (
        {"workspace": "->/opt/ws", "agents": "->/opt/ws/all", "state": "->workspace/all"},
        {"opt/ws/all/openclaw.sqlite": "history", "opt/ws/report": "mine"},
        {"agents/openclaw.sqlite": "history", "state/openclaw.sqlite": "history", "workspace/report": "mine"},
    ),
    "through-a-link-to-the-folder-above": (
        {"agents/main": "->.", "agents/agent": "->/opt/a", "agents/note": "mine"},
        {"opt/a/openclaw-agent.sqlite": "messages"},
        {AGENT_DB: "messages", "agents/agent": "/opt/a", "agents/note": "mine"},
    ),
    "through-a-folder-the-engine-clears-away": (
        {"workspace": "->nothing", MARKER: "->/opt/box", "state": f"->{MARKER}/st"},
        {"opt/box/st/note": "history"},
        {"state/note": "history"},
    ),
    "into-the-container-and-back": (
        {"state": "->/opt/back", "kept/note": "history"},
        {"opt/back": "->/home/node/custom-state/kept"},
        {"state/note": "history", "kept/note": "history"},
    ),
}


@pytest.mark.parametrize("fate", ContainerFate)
@pytest.mark.parametrize("chain", CHAINS)
async def test_a_folder_behind_more_than_one_link_comes_back(
    client: DockerClient, container: Path, mine: Path, fate: ContainerFate, chain: str
):
    here, there, back = CHAINS[chain]
    keep(mine, here)
    keep(container, there)

    await start_or_upgrade(client, mine, fate)

    assert tree(mine) == back


async def test_a_folder_that_came_back_in_another_is_moved_and_not_copied_again(
    client: DockerClient, container: Path, mine: Path, tmp_path: Path
):
    keep(mine, {"workspace": "->/opt/ws", "state": "->workspace/st"})
    keep(container, {"opt/ws/st/note": "history"})

    await put_back_with_container(client, "stopped", mine)

    assert tree(mine) == {"state/note": "history"}
    assert (tmp_path / "calls").read_text().split() == ["stopped:/home/node/custom-state/workspace/."]


@pytest.mark.parametrize("st", ["z-comes-too-late", "a-came-in-part"])
async def test_a_folder_in_one_that_comes_back_only_in_part_is_copied_on_its_own(
    client: DockerClient, container: Path, mine: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, st: str
):
    """What is missing of the one is not missing in the container yet."""
    keep(mine, {"workspace": "->/opt/ws", "state": f"->workspace/{st}"})
    keep(
        container, {"opt/ws/m-big": "x" * 2 * MOST, f"opt/ws/{st}/openclaw.sqlite": "history", "opt/ws/a-note": "kept"}
    )
    if st == "a-came-in-part":
        keep(container, {f"opt/ws/{st}/a-lot": "x" * MOST})
    spoil("bytes", client, tmp_path, monkeypatch)

    await remove(client, mine)

    assert (mine / STATE_DB).read_text() == "history"
    assert (mine / "workspace/a-note").exists() is (st == "z-comes-too-late")


async def test_a_folder_stays_while_docker_fails_to_copy_the_one_before_it(
    client: DockerClient, container: Path, mine: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """The container is kept then, and the next try must find the way to both."""
    keep(mine, {"workspace": "->/opt/ws", "state": "->workspace/st"})
    keep(container, {"opt/ws/st": "->../st", "opt/st/note": "history"})
    copy = guest_folder_copies.run_docker

    async def fails(*given: Any) -> Any:
        if not (mine / "workspace").is_symlink():
            raise guest_folder_copies.DockerCopyError("docker cp failed")
        return await copy(*given)

    with monkeypatch.context() as broken:
        broken.setattr(guest_folder_copies, "run_docker", fails)
        with pytest.raises(OSError):
            await remove(client, mine)

    await remove(client, mine)

    assert tree(mine / "state") == {"note": "history"}


# A byte that is not UTF-8, or on a Mac, whose disk takes none, one that stands for it.
ODD = "\x01" if sys.platform == "darwin" else os.fsdecode(b"\xff")
# More than the PATH_MAX of the fake Docker.
LONG = "/".join(["e" * 240] * 3)


@pytest.mark.parametrize("fate", ContainerFate)
@pytest.mark.parametrize(
    ("link", "there"),
    [
        ("/opt/via", {"opt/via": f"->/opt/st{ODD}", f"opt/st{ODD}/note": "history"}),
        ("/opt/via", {"opt/via": f"->/opt/d{ODD}/st", f"opt/d{ODD}/st/note": "history"}),
        (f"/opt/st{ODD}", {f"opt/st{ODD}/note": "history"}),
        (
            "/opt/via",
            {"opt/via": f"->/opt/st{ODD}", f"opt/st{ODD}/note": "history", "opt/st\ufffd/note": "not this one"},
        ),
        ("/opt/st\ufffd", {"opt/st\ufffd/note": "history"}),
        ("/opt/via", {"opt/via": f"->/opt/{DEEP}", f"opt/{DEEP}/note": "history"}),
        ("/opt/via", {"opt/via": f"->/opt/{LONG}/st", f"opt/{LONG}/st/note": "history"}),
        ("/home/node/状态", {"home/node/状态/note": "history"}),
        ("/home/node/данные", {"home/node/данные/note": "history"}),
    ],
    ids=[
        "name",
        "folder-above",
        "own-link",
        "other-folder-of-that-name",
        "really-that-name",
        "too-many-steps",
        "too-long-a-path",
        "chinese",
        "russian",
    ],
)
async def test_a_folder_that_docker_cannot_name_comes_back(
    client: DockerClient, container: Path, mine: Path, fate: ContainerFate, link: str, there: dict[str, str]
):
    keep(mine, {"state": f"->{link}"})
    keep(container, there)

    await start_or_upgrade(client, mine, fate)

    assert tree(mine) == {"state/note": "history"}


@pytest.fixture
def short_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    """Have the engine know the PATH_MAX of the fake Docker."""
    monkeypatch.setattr(guest_folder_copies, "_DOCKER_PATH_MAX", 700, raising=False)


@pytest.mark.usefixtures("short_paths")
@pytest.mark.parametrize("fate", ContainerFate)
async def test_messages_that_docker_leaves_out_without_a_word_are_not_lost(
    client: DockerClient, container: Path, mine: Path, fate: ContainerFate
):
    """Their path is too long for it from the folder of all agents, and not from their own."""
    keep(mine, {"agents": "->/opt/ag"})
    messages = {"openclaw-agent.sqlite": "messages", "openclaw-agent.sqlite-wal": "newest", "login": "kept"}
    keep(container / "opt/ag/store" / LONG / "st", messages)
    keep(container, {"opt/ag/main/agent": f"->../store/{LONG}/st"})

    with pytest.raises(OSError) if fate is ContainerFate.PARKED else nullcontext():
        await start_or_upgrade(client, mine, fate)

    if fate is ContainerFate.REMOVED:
        assert tree(mine / "agents/main/agent") == messages
        assert not (mine / "agents/main/agent").is_symlink()
    else:
        assert tree(mine) == {"agents": "/opt/ag"}


@pytest.mark.usefixtures("short_paths")
@pytest.mark.parametrize("fate", ContainerFate)
@pytest.mark.parametrize("fits", [True, False], ids=["fits", "one-byte-too-long"])
async def test_a_folder_counts_as_whole_only_when_docker_copies_the_longest_name_in_it(
    client: DockerClient, container: Path, mine: Path, said: list[str], fate: ContainerFate, fits: bool
):
    folder = "e" * (200 - fits) + "/" + "e" * (700 - 256 - 200 - len("/home/node/custom-state/state//"))
    keep(mine, {"state": "->/opt/st"})
    keep(container / "opt/st" / folder, {"n" * 255: "long", "note": "kept"})

    with pytest.raises(OSError) if fate is ContainerFate.PARKED and not fits else nullcontext():
        await start_or_upgrade(client, mine, fate)

    whole, part = {f"state/{folder}/{'n' * 255}": "long"}, {f"state/{folder}/note": "kept"}
    if fits:
        assert (tree(mine), said) == (whole | part, [])
    else:
        assert tree(mine) == (part if fate is ContainerFate.REMOVED else {"state": "/opt/st"})
        assert len(said) == 1


@pytest.mark.parametrize("fate", ContainerFate)
@pytest.mark.parametrize("name", [f"gone{ODD}", "gone\ufffd", f"file{ODD}"])
async def test_a_link_to_nothing_goes_whatever_its_name_is(
    client: DockerClient, container: Path, mine: Path, fate: ContainerFate, name: str
):
    keep(mine, {"state": f"->/opt/{name}"})
    keep(container, {f"opt/file{ODD}": "no folder"})

    await start_or_upgrade(client, mine, fate)

    assert names(mine) == []


@pytest.mark.parametrize("fate", ContainerFate)
async def test_a_long_way_to_the_whole_container_is_no_folder_either(
    client: DockerClient, container: Path, mine: Path, said: list[str], fate: ContainerFate
):
    keep(mine, {"credentials": "->/opt/via"})
    keep(container, {"opt/via": f"->/opt/{DEEP}/up", f"opt/{DEEP}/up": "->/"})

    await start_or_upgrade(client, mine, fate)

    assert tree(mine) == {"credentials": "/opt/via"}
    ((line),) = said
    assert "whole container" in line


async def test_a_folder_with_a_file_named_as_that_of_docker_is_not_taken_for_the_whole_container(
    client: DockerClient, container: Path, mine: Path
):
    keep(mine, {"state": f"->/opt/st{ODD}"})
    keep(container, {f"opt/st{ODD}/.dockerenv": "", f"opt/st{ODD}/note": "history"})

    await remove(client, mine)

    assert tree(mine) == {"state/.dockerenv": "", "state/note": "history"}


@pytest.mark.parametrize(
    "name", ["Could not find the file/too many links", "a\nError response from daemon: Could not find the file b"]
)
async def test_a_failure_of_docker_is_not_taken_for_nothing_by_a_name_in_it(
    client: DockerClient, mine: Path, monkeypatch: pytest.MonkeyPatch, name: str
):
    link = f"/opt/{name}"
    keep(mine, {"state": f"->{link}"})
    said = f"Error response from daemon: lstat {link}: input/output error"
    monkeypatch.setattr(client, "docker_cmd", [sys.executable, "-c", f"import sys; sys.exit({said!r})"])

    with pytest.raises(OSError):
        await remove(client, mine)

    assert tree(mine) == {"state": link}


async def test_a_fault_of_the_host_that_hides_a_link_keeps_the_container(
    client: DockerClient, container: Path, mine: Path, monkeypatch: pytest.MonkeyPatch
):
    """The container would go next, and nobody would know that the folder was in it."""
    _ = move_out(container, mine, "state", {"note": "history"})

    def fails(*_: object, **__: object) -> str:
        raise OSError(errno.EMFILE, os.strerror(errno.EMFILE))

    with monkeypatch.context() as broken:
        broken.setattr(os, "readlink", fails)
        with pytest.raises(OSError):
            await remove(client, mine)
        assert names(mine) == ["state"]

    await remove(client, mine)

    assert tree(mine) == {"state/note": "history"}


@pytest.mark.parametrize("levels", [40, 100, 300])
async def test_a_deep_database_neither_refuses_every_start_nor_is_lost_beside_what_cannot_be_unpacked(
    client: DockerClient, container: Path, mine: Path, monkeypatch: pytest.MonkeyPatch, levels: int
):
    deep = "/".join("d" * levels)
    keep(mine, {"agents": "->/opt/ag"})
    keep(container, {f"opt/ag/a/{deep}/openclaw-agent.sqlite": "messages", f"opt/ag/a/{deep}/login": "kept"})
    keep(container, {"opt/ag/main/agent": f"->../a/{deep}", "opt/ag/too-long": "a name that the host does not take"})
    extract = tarfile.TarFile.extract

    def failing(self: tarfile.TarFile, member: tarfile.TarInfo, folder: Path, **named: Any) -> None:
        if member.name == "too-long":
            raise OSError(errno.ENAMETOOLONG, os.strerror(errno.ENAMETOOLONG), member.name)
        extract(self, member, folder, **named)

    monkeypatch.setattr(tarfile.TarFile, "extract", failing)

    with few_open_files():
        await remove(client, mine)

    folder = mine / "agents/main/agent"
    assert tree(folder) == {"openclaw-agent.sqlite": "messages", "login": "kept"}
    assert not folder.is_symlink()
    assert (names(mine), names(mine.parent)) == (["agents"], ["mine"])


def silent(client: DockerClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ending: str = "/.") -> None:
    """Have Docker say nothing of what ends so until the time is up, as of a folder of many sockets."""
    send_instead(client, tmp_path, monkeypatch, b"", ending, hangs=True)


@pytest.mark.parametrize("fate", ContainerFate)
async def test_a_folder_that_docker_is_silent_about_refuses_no_start_and_its_database_comes_back(
    client: DockerClient,
    container: Path,
    mine: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    said: list[str],
    fate: ContainerFate,
):
    """Docker would be as silent about it at every start. An upgrade cannot do without the folder."""
    _ = crowd(container, mine)
    silent(client, tmp_path, monkeypatch)

    with pytest.raises(OSError) if fate is ContainerFate.PARKED else nullcontext():
        await start_or_upgrade(client, mine, fate)

    kept = {"state": "/home/node/moved-state"}
    came = {"state/openclaw.sqlite": "history", "state/openclaw.sqlite-wal": "newest"}
    assert tree(mine) == (came if fate is ContainerFate.REMOVED else kept)
    assert (names(mine), names(mine.parent)) == (["state"], ["mine"])
    ((line),) = said
    assert "300 seconds" in line


async def test_a_folder_that_docker_is_silent_about_keeps_the_next_one_only_until_docker_answers_again(
    client: DockerClient, container: Path, mine: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Its daemon has the container locked until it is done, so its silence says nothing about the next folder."""
    _ = move_out(container, mine, "agents", {"note": "not sent"})
    _ = move_out(container, mine, "state", {"openclaw.sqlite": "history"})

    with monkeypatch.context() as locked:
        silent(client, tmp_path, locked)
        with pytest.raises(OSError):
            await remove(client, mine)
    assert (mine / "state").is_symlink()
    await remove(client, mine)

    assert tree(mine) == {"state/openclaw.sqlite": "history"}


@pytest.mark.parametrize("file", ["openclaw.sqlite", "openclaw.sqlite-wal"])
async def test_a_folder_in_place_of_a_database_refuses_no_start_however_slow_it_is(
    client: DockerClient, container: Path, mine: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, file: str
):
    """Docker can be silent about it at every start, so it is not asked for."""
    moved = crowd(container, mine)
    (moved / file).unlink()
    keep(moved, {f"{file}/inner": "no database"})
    spoil("bytes", client, tmp_path, monkeypatch)
    silent(client, tmp_path, monkeypatch, file)

    await remove(client, mine)

    history = {} if file == "openclaw.sqlite" else {"state/openclaw.sqlite": "history"}
    assert tree(mine) == {"state/a-link": "a-note", "state/a-note": "kept"} | history
    assert (names(mine), names(mine.parent)) == (["state"], ["mine"])


@pytest.mark.parametrize("sent", [0, 700], ids=["nothing", "a-part"])
@pytest.mark.parametrize("file", ["openclaw.sqlite", "openclaw.sqlite-wal"])
async def test_a_database_that_comes_too_slowly_keeps_the_container(
    client: DockerClient,
    container: Path,
    mine: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    file: str,
    sent: int,
):
    """No database is too large for the time, so the next try can be faster."""
    _ = crowd(container, mine)
    spoil("bytes", client, tmp_path, monkeypatch)
    begin = packed((file, tarfile.REGTYPE, CROWDED[file] * 100))[:sent]

    with monkeypatch.context() as slow:
        send_instead(client, tmp_path, slow, begin, file, hangs=True)
        with pytest.raises(OSError):
            await remove(client, mine)
    assert tree(mine) == {"state": "/home/node/moved-state"}
    await remove(client, mine)

    came = tree(mine)
    assert came["state/openclaw.sqlite"] == "history"
    assert came["state/openclaw.sqlite-wal"] == "newest"


def ask_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Have the fake Docker give its first answer to a question every time: starting it takes most of a try."""
    copy_out, answers = guest_folder_copies._copy_out, dict[str, tuple[bytes, bytes | OSError]]()

    def remembered(client: DockerClient, source: str, archive: Any, *given: Any, **named: Any) -> bytes:
        asked = nameless(source)
        if asked not in answers:
            sent = BytesIO()
            try:
                there: bytes | OSError = copy_out(client, source, sent, *given, **named)
            except OSError as exc:
                there = exc
            answers[asked] = sent.getvalue(), there
        content, there = answers[asked]
        _ = archive.write(content)
        if isinstance(there, OSError):
            raise there
        return there

    monkeypatch.setattr(guest_folder_copies, "_copy_out", remembered)


async def after_each_fault(
    client: DockerClient,
    mine: Path,
    monkeypatch: pytest.MonkeyPatch,
    fate: ContainerFate,
    here: dict[str, str],
    fail_at: Callable[[pytest.MonkeyPatch, int], Iterator[int]],
) -> AsyncGenerator[int]:
    """Put the folders back once for each call that ``fail_at`` can have fail and counts, with that one failing.

    The container goes after a try that raised nothing. Otherwise the next one has no fault.
    """
    for at in count(1):
        shutil.rmtree(mine)
        keep(mine, here)
        kept = False
        with monkeypatch.context() as broken:
            calls = fail_at(broken, at)
            try:
                await start_or_upgrade(client, mine, fate)
            except OSError:
                kept = True
        if kept:
            await remove(client, mine)
        put_back_guest_folders(mine)
        yield at
        if next(calls) <= at:  # there was none to fail any more
            break


def failing_at(at: int, real: Callable[..., Any], calls: Iterator[int]) -> Callable[..., Any]:
    def call(*given: Any, **named: Any) -> Any:
        if next(calls) == at:
            raise OSError(errno.EIO, os.strerror(errno.EIO))
        return real(*given, **named)

    return call


def clearing_the_way(monkeypatch: pytest.MonkeyPatch, at: int) -> Iterator[int]:
    calls = count(1)
    monkeypatch.setattr(guest_folders, "_put_back", failing_at(at, guest_folders._put_back, calls))
    return calls


def looking_at_the_first_name(monkeypatch: pytest.MonkeyPatch, at: int) -> Iterator[int]:
    calls = count(1)
    for name in ("stat", "lstat", "readlink", "link"):
        real = getattr(os, name)
        fails = failing_at(at, real, calls)

        def call(path: Any, *given: Any, real: Any = real, fails: Any = fails, **named: Any) -> Any:
            return (fails if str(path).endswith("-state/first") else real)(path, *given, **named)

        monkeypatch.setattr(os, name, call)
    return calls


LINKS_ON = {"opt/ag/main": "->../m", "opt/m/agent": "->../a", "opt/a/openclaw-agent.sqlite": "messages"}
TOO_MUCH = {"opt/ag/a-big": "x" * 2 * MOST, "opt/ag/main/agent/openclaw-agent.sqlite": "messages"}


@pytest.mark.parametrize(
    ("fate", "there"),
    [(ContainerFate.REMOVED, TOO_MUCH), (ContainerFate.REMOVED, LINKS_ON), (ContainerFate.PARKED, LINKS_ON)],
    ids=["removed-in-part", "removed-whole", "parked-whole"],
)
async def test_no_fault_of_the_host_lets_a_container_go_with_messages_that_only_it_has(
    client: DockerClient,
    container: Path,
    mine: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fate: ContainerFate,
    there: dict[str, str],
):
    """``agents`` comes back without them, and the host fails at one folder, before that copy or after it."""
    keep(container, there)
    spoil("bytes", client, tmp_path, monkeypatch)
    ask_once(monkeypatch)
    tries = after_each_fault(client, mine, monkeypatch, fate, {"agents": "->/opt/ag"}, clearing_the_way)

    lost = [at async for at in tries if not (mine / AGENT_DB).is_file()]

    assert lost == []


@pytest.mark.parametrize("kind", [tarfile.REGTYPE, tarfile.SYMTYPE], ids=["file", "link"])
async def test_no_fault_of_the_host_leaves_the_second_name_of_a_file_or_a_link_out_without_a_word(
    client: DockerClient, mine: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: bytes
):
    names = ("./first", kind, "history"), ("./second", tarfile.LNKTYPE, "./first")
    send_instead(client, tmp_path, monkeypatch, packed((".", tarfile.DIRTYPE, ""), *names))
    ask_once(monkeypatch)
    here = {"state": "->/opt/st"}
    tries = after_each_fault(client, mine, monkeypatch, ContainerFate.REMOVED, here, looking_at_the_first_name)

    left_out = [at async for at in tries if "state/second" not in tree(mine)]

    assert left_out == []


# What the guest left in its own folder, what it has in its container, and what a next try has to bring back.
WAYS: dict[str, tuple[dict[str, str], dict[str, str], dict[str, str]]] = {
    "came-too-late": (
        {"agents": "->/opt/ag"},
        {"opt/ag/a-big": "x" * 2 * MOST, "opt/ag/main/note": "messages"},
        {"agents/main/note": "messages"},
    ),
    "a-link-in-the-folder": (
        {"agents": "->/opt/ag"},
        {"opt/ag/main": "->../m", "opt/m/note": "messages", "opt/ag/other": "mine"},
        {"agents/main/note": "messages", "agents/other": "mine"},
    ),
    "a-link-to-the-folder-itself": (
        {"agents": "->/opt/ag"},
        {"opt/ag/main": "->.", "opt/ag/agent/note": "messages", "opt/ag/z-big": "x" * 2 * MOST},
        {"agents/agent/note": "messages", "agents/main/agent/note": "messages", "agents/main/main": "."},
    ),
    "a-link-to-another-part": (
        {"agents": "->/opt/ag"},
        {"opt/ag/main": "->z", "opt/ag/n-big": "x" * 2 * MOST, "opt/ag/z/note": "messages"},
        {"agents/main/note": "messages"},
    ),
    "through-the-folder": (
        {"workspace": "->/opt/ws", "state": "->workspace/st"},
        {"opt/ws/a-big": "x" * 2 * MOST, "opt/ws/st/note": "history"},
        {"state/note": "history"},
    ),
}


@pytest.mark.parametrize("why", ["full-disk", "crash"])
@pytest.mark.parametrize("chain", WAYS)
async def test_what_the_container_still_has_is_never_out_of_reach_of_the_next_try(
    client: DockerClient,
    container: Path,
    mine: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    chain: str,
    why: str,
):
    """Once the folder it lies in, or that led to it, came back, only a link of its own leads there."""
    here, there, back = WAYS[chain]
    keep(mine, here)
    keep(container, there)
    spoil("bytes", client, tmp_path, monkeypatch)
    put_back, symlink = guest_folder_copies.put_back_guest_folders, os.symlink

    def crashes(agent_dir: Path, *, container_kept: bool, copied: object = None, **_: Any) -> list[PurePosixPath]:
        if copied is not None:
            raise OSError(errno.EIO, "the engine ended here")
        return put_back(agent_dir, container_kept=container_kept)

    def is_full(target: str, link: str, **named: Any) -> None:
        if target in ("/opt/ag/main", "/opt/ws/st"):
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        symlink(target, link, **named)

    with monkeypatch.context() as broken:
        if why == "crash":
            broken.setattr(guest_folder_copies, "put_back_guest_folders", crashes)
        else:
            broken.setattr(os, "symlink", is_full)
        with pytest.raises(OSError):
            await remove(client, mine)
    await remove(client, mine)

    assert tree(mine) == back
