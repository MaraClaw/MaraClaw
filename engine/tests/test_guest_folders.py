"""The engine's folders in an agent's own folder come back when a guest left a link or a file in their place."""

import ctypes
import errno
import os
from pathlib import Path, PurePosixPath
from typing import Any

import pytest

from app.services import guest_folders
from app.services.guest_environment import AGENT_DB
from app.services.guest_folders import OWN_FOLDERS, Copied, put_back_guest_folders
from app.services.workspace_mirror_local import MARKER
from test_guest_folder_copies import few_open_files

STATE = "/home/node/custom-state"


@pytest.fixture
def mine(tmp_path: Path) -> Path:
    folder = tmp_path / "mine"
    folder.mkdir()
    for name in OWN_FOLDERS:
        (tmp_path / "theirs" / name).mkdir(parents=True)
        _ = (tmp_path / "theirs" / name / "note").write_text("theirs")
    return folder


def contents(folder: Path) -> dict[str, str]:
    return {
        path.relative_to(folder).as_posix(): path.readlink().as_posix() if path.is_symlink() else path.read_text()
        for path in folder.rglob("*")
        if path.is_symlink() or path.is_file()
    }


def link(mine: Path, name: str, target: str) -> None:
    (mine / name).parent.mkdir(parents=True, exist_ok=True)
    (mine / name).symlink_to(target)


@pytest.mark.parametrize("container_kept", [True, False])
@pytest.mark.parametrize("through", ["container-path", "relative", "a-system-that-cannot-swap"])
@pytest.mark.parametrize("name", OWN_FOLDERS)
def test_a_folder_the_guest_moved_inside_its_own_folder_is_moved_back(
    mine: Path, monkeypatch: pytest.MonkeyPatch, name: str, through: str, container_kept: bool
):
    if through == "a-system-that-cannot-swap":
        monkeypatch.setattr(guest_folders, "_swap", lambda *_: -1)
    (mine / "elsewhere/kept").mkdir(parents=True)
    _ = (mine / "elsewhere/kept/note").write_text("mine")
    up = "../" * name.count("/")
    link(mine, name, f"{STATE}/elsewhere/kept" if through == "container-path" else f"{up}elsewhere/kept/")
    _ = (mine / MARKER).write_text("generation")

    put_back_guest_folders(mine, container_kept=container_kept)

    assert contents(mine) == {f"{name}/note": "mine", MARKER: "generation"}


@pytest.mark.parametrize("name", OWN_FOLDERS)
@pytest.mark.parametrize("target", ["other-agent", "container"])
def test_a_link_that_leads_out_goes_with_the_container_it_belonged_to(mine: Path, name: str, target: str):
    up = "../" * (name.count("/") + 1)
    link(mine, name, f"{up}theirs/{name}" if target == "other-agent" else "/home/node/somewhere")
    before, theirs = contents(mine), contents(mine.parent / "theirs")

    put_back_guest_folders(mine, container_kept=True)
    assert contents(mine) == before

    put_back_guest_folders(mine)
    assert contents(mine) == {}
    assert contents(mine.parent / "theirs") == theirs


@pytest.mark.parametrize(
    ("name", "target"),
    [
        ("credentials", "workspace"),
        ("credentials", "."),
        ("state", "agents/main"),
        ("agents/main/agent", "../../skills"),
        ("workspace", "workspace/inner"),
        ("workspace", "other-link"),
        ("workspace", "report.txt"),
        ("workspace", "missing"),
        ("workspace", "missing/../kept"),
        ("workspace", "../mine/kept"),
        ("workspace", STATE),
    ],
)
def test_a_link_never_takes_a_folder_that_has_its_own_place(mine: Path, name: str, target: str):
    for folder in ("workspace", "skills", "agents/main", "kept"):
        if folder != name:
            (mine / folder).mkdir(parents=True)
            _ = (mine / folder / "note").write_text(folder)
    _ = (mine / "report.txt").write_text("report")
    link(mine, "other-link", "kept")
    before = contents(mine)
    link(mine, name, target)

    put_back_guest_folders(mine)

    assert contents(mine) == before
    assert not (mine / name).is_symlink()


@pytest.mark.parametrize("container_kept", [True, False])
@pytest.mark.parametrize("name", OWN_FOLDERS)
def test_a_file_in_place_of_a_folder_is_kept_aside(mine: Path, name: str, container_kept: bool):
    (mine / name).parent.mkdir(parents=True, exist_ok=True)
    _ = (mine / name).write_text("mine")

    put_back_guest_folders(mine, container_kept=container_kept)

    assert not (mine / name).exists()
    ((aside, text),) = contents(mine).items()
    assert text == "mine"
    assert aside.startswith(".maraclaw-displaced-")
    assert aside.endswith(name.lstrip(".").replace("/", "-"))


@pytest.mark.parametrize("target", ["/home/node/somewhere", None])
def test_storage_restores_a_workspace_whose_files_are_out_of_reach(mine: Path, target: str | None):
    """Were the marker kept, the mirror would take every file for deleted by the guest and delete it in storage."""
    _ = (mine / MARKER).write_text("generation")
    if target is None:
        _ = (mine / "workspace").write_text("no folder")
    else:
        link(mine, "workspace", target)

    put_back_guest_folders(mine, container_kept=True)
    assert (mine / MARKER).exists() is (target is not None)

    put_back_guest_folders(mine)
    assert not (mine / MARKER).exists()


def test_folders_in_their_place_and_a_missing_agent_folder_are_left_alone(mine: Path):
    for name in OWN_FOLDERS:
        (mine / name).mkdir(parents=True, exist_ok=True)
        _ = (mine / name / "note").write_text(name)
    link(mine, "skills", "workspace")
    _ = (mine / MARKER).write_text("generation")
    before = contents(mine)

    put_back_guest_folders(mine)
    put_back_guest_folders(mine.parent / "no-such-agent")

    assert contents(mine) == before


def test_a_folder_that_cannot_be_moved_back_keeps_its_link(mine: Path, monkeypatch: pytest.MonkeyPatch):
    (mine / "elsewhere").mkdir()
    link(mine, "workspace", "elsewhere")
    link(mine, "state", "/home/node/somewhere")

    def refuse(*_: object, **__: object) -> None:
        raise PermissionError("the guest's folder")

    monkeypatch.setattr(guest_folders, "_swap", lambda *_: -1)
    monkeypatch.setattr(os, "rename", refuse)

    put_back_guest_folders(mine)

    assert (mine / "workspace").readlink() == Path("elsewhere")
    assert not (mine / "state").is_symlink()


def test_a_folder_is_never_without_a_way_to_it_whenever_the_engine_ends(mine: Path, monkeypatch: pytest.MonkeyPatch):
    (mine / "elsewhere").mkdir()
    _ = (mine / "elsewhere/note").write_text("mine")
    link(mine, "state", f"{STATE}/elsewhere")
    unlink = os.unlink

    def ends(name: str, *, dir_fd: int) -> None:
        unlink(name, dir_fd=dir_fd)
        raise KeyboardInterrupt

    with monkeypatch.context() as broken:
        broken.setattr(os, "unlink", ends)
        with pytest.raises(KeyboardInterrupt):
            put_back_guest_folders(mine, container_kept=True)
    put_back_guest_folders(mine)

    assert contents(mine) == {"state/note": "mine"}


@pytest.mark.skipif(os.geteuid() == 0, reason="root needs no rights")
@pytest.mark.parametrize("container_kept", [True, False])
def test_the_engine_gets_back_the_rights_a_guest_took_from_it(mine: Path, container_kept: bool):
    engine = ("openclaw.json", "state/openclaw.sqlite", "state/openclaw.sqlite-wal", AGENT_DB)
    for name in OWN_FOLDERS:
        (mine / name).mkdir(parents=True)
    for name in (*engine, "workspace/private"):
        _ = (mine / name).write_text("mine")
        (mine / name).chmod(0)
    (mine / "credentials").chmod(0o2750)
    for name in ("agents/main/agent", "agents/main", "agents", "state", "workspace"):
        (mine / name).chmod(0)
    mine.chmod(0)

    put_back_guest_folders(mine, container_kept=container_kept)

    for name in engine:
        with (mine / name).open("r+") as file:
            assert file.read() == "mine"
    _ = (mine / "agents/main/agent/new").write_text("written")
    assert (mine / "credentials").stat().st_mode & 0o7777 == 0o2750
    assert (mine / "workspace/private").stat().st_mode & 0o7777 == 0


def test_a_folder_behind_a_second_link_out_stays_with_the_container(mine: Path):
    """What the first link leads to is inside, but only in the container is there a folder.

    The link leads straight there then: what else the guest has in its folder can be gone before that one is copied.
    """
    link(mine, "workspace", "/home/node/ws")
    link(mine, "state", "workspace/st")
    link(mine, "credentials", "box/logins")
    link(mine, "box", "../box")

    links = put_back_guest_folders(mine, container_kept=True)

    assert [str(path) for path in links] == ["workspace", "credentials", "state"]
    assert contents(mine) == {
        "box": "../box",
        "credentials": "/home/node/box/logins",
        "state": "/home/node/ws/st",
        "workspace": "/home/node/ws",
    }


@pytest.mark.parametrize("name", ["state", "agents/main"])
def test_a_folder_behind_links_that_stay_inside_is_moved_back(mine: Path, name: str):
    """However many there are: the engine has the folder, so it needs no copy of Docker."""
    (mine / "elsewhere/kept").mkdir(parents=True)
    _ = (mine / "elsewhere/kept/note").write_text("mine")
    link(mine, name, f"{STATE}/other-link/kept")
    link(mine, "other-link", "one-more")
    link(mine, "one-more", "elsewhere")

    assert put_back_guest_folders(mine, container_kept=True) == []

    assert contents(mine) == {f"{name}/note": "mine", "other-link": "one-more", "one-more": "elsewhere"}


@pytest.mark.parametrize(
    "links",
    [
        {"workspace": "box", "state": "box/st"},
        {"workspace": "box", "state": "workspace/st"},
        {"workspace": "box", "state": "credentials/st", "credentials": "workspace"},
    ],
)
def test_a_folder_in_one_that_is_moved_back_is_moved_out_of_it(mine: Path, links: dict[str, str]):
    (mine / "box/st").mkdir(parents=True)
    _ = (mine / "box/st/note").write_text("history")
    for name, target in links.items():
        link(mine, name, target)

    assert put_back_guest_folders(mine, container_kept=True) == []

    assert contents(mine) == {"state/note": "history"}


def test_a_link_in_a_folder_that_is_moved_back_leads_where_it_did(mine: Path):
    """It counts from the place of that folder, which is another one afterwards."""
    for folder in ("a/b/ag", "a/b/m"):
        (mine / folder).mkdir(parents=True)
    _ = (mine / "a/b/m/note").write_text("messages")
    link(mine, "a/b/ag/main", "../m")
    link(mine, "a/b/m/agent", "../../../../agent")
    link(mine, "agents", "a/b/ag")

    links = put_back_guest_folders(mine, container_kept=True)

    assert [str(path) for path in links] == ["agents/main/agent"]
    assert contents(mine) == {"agents/main/note": "messages", "agents/main/agent": "/home/node/agent"}


def test_the_way_to_a_folder_takes_few_open_files_however_deep_it_is(mine: Path):
    deep = "/".join("d" * 300)
    (mine / deep / "st").mkdir(parents=True)
    _ = (mine / deep / "st/note").write_text("history")
    link(mine, "state", f"{deep}/st")

    with few_open_files():
        assert put_back_guest_folders(mine, container_kept=True) == []

    assert (mine / "state/note").read_text() == "history"


@pytest.mark.skipif(os.geteuid() == 0, reason="root needs no rights")
@pytest.mark.parametrize("closed", ["box", "box/st"])
def test_a_folder_the_engine_has_no_rights_on_is_moved_back_too(mine: Path, closed: str):
    (mine / "box/st").mkdir(parents=True)
    _ = (mine / "box/st/note").write_text("history")
    link(mine, "state", "box/st")
    (mine / closed).chmod(0)

    assert put_back_guest_folders(mine, container_kept=True) == []

    assert contents(mine) == {"state/note": "history"}


def test_a_link_that_the_host_fails_to_read_counts_as_one_that_leads_out(mine: Path, monkeypatch: pytest.MonkeyPatch):
    """Nobody knows then what only the container has."""
    link(mine, "state", "/home/node/somewhere")
    fault = errno.EMFILE

    def fails(*_: object, **__: object) -> str:
        raise OSError(fault, os.strerror(fault))

    with monkeypatch.context() as broken:
        broken.setattr(os, "readlink", fails)
        assert [str(path) for path in put_back_guest_folders(mine, container_kept=True)] == ["state"]
        assert put_back_guest_folders(mine) == []

    assert (mine / "state").is_symlink()


def put_back_but_for(mine: Path, monkeypatch: pytest.MonkeyPatch, name: str, copied: Copied | None = None) -> None:
    """Put the folders back while the host fails at ``name``."""
    put_back = guest_folders._put_back

    def fails(agent_dir: Path, path: PurePosixPath, *given: Any, **named: Any) -> bool:
        if str(path) == name:
            raise OSError(errno.EIO, os.strerror(errno.EIO))
        return put_back(agent_dir, path, *given, **named)

    with monkeypatch.context() as broken:
        broken.setattr(guest_folders, "_put_back", fails)
        _ = put_back_guest_folders(mine, container_kept=True, copied=copied)


def test_a_full_disk_leaves_the_link_to_a_folder_that_cannot_be_moved_back(mine: Path, monkeypatch: pytest.MonkeyPatch):
    """Without the link nothing leads to the folder any more."""
    (mine / "elsewhere").mkdir()
    link(mine, "state", "elsewhere")

    def swap(*_: object) -> int:
        ctypes.set_errno(errno.ENOSPC)
        return -1

    def full(*_: object, **__: object) -> None:
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    with monkeypatch.context() as broken:
        broken.setattr(guest_folders, "_swap", swap)
        broken.setattr(os, "rename", full)
        broken.setattr(os, "symlink", full)
        assert [str(path) for path in put_back_guest_folders(mine, container_kept=True)] == ["state"]

    assert (mine / "state").readlink() == Path("elsewhere")


@pytest.mark.parametrize(
    ("link_to", "note", "after"),
    [
        ("../../../../m", None, {"agents/main": "/home/node/m"}),
        ("../m", "a/b/m/note", {"agents/main/note": "mine"}),
        ("../ag/m", "a/b/ag/m/note", {"agents/main/note": "mine"}),
        ("..", "a/b/note", {"agents/main/note": "mine"}),
    ],
    ids=["out", "beside", "inside", "above"],
)
def test_a_link_in_a_folder_that_is_moved_back_leads_there_also_when_the_host_fails_after_the_move(
    mine: Path, monkeypatch: pytest.MonkeyPatch, link_to: str, note: str | None, after: dict[str, str]
):
    """It counts from the old place of that folder, which the next try does not know."""
    link(mine, "a/b/ag/main", link_to)
    link(mine, "agents", "a/b/ag")
    if note is not None:
        (mine / note).parent.mkdir(parents=True, exist_ok=True)
        _ = (mine / note).write_text("mine")

    put_back_but_for(mine, monkeypatch, "agents/main")
    assert not (mine / "agents").is_symlink()
    _ = put_back_guest_folders(mine, container_kept=True)

    assert contents(mine) == after


def test_a_link_in_a_folder_that_stays_in_its_place_leads_where_the_guest_had_it_lead(mine: Path):
    """``agents/main`` leads through it, but the folder is that of ``state``."""
    (mine / "state/real").mkdir(parents=True)
    link(mine, "state/main", "real")
    link(mine, "agents", "state")

    assert put_back_guest_folders(mine, container_kept=True) == []

    assert (mine / "state/main").readlink() == Path("real")


def test_a_link_to_the_folder_itself_leads_into_the_container_also_when_the_host_fails_after_the_move(
    mine: Path, monkeypatch: pytest.MonkeyPatch
):
    """``agents`` came in the copy of another folder, and has its messages only once. The container has them twice."""
    (mine / "copy/ag/agent").mkdir(parents=True)
    _ = (mine / "copy/ag/agent/note").write_text("messages")
    link(mine, "copy/ag/main", ".")
    link(mine, "workspace", "copy")
    link(mine, "agents", "/opt/ag")

    copied = Copied(PurePosixPath("workspace"), "copy", PurePosixPath("/opt"), "")
    put_back_but_for(mine, monkeypatch, "agents/main", copied)
    _ = put_back_guest_folders(mine, container_kept=True)

    assert contents(mine) == {"agents/agent/note": "messages", "agents/main": "/opt/ag"}


@pytest.mark.parametrize("container_kept", [True, False])
@pytest.mark.parametrize("hidden", ["main", "state"])
def test_no_folder_is_moved_while_the_host_hides_a_link_that_can_lead_through_it(
    mine: Path, monkeypatch: pytest.MonkeyPatch, hidden: str, container_kept: bool
):
    """A link in that folder counts from where it is, and one from elsewhere leads there."""
    (mine / "a/b/ag/st").mkdir(parents=True)
    _ = (mine / "a/b/ag/st/note").write_text("mine")
    link(mine, "a/b/ag/main", "../../../../m")
    link(mine, "agents", "a/b/ag")
    link(mine, "state", "a/b/ag/st")
    before, readlink, faults = contents(mine), os.readlink, [OSError(errno.EIO, os.strerror(errno.EIO))]

    def fails_once(path: str, *, dir_fd: int | None = None) -> str:
        if path == hidden and faults:
            raise faults.pop()
        return readlink(path, dir_fd=dir_fd)

    with monkeypatch.context() as broken:
        broken.setattr(os, "readlink", fails_once)
        _ = put_back_guest_folders(mine, container_kept=container_kept)
    assert contents(mine) == before
    _ = put_back_guest_folders(mine, container_kept=container_kept)

    outside = {"agents/main": "/home/node/m"} if container_kept else {}
    assert contents(mine) == {"state/note": "mine"} | outside


def test_no_folder_is_moved_after_one_that_the_host_failed_to_move(mine: Path, monkeypatch: pytest.MonkeyPatch):
    """Both links can lead to the same folder, which belongs to the first of them."""
    (mine / "x/m/agent").mkdir(parents=True)
    _ = (mine / "x/m/agent/note").write_text("mine")
    link(mine, "agents/main", "../x/m")
    link(mine, "state", "x/m/agent")
    before, swap, faults = contents(mine), guest_folders._swap, [errno.EIO]

    def fails_once(*given: object) -> int:
        if faults:
            ctypes.set_errno(faults.pop())
            return -1
        return int(swap(*given))

    monkeypatch.setattr(guest_folders, "_swap", fails_once)

    _ = put_back_guest_folders(mine, container_kept=True)
    assert contents(mine) == before
    _ = put_back_guest_folders(mine, container_kept=True)

    assert contents(mine) == {"agents/main/agent/note": "mine"}


@pytest.mark.skipif(os.geteuid() == 0, reason="root needs no rights")
def test_a_fault_of_the_host_at_the_agents_folder_itself_is_raised_while_the_container_is_kept(
    mine: Path, monkeypatch: pytest.MonkeyPatch
):
    """The guest took the rights on it away, so the engine sees nothing in it, and the container would go."""
    link(mine, "state", "/home/node/somewhere")
    mine.chmod(0)

    def fails(*_: object, **__: object) -> None:
        raise OSError(errno.EIO, os.strerror(errno.EIO))

    with monkeypatch.context() as broken:
        broken.setattr(os, "chmod", fails)
        with pytest.raises(OSError):
            _ = put_back_guest_folders(mine, container_kept=True)

    assert [str(path) for path in put_back_guest_folders(mine, container_kept=True)] == ["state"]
