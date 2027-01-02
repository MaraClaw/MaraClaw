"""A path a member or an agent names stays under that agent's own prefix, however it is spelled."""

import uuid
from collections.abc import Callable
from itertools import product
from pathlib import Path

import pytest
from fastapi import HTTPException

from app.api import files
from app.services import agent_tools, agent_workspace, workspace_collaboration
from app.services.agent_tool_exec import workspace as workspace_tools, workspace_temp
from app.services.agent_tool_exec.registry import ToolArguments
from app.services.file_storage_paths import member_path
from app.services.storage_runtime.local import LocalStorageBackend
from app.services.storage_runtime.utils import normalize_storage_key
from app.services.workspace_collaboration import normalize_workspace_path
from test_files_api_storage import make_agent, make_user
from test_workspace_move_conflicts import Effects, _free_workspace_locks, effects

__all__ = ["_free_workspace_locks", "effects"]

AGENT, OTHER, TENANT = uuid.UUID(int=1), uuid.UUID(int=2), str(uuid.UUID(int=3))
SEGMENTS = ("", ".", "..", " ", ".. ", " ..", ". ", "x", "x ", " x", "..\u3000", "enterprise_info")
SPELLINGS = [
    separator.join(parts)
    for length in (1, 2, 3, 4)
    for parts in product(SEGMENTS, repeat=length)
    for separator in "/\\"
]


@pytest.mark.parametrize("normalize", [normalize_storage_key, normalize_workspace_path, member_path])
def test_a_normalized_path_means_the_same_behind_a_prefix(normalize: Callable[[str], str]):
    moved = [
        path
        for path in SPELLINGS
        if (relative := normalize(path)) != normalize(relative)
        or normalize_storage_key(f"{AGENT}/{relative}") != (f"{AGENT}/{relative}" if relative else str(AGENT))
    ]

    assert moved == []


def test_no_path_a_tool_is_given_leaves_the_agent_or_its_company():
    roots = (str(AGENT), f"enterprise_info_{TENANT}")
    keys = {path: agent_tools._tool_storage_key(AGENT, path, TENANT)[0] for path in SPELLINGS}

    assert {path: key for path, key in keys.items() if key.partition("/")[0] not in roots} == {}


@pytest.mark.parametrize("tenant", [None, ""])
def test_no_path_a_tool_is_given_leaves_an_agent_without_a_company(tenant: str | None):
    keys = {path: agent_tools._tool_storage_key(AGENT, path, tenant)[0] for path in SPELLINGS}

    assert {path: key for path, key in keys.items() if key.partition("/")[0] != str(AGENT)} == {}


@pytest.fixture
async def disk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, effects: Effects) -> Path:
    """Two agents on one local store: the tools and routes under test act for the first."""
    storage = LocalStorageBackend(str(tmp_path))
    for key in (f"{AGENT}/soul.md", f"{AGENT}/workspace/mine.md", f"{OTHER}/workspace/theirs.md"):
        await storage.write_bytes(key, b"words")
    for module in (workspace_collaboration, workspace_temp, agent_workspace):
        monkeypatch.setattr(module, "get_storage_backend", lambda: storage)

    async def no_lock(*, agent_id: uuid.UUID, path: str) -> None:
        del agent_id, path

    monkeypatch.setattr(workspace_collaboration, "get_active_lock", no_lock)
    return tmp_path


def held(root: Path) -> list[str]:
    return sorted(str(path.relative_to(root)) for path in root.rglob("*") if path.is_file())


@pytest.mark.parametrize("path", [".. /", "../.. /", "workspace/../.. /", "..\u3000/", "soul.md /", "soul.md\u00a0/"])
async def test_the_delete_tool_removes_nothing_for_a_padded_path(disk: Path, path: str):
    before = held(disk)

    answer = await workspace_tools._execute_workspace_mutation(
        "delete_file", {"path": path}, agent_id=AGENT, session_id=None
    )

    assert answer.startswith("❌ ")
    assert held(disk) == before


async def test_a_padded_name_is_the_same_file_when_it_is_moved(disk: Path):
    before = held(disk)

    answer = await workspace_tools._execute_workspace_mutation(
        "move_file",
        {"source_path": "workspace/mine.md /", "destination_path": "workspace/mine.md", "overwrite": True},
        agent_id=AGENT,
        session_id=None,
    )

    assert answer == "❌ Source and destination are the same"
    assert held(disk) == before


@pytest.mark.parametrize("path", ["", "/", ".", "workspace/..", "workspace/.. / /"])
async def test_the_delete_route_never_removes_the_whole_agent_folder(
    disk: Path, monkeypatch: pytest.MonkeyPatch, path: str
):
    user = make_user()

    async def manage(_user: object, _agent_id: uuid.UUID) -> object:
        return make_agent(AGENT, user.id)

    monkeypatch.setattr(files, "_require_agent_file_delete_access", manage)
    before = held(disk)

    with pytest.raises(HTTPException) as refused:
        _ = await files.delete_file(agent_id=AGENT, path=path, current_user=user)

    assert refused.value.status_code in (400, 404)
    assert held(disk) == before


@pytest.fixture
def planted(disk: Path) -> Path:
    """A folder whose guest named entries so that their storage keys, read again, lead somewhere else."""
    folder = disk / str(AGENT) / "workspace" / "x"
    climb = "..\\..\\..\\"
    (folder / f"{climb}{OTHER}").mkdir(parents=True)
    for name in (f"{climb}{OTHER}\\workspace\\theirs.md", "plain.md ", "plain.md", " lead.md", ".. "):
        _ = (folder / name).write_bytes(b"guest")
    return folder


async def test_a_listing_leaves_out_a_name_that_its_key_cannot_say(disk: Path, planted: Path):
    storage, key = LocalStorageBackend(str(disk)), planted.relative_to(disk).as_posix()
    (planted / " ").mkdir()  # its key read again is the folder itself, which a walk would list without end

    entries = await storage.list_dir(key)
    page = await storage.list_dir_page(key, limit=10)

    assert sorted(entry.name for entry in entries) == [" lead.md", ".. ", "plain.md"]
    assert sorted(entry.name for entry in page.entries) == [" lead.md", ".. ", "plain.md"]
    assert page.has_more is False
    assert [await storage.read_bytes(entry.key) for entry in entries] == [b"guest"] * 3


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("delete_file", {"path": "workspace/x"}),
        ("move_file", {"source_path": "workspace/x", "destination_path": "workspace/y"}),
    ],
)
async def test_a_folder_tool_touches_no_other_agent_through_a_name_the_guest_chose(
    disk: Path, planted: Path, tool: str, arguments: ToolArguments
):
    answer = await workspace_tools._execute_workspace_mutation(tool, arguments, agent_id=AGENT, session_id=None)

    assert held(disk / str(OTHER)) == ["workspace/theirs.md"]
    assert answer.startswith("✅ ")
    assert not (planted / "plain.md").exists()


async def test_a_tool_workspace_holds_no_other_agents_file_through_a_name_the_guest_chose(disk: Path, planted: Path):
    del planted
    workspace = await workspace_temp._prepare_temp_workspace(AGENT, paths=["workspace"])
    try:
        assert held(workspace.root) == [
            f"workspace/{name}" for name in ("mine.md", "x/ lead.md", "x/.. ", "x/plain.md")
        ]
    finally:
        workspace.cleanup()


@pytest.mark.parametrize(
    "skill", [f"../../{OTHER}/skills/planted", f"..\\..\\{OTHER}\\skills\\planted", "x/../../../.. /"]
)
async def test_a_skill_a_new_agent_starts_with_is_written_below_that_agent(disk: Path, skill: str):
    before = set(held(disk))

    await agent_workspace.write_missing_agent_files(AGENT, {f"skills/{skill}/SKILL.md": b"planted"})

    added = set(held(disk)) - before
    assert len(added) == 1
    assert added.pop().startswith(f"{AGENT}/")
