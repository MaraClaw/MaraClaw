"""The engine writes and reads an agent's folder beside its guest, so a link the guest plants there leads nowhere."""

import errno
import json
import os
from collections.abc import Callable
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException

from app.records.agent import AgentRecord
from app.services import agent_mcp_sync, guest_resource_config
from app.services.agent_manager import _GuestModels, agent_manager
from app.services.agent_tool_exec import tasks_tool
from app.services.openclaw_gateway_config import ensure_gateway_token, prepare_native_gateway_files
from app.services.openclaw_keys import write_gateway_api_key
from guest_config_fakes import (
    HAND_OFF_FILES,
    STALE_XAI,
    STATE_DATABASE,
    act_before_open,
    api_key_model,
    guest_root,
    subscription_model,
    write_auth_store,
)

__all__ = ["guest_root"]

AGENT, OTHER = UUID(int=1), UUID(int=2)
GUEST = AgentRecord(id=AGENT, name="A", creator_id=uuid4())
OPUS = api_key_model("opus")  # one row: its sealed key is part of the fingerprint of the config written last
OWNED_FILES = (".maraclaw-gateway-key", ".openclaw-gateway-token", ".maraclaw-rpc.mjs")
OTHER_CONFIG = json.dumps({"mcp": {"servers": {"theirs": {"url": "https://mcp.test", "headers": {"k": "secret"}}}}})


@pytest.fixture
def mine(guest_root: Path) -> Path:
    """The first agent's empty folder, beside the folder of an agent of another company."""
    theirs = guest_root / str(OTHER)
    for name in ("soul.md", "tasks.json", ".openclaw/notes.md", *OWNED_FILES, *HAND_OFF_FILES):
        (theirs / name).parent.mkdir(parents=True, exist_ok=True)
        _ = (theirs / name).write_text("theirs")
    _ = (theirs / "openclaw.json").write_text(OTHER_CONFIG)
    write_auth_store(theirs, {"version": 1, "profiles": {"xai:default": STALE_XAI}})
    folder = guest_root / str(AGENT)
    folder.mkdir()
    return folder


def files(folder: Path) -> dict[str, bytes]:
    return {
        path.relative_to(folder).as_posix(): path.read_bytes()
        for path in sorted(folder.rglob("*"))
        if path.is_file() and not path.is_symlink()
    }


def plant(mine: Path, name: str) -> dict[str, bytes]:
    """Link ``name`` in the first agent's folder to the same name in the other's; the other's files as they are now."""
    link = mine / name
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(Path(*[".."] * len(Path(name).parts), str(OTHER), name))
    assert link.exists()
    return files(mine.parent / str(OTHER))


def test_the_config_write_goes_through_no_name_the_guest_can_plant(mine: Path):
    _ = (mine / "openclaw.json.tmp").symlink_to(f"../{OTHER}/soul.md")
    before = files(mine.parent / str(OTHER))

    path = agent_manager.write_guest_config(GUEST, primary=api_key_model("opus"))

    assert path is not None
    assert "anthropic/opus" in path.read_text()
    assert files(mine.parent / str(OTHER)) == before


WRITES: tuple[Callable[[Path], object], ...] = (
    lambda _folder: agent_manager.write_guest_config(GUEST, primary=OPUS),
    lambda folder: agent_manager._install_guest_config(GUEST, _GuestModels(OPUS, None), folder),
)


@pytest.mark.parametrize("write", WRITES, ids=["push", "start"])
@pytest.mark.parametrize("known", [False, True])
def test_a_link_at_the_config_is_replaced_by_the_agents_own(mine: Path, write: Callable[[Path], object], known: bool):
    if known:
        _ = agent_manager.write_guest_config(GUEST, primary=OPUS)
        (mine / "openclaw.json").unlink()
    before = plant(mine, "openclaw.json")
    owner = (mine / "openclaw.json").lstat()

    _ = write(mine)

    written = (mine / "openclaw.json").lstat()
    config = files(mine)["openclaw.json"].decode()
    assert "anthropic/opus" in config
    assert "secret" not in config
    assert (written.st_uid, written.st_gid) == (owner.st_uid, owner.st_gid)
    assert written.st_mode & 0o022 == 0
    assert files(mine.parent / str(OTHER)) == before


def put_folder(mine: Path, name: str, *, note: bool = True) -> None:
    """A folder of the guest's own in place of a file of the engine's, with a note in it unless it is empty."""
    (mine / name).unlink(missing_ok=True)
    (mine / name).mkdir(parents=True)
    if note:
        _ = (mine / name / "note").write_text("kept")


@pytest.mark.parametrize("write", WRITES, ids=["push", "start"])
@pytest.mark.parametrize("known", [False, True])
def test_a_folder_at_the_config_makes_way_for_the_config_and_is_kept(
    mine: Path, write: Callable[[Path], object], known: bool
):
    if known:
        _ = agent_manager.write_guest_config(GUEST, primary=OPUS)
    put_folder(mine, "openclaw.json")

    agent_manager._rehearse_guest_state(GUEST, _GuestModels(OPUS, None))
    assert (mine / "openclaw.json/note").exists()
    _ = write(mine)

    assert "anthropic/opus" in (mine / "openclaw.json").read_text()
    assert (mine / "openclaw.json").stat().st_mode & 0o022 == 0
    ((aside, note),) = [(name, text) for name, text in files(mine).items() if name.endswith("/note")]
    assert aside.startswith(".maraclaw-displaced-")
    assert note == b"kept"


@pytest.mark.parametrize("name", [*OWNED_FILES, *HAND_OFF_FILES])
@pytest.mark.parametrize("what", ["folder", "empty-folder", "pipe"])
def test_nothing_the_guest_puts_at_a_file_only_the_engine_writes_stops_the_engine(mine: Path, name: str, what: str):
    if what == "pipe":
        (mine / name).parent.mkdir(parents=True, exist_ok=True)
        os.mkfifo(mine / name)
    else:
        put_folder(mine, name, note=what == "folder")

    write_gateway_api_key(GUEST, "oc-mine")
    token = ensure_gateway_token(mine)
    _ = prepare_native_gateway_files(mine)
    agent_manager._sync_guest_oauth(mine, {"xai"}, subscription_model())

    assert (mine / ".maraclaw-gateway-key").read_text() == "oc-mine"
    assert (mine / ".openclaw-gateway-token").read_text() == token
    assert all((mine / written).is_file() for written in (*OWNED_FILES, *HAND_OFF_FILES))
    aside = [path for path in mine.iterdir() if path.name.startswith(".maraclaw-displaced-")]
    assert len(aside) == (0 if what == "empty-folder" else 1)
    if what == "folder":
        assert (aside[0] / "note").read_text() == "kept"


def test_a_rehearsal_reads_no_config_through_a_link_and_leaves_it(mine: Path):
    before = plant(mine, "openclaw.json")

    agent_manager._rehearse_guest_state(GUEST, _GuestModels(api_key_model("opus"), None))

    assert (mine / "openclaw.json").is_symlink()
    assert files(mine.parent / str(OTHER)) == before


@pytest.mark.parametrize("through", ["push", "recovery"])
@pytest.mark.parametrize("what", ["link", "folder"])
async def test_replacing_what_is_at_the_config_brings_the_saved_mcp_servers_back(
    mine: Path, monkeypatch: pytest.MonkeyPatch, what: str, through: str
):
    saved = {"url": "https://saved.test/sse", "transport": "sse"}
    monkeypatch.setattr(agent_mcp_sync, "desired_servers", AsyncMock(return_value={"saved": saved}))
    before = files(mine.parent / str(OTHER))
    _ = plant(mine, "openclaw.json") if what == "link" else put_folder(mine, "openclaw.json")

    if through == "push":
        _ = await agent_manager.write_guest_config_async(GUEST, primary=api_key_model("opus"))
    else:
        await agent_mcp_sync.restore_existing_guest(agent_manager, GUEST)

    config = json.loads(files(mine)["openclaw.json"])
    assert config["mcp"]["servers"] == {"saved": saved}
    assert (mine / "openclaw.json").stat().st_mode & 0o777 == 0o600
    assert files(mine.parent / str(OTHER)) == before


@pytest.mark.parametrize("what", ["link", "folder", "nothing"])
async def test_a_resumed_guest_without_saved_mcp_servers_gets_its_config_back(
    mine: Path, monkeypatch: pytest.MonkeyPatch, what: str
):
    monkeypatch.setattr(agent_mcp_sync, "desired_servers", AsyncMock(return_value={}))
    if what == "folder":
        put_folder(mine, "openclaw.json")
    elif what == "link":
        _ = plant(mine, "openclaw.json")

    await agent_mcp_sync.restore_existing_guest(agent_manager, GUEST)

    assert (mine / "openclaw.json").is_symlink() is False
    assert (mine / "openclaw.json").is_file()


UNREADABLE = {
    "comment": b'{"gateway": {}, // OpenClaw reads this\n}',
    "cut-short": b'{"mcp": {"servers": ',
    "empty": b"",
    "not-text": b"\xff\xfe{}",
    "list": b"[]",
    "server-that-is-no-object": b'{"mcp": {"servers": {"a": 3}}}',
    "not-a-number": b'{"plugins": {"slots": {"x": NaN}}}',
    "endless-number-the-platform-replaces": b'{"gateway": {"port": 1e999}}',
    "too-large": b"{" + b" " * 65536 + b"}",
}


@pytest.fixture(params=UNREADABLE)
def unreadable(mine: Path, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> bytes:
    """What the guest wrote at the config's place, which the engine cannot read."""
    if request.param == "too-large":
        monkeypatch.setattr(guest_resource_config, "_MAX_CONFIG_BYTES", 65536)
    _ = (mine / "openclaw.json").write_bytes(UNREADABLE[request.param])
    return UNREADABLE[request.param]


def displaced(mine: Path) -> list[bytes]:
    return [content for name, content in files(mine).items() if name.startswith(".maraclaw-displaced-")]


def test_a_new_guest_gets_a_new_config_in_place_of_one_the_engine_cannot_read(mine: Path, unreadable: bytes):
    agent_manager._rehearse_guest_state(GUEST, _GuestModels(OPUS, None))
    assert files(mine) == {"openclaw.json": unreadable}

    lacks_servers = agent_manager._install_guest_config(GUEST, _GuestModels(OPUS, None), mine)

    assert lacks_servers
    assert json.loads(files(mine)["openclaw.json"])["agents"]["defaults"]["model"]["primary"] == "anthropic/opus"
    assert displaced(mine) == [unreadable]


@pytest.mark.parametrize("saved", [{}, {"saved": {"url": "https://saved.test/sse", "transport": "sse"}}])
async def test_a_resumed_guest_gets_a_new_config_in_place_of_one_the_engine_cannot_read(
    mine: Path, unreadable: bytes, monkeypatch: pytest.MonkeyPatch, saved: dict[str, object]
):
    monkeypatch.setattr(agent_mcp_sync, "desired_servers", AsyncMock(return_value=saved))

    guest_resource_config.set_unreadable_config_aside(mine / "openclaw.json")
    await agent_mcp_sync.restore_existing_guest(agent_manager, GUEST)

    assert json.loads(files(mine)["openclaw.json"]).get("mcp", {}).get("servers", {}) == saved
    assert displaced(mine) == [unreadable]


@pytest.mark.parametrize("running", [True, False])
async def test_a_config_is_not_taken_from_a_guest_that_may_be_writing_it(
    mine: Path, monkeypatch: pytest.MonkeyPatch, running: bool
):
    monkeypatch.setattr(agent_mcp_sync, "desired_servers", AsyncMock(return_value={"mine": None}))
    _ = (mine / "openclaw.json").write_bytes(UNREADABLE["cut-short"])

    with pytest.raises(HTTPException, match="mcp_config_invalid"):
        await agent_mcp_sync.restore_existing_guest(agent_manager, GUEST, running=running)

    assert files(mine) == {"openclaw.json": UNREADABLE["cut-short"]}


def test_a_config_the_disk_does_not_give_stays_where_it_is(mine: Path, monkeypatch: pytest.MonkeyPatch):
    _ = (mine / "openclaw.json").write_text("{}")

    def fail(_root: Path, _name: str, _limit: int) -> bytes:
        raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(guest_resource_config, "read_guest_file", fail)

    with pytest.raises(OSError, match="Input/output error"):
        guest_resource_config.set_unreadable_config_aside(mine / "openclaw.json")

    assert files(mine) == {"openclaw.json": b"{}"}


@pytest.mark.parametrize(
    "entry", [{"transport": "websocket"}, {"command": "npx", "url": "https://both.test"}, {"command": ["npx"]}]
)
async def test_a_server_of_the_guests_own_that_the_engine_does_not_know_stops_no_start(
    mine: Path, monkeypatch: pytest.MonkeyPatch, entry: dict[str, object]
):
    saved = {"url": "https://saved.test/sse", "transport": "sse"}
    monkeypatch.setattr(agent_mcp_sync, "desired_servers", AsyncMock(return_value={"saved": saved}))
    _ = (mine / "openclaw.json").write_text(json.dumps({"mcp": {"servers": {"own": entry, "__proto__": {}}}}))

    await agent_mcp_sync.restore_existing_guest(agent_manager, GUEST)

    assert json.loads(files(mine)["openclaw.json"])["mcp"]["servers"] == {"own": entry, "__proto__": {}, "saved": saved}


async def test_the_secrets_of_saved_mcp_servers_are_private_from_the_moment_they_are_published(
    mine: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(agent_mcp_sync, "desired_servers", AsyncMock(return_value={"mine": {"url": "https://a.test"}}))
    _ = (mine / "openclaw.json").write_text("{}")
    (mine / "openclaw.json").chmod(0o644)
    published: list[int] = []
    replace = os.replace

    def record(source: str, name: str, *, src_dir_fd: int, dst_dir_fd: int) -> None:
        published.append(os.stat(source, dir_fd=src_dir_fd).st_mode & 0o777)
        replace(source, name, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    monkeypatch.setattr(os, "replace", record)

    assert await agent_mcp_sync.sync_mcp_config(AGENT, mine / "openclaw.json") is True

    assert published == [0o600]
    assert "https://a.test" in files(mine)["openclaw.json"].decode()


async def test_mcp_servers_saved_while_a_link_is_at_the_config_wait_for_the_next_write(
    mine: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(agent_mcp_sync, "desired_servers", AsyncMock(return_value={"theirs": None}))
    before = plant(mine, "openclaw.json")

    assert await agent_mcp_sync.sync_mcp_config(AGENT, mine / "openclaw.json") is False

    assert (mine / "openclaw.json").is_symlink()
    assert files(mine.parent / str(OTHER)) == before


async def test_a_link_put_at_the_config_after_it_was_checked_copies_no_servers_of_another_agent(
    mine: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(agent_mcp_sync, "desired_servers", AsyncMock(return_value={"mine": {"url": "https://a.test"}}))
    _ = (mine / "openclaw.json").write_text("{}")

    def swap() -> None:
        (mine / "openclaw.json").unlink()
        _ = plant(mine, "openclaw.json")

    act_before_open(monkeypatch, "openclaw.json", swap)

    with pytest.raises(HTTPException, match="mcp_config_unavailable"):
        _ = await agent_mcp_sync.sync_mcp_config(AGENT, mine / "openclaw.json")

    assert (mine / "openclaw.json").is_symlink()
    assert files(mine) == {}


@pytest.mark.parametrize("planted", [".openclaw", ".openclaw/workspace", "workspace"])
def test_the_workspace_folders_are_never_made_in_another_agents_folder(mine: Path, planted: str):
    (mine.parent / str(OTHER) / "workspace").mkdir()
    (mine.parent / str(OTHER) / ".openclaw/workspace").symlink_to("../workspace")
    before = plant(mine, planted)
    (mine.parent / str(OTHER) / ".openclaw/workspace").unlink()

    agent_manager._ensure_openclaw_workspace_layout(mine)

    assert (mine / planted).is_symlink()
    assert not (mine.parent / str(OTHER) / ".openclaw/workspace").is_symlink()
    assert files(mine.parent / str(OTHER)) == before


@pytest.mark.parametrize("name", ["credentials", "agents", "agents/main/agent"])
def test_a_login_is_never_written_into_another_agents_folder(mine: Path, name: str):
    before = plant(mine, name)

    with pytest.raises(OSError, match=r"symbolic links|directory"):
        agent_manager._sync_guest_oauth(mine, {"xai"}, subscription_model())

    assert files(mine.parent / str(OTHER)) == before


@pytest.mark.parametrize("name", HAND_OFF_FILES)
def test_a_link_at_a_login_file_is_replaced_by_the_login(mine: Path, name: str):
    before = plant(mine, name)

    agent_manager._sync_guest_oauth(mine, {"xai"}, subscription_model())

    assert sorted(files(mine)) == sorted(HAND_OFF_FILES)
    assert "theirs" not in files(mine)[name].decode()
    assert files(mine.parent / str(OTHER)) == before


def test_the_hand_off_files_of_another_agent_are_neither_seen_nor_removed(mine: Path):
    _ = plant(mine, "credentials")
    before = plant(mine, "agents")

    assert not agent_manager._handoff_files_exist(mine)
    agent_manager._remove_oauth_handoff(mine)

    assert files(mine.parent / str(OTHER)) == before


@pytest.mark.parametrize(
    ("linked", "left"),
    [
        ("agents", HAND_OFF_FILES[1]),
        ("agents/main/agent", HAND_OFF_FILES[1]),
        (HAND_OFF_FILES[0], HAND_OFF_FILES[1]),
        ("credentials", HAND_OFF_FILES[0]),
    ],
)
def test_a_link_at_one_hand_off_file_does_not_keep_the_other_beside_the_gateway(mine: Path, linked: str, left: str):
    before = plant(mine, linked)
    (mine / left).parent.mkdir(parents=True, exist_ok=True)
    _ = (mine / left).write_text("mine")

    agent_manager._remove_oauth_handoff(mine)

    assert not (mine / left).exists()
    assert files(mine.parent / str(OTHER)) == before


@pytest.mark.parametrize("name", ["state", STATE_DATABASE])
def test_the_logins_another_agent_stores_are_not_read(mine: Path, name: str):
    _ = plant(mine, name)

    assert agent_manager._stored_logins(mine) == {}


@pytest.mark.parametrize("name", OWNED_FILES)
def test_a_link_at_a_file_only_the_engine_writes_is_replaced_and_never_followed(mine: Path, name: str):
    before = plant(mine, name)

    write_gateway_api_key(GUEST, "oc-mine")
    token = ensure_gateway_token(mine)
    _ = prepare_native_gateway_files(mine)

    written = files(mine)
    assert sorted(written) == sorted(OWNED_FILES)
    assert written[".maraclaw-gateway-key"] == b"oc-mine"
    assert written[".openclaw-gateway-token"].decode() == token == ensure_gateway_token(mine)
    assert token != "theirs"
    assert b"theirs" not in written[".maraclaw-rpc.mjs"]
    assert {(mine / owned).lstat().st_mode & 0o777 for owned in OWNED_FILES} == {0o600}
    assert files(mine.parent / str(OTHER)) == before


def test_a_new_gateway_key_replaces_the_old_one_and_is_private(mine: Path):
    (mine / ".maraclaw-gateway-key").write_text("oc-a-much-longer-old-key")
    (mine / ".maraclaw-gateway-key").chmod(0o644)

    write_gateway_api_key(GUEST, " oc-mine\n")

    assert (mine / ".maraclaw-gateway-key").read_text() == "oc-mine"
    assert (mine / ".maraclaw-gateway-key").stat().st_mode & 0o777 == 0o600


async def test_a_task_list_is_never_written_into_another_agents_file(mine: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(tasks_tool.task_dao, "list_for_agent", AsyncMock(return_value=[]))
    before = plant(mine, "tasks.json")

    await tasks_tool._sync_tasks_to_file(AGENT, mine)

    assert files(mine.parent / str(OTHER)) == before
