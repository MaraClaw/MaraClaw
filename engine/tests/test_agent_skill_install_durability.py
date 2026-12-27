from __future__ import annotations

import hashlib
import os
import shutil
import tracemalloc
import uuid
from collections.abc import Callable
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from tests.skill_http_fakes import GitHubTree, WireReply, WireRequest, WireServer, json_reply, skill_pools, zip_bytes
from tests.skill_replacement_fixtures import (
    EVENTS,
    NEW,
    OLD,
    STORAGE_EVENTS,
    ProcessDied,
    World,
    behind_legacy_fallback,
    boundaries,
    boundary_ids,
    interrupt_replacement,
    make_world,
    replacement,
    save_as_editor,
    settled_version,
    tree,
)
from tests.test_redis_cache import FakeRedis

from agent_deletion_fixtures import deletion_scenario
from app.api import files as files_api, skills
from app.core import redis_cache
from app.services import agent_context, agent_context_cache, agent_manager, agent_tools, skill_provider, skill_transport
from app.services.agent_tool_exec import clawhub
from app.services.skill_archive import fetch_clawhub_skill_archive
from app.services.skill_provider import SkillFilePayload, fetch_clawhub_skill_meta, fetch_github_directory
from app.services.skill_transport import SkillDownloadRefused
from app.services.storage_runtime import facade, skill_journal, skill_local
from app.services.storage_runtime.base import ConditionalWriteResult, StorageBackend, StorageSnapshot, WriteCondition
from app.services.storage_runtime.local import LocalStorageBackend
from app.services.storage_runtime.local_contained import MAX_DEPTH
from app.services.storage_runtime.skill_install import install_agent_skill
from app.services.storage_runtime.skill_journal import Journal, SkillFilesConflictError
from app.services.storage_runtime.skill_local import fingerprint
from app.services.storage_runtime.skill_replacement import replace_skill_folder
from guest_config_fakes import act_before_open
from managed_storage_fixtures import StorageWorld, quota_world

__all__ = ["deletion_scenario", "quota_world"]

SKILL = "---\nname: reporting\ndescription: Generate reports\n---\n# Reporting\n"
FILES: list[SkillFilePayload] = [
    {"path": "SKILL.md", "content": SKILL},
    {"path": "scripts/report.py", "content": "print('report')\n"},
    {"path": "references/schema.json", "content": '{"version":2}\n'},
]


def _fetchers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_tools, "_get_agent_tenant_id", AsyncMock(return_value="tenant"))
    monkeypatch.setattr(skills, "_get_clawhub_key", AsyncMock(return_value="key"))
    monkeypatch.setattr(skills, "_fetch_clawhub_skill_meta", AsyncMock(return_value=({}, "https://clawhub.test")))
    monkeypatch.setattr(skills, "_fetch_clawhub_skill_archive", AsyncMock(return_value=(FILES, "https://clawhub.test")))


def _environment(monkeypatch: pytest.MonkeyPatch, backend: LocalStorageBackend, guest_root: Path) -> None:
    monkeypatch.setattr(facade, "_storage_backend", backend)
    monkeypatch.setattr(agent_manager.settings, "STORAGE_LOCAL_ROOT", str(guest_root))
    monkeypatch.setattr(agent_context_cache, "_ttl", lambda: 0)
    _fetchers(monkeypatch)


@pytest.fixture
def storage(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> LocalStorageBackend:
    backend = LocalStorageBackend(str(tmp_path / "durable"))
    _environment(monkeypatch, backend, tmp_path / "live")
    return backend


async def _seed(storage: StorageBackend, agent_id: uuid.UUID, ws: Path) -> None:
    for path, content in {"SKILL.md": SKILL + "old instructions\n", "scripts/old.py": "old script"}.items():
        await storage.write_text(f"{agent_id}/skills/reporting/{path}", content)
        target = ws / "skills" / "reporting" / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)


def _tree(path: Path) -> dict[str, bytes]:
    return {file.relative_to(path).as_posix(): file.read_bytes() for file in path.rglob("*") if file.is_file()}


@pytest.mark.parametrize("fresh_host", [False, True])
async def test_install_survives_storage_rehydration(
    storage: LocalStorageBackend, tmp_path: Path, fresh_host: bool
) -> None:
    # Given an old durable skill and its materialized guest copy.
    agent_id = uuid.uuid4()
    ws = tmp_path / "live" / str(agent_id)
    await _seed(storage, agent_id, ws)

    # When the tool installs a complete replacement and startup rehydrates it.
    result = await clawhub._install_skill(agent_id, ws, {"source": "reporting"})
    if fresh_host:
        shutil.rmtree(ws)
    manager = agent_manager.AgentManager.__new__(agent_manager.AgentManager)
    await manager._materialize_agent_dir(agent_id)

    # Then every payload file survives, obsolete files disappear, and discovery sees it.
    assert result.startswith("✅")
    expected = {file["path"]: file["content"].encode() for file in FILES}
    assert _tree(ws / "skills" / "reporting") == expected
    assert _tree(Path(storage.root) / str(agent_id) / "skills" / "reporting") == expected
    index = await agent_context._load_skills_index(agent_id)
    assert "skills/reporting/SKILL.md" in index


async def test_a_skills_folder_linked_to_another_agents_is_refused(
    storage: LocalStorageBackend, tmp_path: Path
) -> None:
    agent_id, other_id = uuid.uuid4(), uuid.uuid4()
    ws, theirs = tmp_path / "live" / str(agent_id), tmp_path / "live" / str(other_id)
    await _seed(storage, other_id, theirs)
    ws.mkdir()
    (ws / "skills").symlink_to(f"../{other_id}/skills")
    before = _tree(theirs), _tree(Path(storage.root))

    result = await clawhub._install_skill(agent_id, ws, {"source": "reporting"})

    assert result.startswith("❌")
    assert (_tree(theirs), _tree(Path(storage.root))) == before


async def test_a_link_put_at_the_skills_folder_during_an_install_leads_into_no_other_agent(
    monkeypatch: pytest.MonkeyPatch, storage: LocalStorageBackend, tmp_path: Path
) -> None:
    agent_id, other_id = uuid.uuid4(), uuid.uuid4()
    ws, theirs = tmp_path / "live" / str(agent_id), tmp_path / "live" / str(other_id)
    (ws / "skills").mkdir(parents=True)
    (theirs / "skills").mkdir(parents=True)
    create = storage.create_bytes_if_absent

    async def create_while_the_guest_swaps(key: str, data: bytes, **kwargs: Any) -> ConditionalWriteResult:
        if not (ws / "skills").is_symlink():
            (ws / "skills").rename(ws / "moved")
            (ws / "skills").symlink_to(f"../{other_id}/skills")
        return await create(key, data, **kwargs)

    monkeypatch.setattr(storage, "create_bytes_if_absent", create_while_the_guest_swaps)

    result = await clawhub._install_skill(agent_id, ws, {"source": "reporting"})

    assert (ws / "skills").is_symlink()
    assert _tree(theirs) == {}
    assert result.startswith("❌")
    assert _tree(Path(storage.root)) == {}


async def test_a_skills_folder_the_guest_moved_within_its_own_tree_still_takes_an_install(
    storage: LocalStorageBackend, tmp_path: Path
) -> None:
    agent_id = uuid.uuid4()
    ws = tmp_path / "live" / str(agent_id)
    (ws / "workspace" / "skills").mkdir(parents=True)
    (ws / "skills").symlink_to("workspace/skills")

    result = await clawhub._install_skill(agent_id, ws, {"source": "reporting"})

    assert result.startswith("✅")
    assert _tree(ws / "workspace/skills/reporting") == {file["path"]: file["content"].encode() for file in FILES}


@pytest.mark.parametrize("swapped", ["SKILL.md", "scripts", "scripts/old.py"])
def test_the_digest_of_a_guests_skill_reads_nothing_through_a_link_put_there_while_it_runs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, swapped: str
) -> None:
    def digest(outside: bytes) -> str | None:
        """Of one skill, when the guest swaps `swapped` for a link just before the engine opens it."""
        world = tmp_path / outside.decode()
        mine, theirs = world / "mine", world / "theirs"
        for skill, content in ((mine, b"the guest's own"), (theirs, outside)):
            (skill / "scripts").mkdir(parents=True)
            _ = (skill / "SKILL.md").write_bytes(content)
            _ = (skill / "scripts/old.py").write_bytes(content)

        def swap() -> None:
            (mine / swapped).rename(world / "moved")
            (mine / swapped).symlink_to(theirs / swapped)

        act_before_open(monkeypatch, Path(swapped).name, swap)
        found = fingerprint(world, mine)
        assert (mine / swapped).is_symlink()
        return found

    assert digest(b"one") == digest(b"two")


@pytest.mark.parametrize("when", ["before", "during"])
def test_the_digest_of_a_guests_skill_never_leaves_the_agents_folder(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, when: str
) -> None:
    mine, theirs = tmp_path / "mine", tmp_path / "theirs"
    for agent in (mine, theirs):
        (agent / "skills/reporting").mkdir(parents=True)
        _ = (agent / "skills/reporting/SKILL.md").write_text(SKILL)

    def swap() -> None:
        (mine / "skills").rename(mine / "moved")
        (mine / "skills").symlink_to(theirs / "skills")

    if when == "before":
        swap()
    else:
        act_before_open(monkeypatch, "skills", swap)

    with pytest.raises(SkillFilesConflictError):
        _ = fingerprint(mine, mine / "skills/reporting")
    assert (mine / "skills").is_symlink()


def test_the_digest_of_a_guests_skill_gives_up_on_folders_nested_too_deep(tmp_path: Path) -> None:
    (tmp_path / "skill" / "/".join(["d"] * (MAX_DEPTH + 1))).mkdir(parents=True)

    with pytest.raises(SkillFilesConflictError, match="nested deeper"):
        _ = fingerprint(tmp_path, tmp_path / "skill")


def test_a_skills_link_to_a_folder_nested_too_deep_is_refused(tmp_path: Path) -> None:
    deep = tmp_path / "/".join(["d"] * (MAX_DEPTH + 1))
    (deep / "reporting").mkdir(parents=True)
    (tmp_path / "skills").symlink_to(deep)
    folder, journal = tmp_path / "skills/reporting", Journal(tmp_path, "reporting")

    with pytest.raises(SkillFilesConflictError, match="nested deeper"):
        _ = fingerprint(tmp_path, folder)
    with pytest.raises(SkillFilesConflictError, match="nested deeper"), skill_local._skills_folder(folder, journal):
        pytest.fail("the folder was opened")


def test_the_digest_kept_in_a_journal_is_the_same_after_an_upgrade(tmp_path: Path) -> None:
    folder = tmp_path / "skill"
    (folder / "docs").mkdir(parents=True)
    _ = (folder / "SKILL.md").write_bytes(b"# Skill")
    for name, target in {"a": "./SKILL.md", "b": "docs/", "c": "docs//gone"}.items():
        (folder / name).symlink_to(target)
    lines = [
        "\0dir",
        f"/SKILL.md\0file\0{len(b'# Skill')}\0{hashlib.sha256(b'# Skill').hexdigest()}",
        "/a\0link\0SKILL.md",
        "/b\0link\0docs",
        "/c\0link\0docs/gone",
        "/docs\0dir",
    ]

    assert fingerprint(tmp_path, folder) == hashlib.sha256("".join(f"{line}\n" for line in lines).encode()).hexdigest()


def test_the_digest_of_a_guests_skill_takes_a_link_that_is_no_text(tmp_path: Path) -> None:
    (tmp_path / "skill").mkdir()
    digests: set[str | None] = set()
    for target in (b"\xff", b"\xfe"):
        (tmp_path / "skill/link").symlink_to(os.fsdecode(target))
        digests.add(fingerprint(tmp_path, tmp_path / "skill"))
        (tmp_path / "skill/link").unlink()
    assert len(digests) == 2


def test_the_digest_of_a_guests_skill_gives_up_on_more_bytes_than_a_workspace_holds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(skill_local, "_MAX_DIGESTED_BYTES", 10, raising=False)
    (tmp_path / "skill").mkdir()
    _ = (tmp_path / "skill/one").write_bytes(b"123456")
    _ = (tmp_path / "skill/two").write_bytes(b"1234")
    whole = fingerprint(tmp_path, tmp_path / "skill")
    _ = (tmp_path / "skill/two").write_bytes(b"12345")

    with pytest.raises(SkillFilesConflictError, match="exceeds 10 bytes"):
        _ = fingerprint(tmp_path, tmp_path / "skill")
    assert whole is not None


def test_a_skill_folder_grown_past_comparing_goes_back_to_the_guest(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    folder, journal = tmp_path / "agent/skills/reporting", Journal(tmp_path / "agent", "reporting")
    folder.mkdir(parents=True)
    _ = (folder / "SKILL.md").write_text(SKILL)
    planned = fingerprint(journal.agent_dir, folder)
    journal.reset()
    journal.stage({"SKILL.md": b"new"})
    monkeypatch.setattr(skill_local, "_MAX_DIGESTED_BYTES", 1)

    with pytest.raises(SkillFilesConflictError):
        skill_local.publish(folder, journal, planned)

    assert _tree(folder) == {"SKILL.md": SKILL.encode()}
    assert not journal.aside.exists()


async def test_storage_failure_preserves_old_skill(
    monkeypatch: pytest.MonkeyPatch, storage: LocalStorageBackend, tmp_path: Path
) -> None:
    # Given a working skill and a provider that fails after one successful write.
    agent_id = uuid.uuid4()
    ws = tmp_path / "live" / str(agent_id)
    await _seed(storage, agent_id, ws)
    before = _tree(ws / "skills" / "reporting")
    create = storage.create_bytes_if_absent
    failed = False

    async def fail_once(key: str, data: bytes, content_type: str | None = None) -> ConditionalWriteResult:
        nonlocal failed
        if key.endswith("references/schema.json") and not failed:
            failed = True
            raise OSError("provider unavailable")
        return await create(key, data, content_type)

    monkeypatch.setattr(storage, "create_bytes_if_absent", fail_once)

    # When publication cannot finish.
    result = await clawhub._install_skill(agent_id, ws, {"source": "reporting"})

    # Then neither the active guest copy nor the durable copy changes.
    assert result.startswith("❌")
    assert _tree(ws / "skills" / "reporting") == before
    assert _tree(Path(storage.root) / str(agent_id) / "skills" / "reporting") == before


async def test_staging_failure_preserves_old_skill(
    monkeypatch: pytest.MonkeyPatch, storage: LocalStorageBackend, tmp_path: Path
) -> None:
    # Given a working skill and a local write failure on an auxiliary file.
    agent_id = uuid.uuid4()
    ws = tmp_path / "live" / str(agent_id)
    await _seed(storage, agent_id, ws)
    before = _tree(ws / "skills" / "reporting")
    original = Path.mkdir

    def fail_mkdir(path: Path, mode: int = 0o777, parents: bool = False, exist_ok: bool = False) -> None:
        if path.name == "references":
            raise OSError("disk full")
        original(path, mode, parents, exist_ok)

    monkeypatch.setattr(Path, "mkdir", fail_mkdir)

    # When local staging cannot finish.
    result = await clawhub._install_skill(agent_id, ws, {"source": "reporting"})

    # Then the old skill remains complete in both locations.
    assert result.startswith("❌")
    assert _tree(ws / "skills" / "reporting") == before
    assert _tree(Path(storage.root) / str(agent_id) / "skills" / "reporting") == before


@pytest.mark.parametrize(
    "payload",
    [
        [{"path": "README.md", "content": "not a skill"}],
        [{"path": "SKILL.md", "content": ""}],
        [{"path": "SKILL.md", "content": "---\nname: [broken\n---\n"}],
        [{"path": "SKILL.md", "content": "---\nname: reporting\ndescription: ''\n---\n"}],
        [*FILES, {"path": "../../../escape.txt", "content": "unsafe"}],
        [*FILES, {"path": "/absolute.txt", "content": "unsafe"}],
        [*FILES, {"path": "..\\escape.txt", "content": "unsafe"}],
        [*FILES, {"path": "SKILL.md", "content": "duplicate"}],
        [*FILES, {"path": "scripts", "content": "file conflicts with folder"}],
    ],
    ids=[
        "missing-entry",
        "empty-entry",
        "bad-yaml",
        "blank-description",
        "traversal",
        "absolute",
        "backslash",
        "duplicate",
        "collision",
    ],
)
async def test_invalid_payload_never_replaces_working_skill(
    monkeypatch: pytest.MonkeyPatch, storage: LocalStorageBackend, payload: list[SkillFilePayload]
) -> None:
    # Given an invalid provider payload and a previously installed skill.
    agent_id = uuid.uuid4()
    ws = storage.root.parent / "live" / str(agent_id)
    await _seed(storage, agent_id, ws)
    before = _tree(ws / "skills" / "reporting")
    monkeypatch.setattr(
        skills, "_fetch_clawhub_skill_archive", AsyncMock(return_value=(payload, "https://clawhub.test"))
    )

    # When the invalid replacement is installed.
    result = await clawhub._install_skill(agent_id, ws, {"source": "reporting"})

    # Then failure is reported without publishing any portion of the payload.
    assert result.startswith("❌")
    assert _tree(ws / "skills" / "reporting") == before
    assert _tree(Path(storage.root) / str(agent_id) / "skills" / "reporting") == before


@pytest.mark.parametrize("fails", [False, True])
async def test_install_supports_storage_sharing_guest_tree(
    monkeypatch: pytest.MonkeyPatch, storage: LocalStorageBackend, fails: bool
) -> None:
    # Given local storage that is also the active guest state directory.
    agent_id = uuid.uuid4()
    ws = storage.root / str(agent_id)
    await _seed(storage, agent_id, ws)
    before = _tree(ws / "skills" / "reporting")
    create = storage.create_bytes_if_absent
    failed = False

    async def fail_once(key: str, data: bytes, content_type: str | None = None) -> ConditionalWriteResult:
        nonlocal failed
        if fails and key.endswith("references/schema.json") and not failed:
            failed = True
            raise OSError("disk unavailable")
        return await create(key, data, content_type)

    monkeypatch.setattr(storage, "create_bytes_if_absent", fail_once)

    # When the skill is installed through the same physical storage tree.
    result = await clawhub._install_skill(agent_id, ws, {"source": "reporting"})

    # Then success publishes the full tree, and failure preserves the prior tree.
    assert result.startswith("❌" if fails else "✅")
    expected = before if fails else {file["path"]: file["content"].encode() for file in FILES}
    assert _tree(ws / "skills" / "reporting") == expected


async def test_success_invalidates_cached_skills_index(
    monkeypatch: pytest.MonkeyPatch, storage: LocalStorageBackend, tmp_path: Path
) -> None:
    # Given a cached skills index at the current version.
    agent_id = uuid.uuid4()
    client = FakeRedis()
    monkeypatch.setattr(agent_context_cache, "_ttl", lambda: 60)
    monkeypatch.setattr(agent_context_cache, "get_cache_redis", AsyncMock(return_value=client))
    monkeypatch.setattr(redis_cache, "_client", AsyncMock(return_value=client))
    _, observed = await agent_context_cache.read_cached_text(agent_id, "skills")
    await agent_context_cache.set_cached_text(agent_id, "skills", "cached-index", observed_ver=observed)
    assert await agent_context_cache.get_cached_text(agent_id, "skills") == "cached-index"

    # When a complete skill is installed.
    result = await clawhub._install_skill(agent_id, tmp_path / "live" / str(agent_id), {"source": "reporting"})

    # Then stale fills cannot replace the invalidated index.
    assert result.startswith("✅")
    _, current = await agent_context_cache.read_cached_text(agent_id, "skills")
    assert current
    assert current != observed
    await agent_context_cache.set_cached_text(agent_id, "skills", "stale-index", observed_ver=observed)
    assert await agent_context_cache.read_cached_text(agent_id, "skills") == (None, current)


def _clawhub(archive: bytes) -> Callable[[WireRequest], WireReply]:
    def reply(request: WireRequest) -> WireReply:
        if request.path.endswith("/v1/download"):
            return WireReply(200, archive, {"Content-Type": "application/zip"})
        return json_reply({"skill": {"displayName": "Reporting"}, "owner": {"handle": "acme"}})

    return reply


def _real_downloads(monkeypatch: pytest.MonkeyPatch, provider: WireServer) -> None:
    monkeypatch.setattr(skills, "_fetch_clawhub_skill_meta", fetch_clawhub_skill_meta)
    monkeypatch.setattr(skills, "_fetch_clawhub_skill_archive", fetch_clawhub_skill_archive)
    monkeypatch.setattr(skills, "_fetch_github_directory", fetch_github_directory)
    monkeypatch.setattr(skills, "_get_github_token", AsyncMock(return_value="gh-token"))
    monkeypatch.setattr(skill_provider, "CLAWHUB_BASE", f"{provider.origin}/api")
    monkeypatch.setattr(skill_provider, "CLAWHUB_MIRROR_BASE", f"{provider.origin}/mirror/api")
    monkeypatch.setattr(skill_provider, "GITHUB_API", provider.origin)


async def test_download_budget_refusal_never_replaces_working_skill(
    monkeypatch: pytest.MonkeyPatch, storage: LocalStorageBackend, tmp_path: Path
) -> None:
    # Given a working skill and a replacement archive larger than the install's download budget.
    monkeypatch.setattr(skill_transport, "MAX_DOWNLOAD_BYTES", 4_096)
    agent_id = uuid.uuid4()
    ws = tmp_path / "live" / str(agent_id)
    await _seed(storage, agent_id, ws)
    before = _tree(ws / "skills" / "reporting")
    archive = zip_bytes({**{file["path"]: file["content"] for file in FILES}, "../padding.bin": "p" * 10_000})

    async with WireServer(_clawhub(archive)) as provider, skill_pools():
        _real_downloads(monkeypatch, provider)

        # When the agent tool installs it.
        result = await clawhub._install_skill(agent_id, ws, {"source": "reporting"})

    # Then the tool reports its install error with the size-limit status and neither copy changes.
    assert result.startswith("❌ Install failed: 413:")
    assert _tree(ws / "skills" / "reporting") == before
    assert _tree(Path(storage.root) / str(agent_id) / "skills" / "reporting") == before


@pytest.mark.parametrize(
    ("route", "limit", "value", "status"),
    [
        ("import-from-url", "MAX_DOWNLOAD_REQUESTS", 3, 413),
        ("import-from-clawhub", "DOWNLOAD_SECONDS", 0.0, 504),
    ],
)
async def test_refused_workspace_import_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
    storage: LocalStorageBackend,
    route: str,
    limit: str,
    value: float,
    status: int,
) -> None:
    # Given a working skill and a workspace import whose download does not fit its budget.
    monkeypatch.setattr(skill_transport, limit, value)
    agent_id = uuid.uuid4()
    await _seed(storage, agent_id, storage.root.parent / "live" / str(agent_id))
    durable = Path(storage.root) / str(agent_id) / "skills" / "reporting"
    before = _tree(durable)
    agent = SimpleNamespace(id=agent_id, tenant_id=None)
    user: Any = SimpleNamespace(id=uuid.uuid4(), tenant_id=None, role="member")
    authority = AsyncMock()
    monkeypatch.setattr(files_api, "check_agent_access", AsyncMock(return_value=(agent, "manage")))
    monkeypatch.setattr(files_api, "_fresh_agent_authority", authority)
    monkeypatch.setattr(files_api, "connection_ctx", nullcontext)
    tree = GitHubTree("", {file["path"]: file["content"] for file in FILES})
    clawhub_reply = _clawhub(zip_bytes({file["path"]: file["content"] for file in FILES}))

    def reply(request: WireRequest) -> WireReply:
        return tree.respond(request) if request.path.startswith("/repos/") else clawhub_reply(request)

    async with WireServer(reply) as provider, skill_pools():
        tree.origin = provider.origin
        _real_downloads(monkeypatch, provider)

        # When the workspace route imports it.
        async def run_import() -> None:
            if route == "import-from-url":
                url = "https://github.com/acme/skills/tree/main/skills/reporting"
                await files_api.agent_import_from_url(agent_id, files_api.UrlImportBody(url=url), user)
            else:
                await files_api.agent_import_from_clawhub(agent_id, files_api.ClawhubImportBody(slug="reporting"), user)

        with pytest.raises(SkillDownloadRefused) as raised:
            await run_import()
    # Then the route answers its size-limit or timeout status, and nothing was authorized for writing or written.
    assert raised.value.status_code == status
    authority.assert_not_awaited()
    assert _tree(durable) == before


async def _world(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, shared: bool = False, promote: bool | None = None
) -> World:
    world = await make_world(monkeypatch, tmp_path, shared=shared)
    if promote is not None:
        _ = behind_legacy_fallback(monkeypatch, world, promote=promote)
    _fetchers(monkeypatch)
    return world


async def _restart(agent_id: uuid.UUID) -> None:
    """A start of the guest on an engine that remembers nothing: the only inputs are the directories and storage."""
    await agent_manager.AgentManager.__new__(agent_manager.AgentManager)._materialize_agent_dir(agent_id)


async def _cached_index(monkeypatch: pytest.MonkeyPatch, agent_id: uuid.UUID) -> str:
    client = FakeRedis()
    monkeypatch.setattr(agent_context_cache, "_ttl", lambda: 60)
    monkeypatch.setattr(agent_context_cache, "get_cache_redis", AsyncMock(return_value=client))
    monkeypatch.setattr(redis_cache, "_client", AsyncMock(return_value=client))
    _, observed = await agent_context_cache.read_cached_text(agent_id, "skills")
    await agent_context_cache.set_cached_text(agent_id, "skills", "cached-index", observed_ver=observed)
    return observed


async def _cache_version(agent_id: uuid.UUID) -> str:
    return (await agent_context_cache.read_cached_text(agent_id, "skills"))[1]


def _unfinished(ws: Path) -> frozenset[str]:
    from app.services.storage_runtime.skill_journal import unfinished_skill_folders

    return unfinished_skill_folders(ws)


async def _settle(ws: Path) -> frozenset[str]:
    from app.services.storage_runtime.skill_replacement import settle_skill_replacements

    return await settle_skill_replacements(ws)


def _journal(ws: Path) -> Path:
    from app.services.storage_runtime.skill_journal import journal_dir

    return journal_dir(ws, "reporting")


@pytest.mark.parametrize(("event", "when"), boundaries(EVENTS), ids=boundary_ids(EVENTS))
async def test_a_restart_after_a_stop_at_any_boundary_finds_one_complete_version(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, event: int, when: str
) -> None:
    # Given an old skill and an install whose process stops at one boundary of its work, then a cached skills index.
    world = await _world(monkeypatch, tmp_path)
    await interrupt_replacement(world, event, when)
    observed = await _cached_index(monkeypatch, world.agent_id)

    # When the engine restarts with nothing in memory and the guest starts.
    await _restart(world.agent_id)

    # Then durable storage and the guest hold the same complete version: the old one while everything the engine
    # changed is provably its own, the new one once it was published or once a write may have landed unrecorded.
    expected = settled_version(event, when)
    assert tree(world.durable) == expected
    assert tree(world.guest) == expected

    # And the journal is released, the cached index was invalidated, and recovering again changes nothing.
    assert not _unfinished(world.ws)
    assert not _journal(world.ws).exists()
    assert await _cache_version(world.agent_id) != observed
    world.killer.counting = True
    done = list(world.killer.events)
    await _restart(world.agent_id)
    assert world.killer.events == done
    assert tree(world.guest) == expected


@pytest.mark.parametrize(("event", "when"), boundaries(STORAGE_EVENTS), ids=boundary_ids(STORAGE_EVENTS))
async def test_a_stop_while_storage_is_the_guest_tree_leaves_one_complete_version(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, event: int, when: str
) -> None:
    # Given local storage that is also the guest's directory, so its writes are the guest's files.
    world = await _world(monkeypatch, tmp_path, shared=True)
    await interrupt_replacement(world, event, when)

    # When the engine restarts and the guest starts.
    await _restart(world.agent_id)

    # Then the guest holds one complete version, the same one the other layout ends in, and nothing is left to settle.
    expected = settled_version(event, when)
    assert tree(world.guest) == expected
    assert not _unfinished(world.ws)
    done = list(world.killer.events)
    world.killer.counting = True
    await _restart(world.agent_id)
    assert world.killer.events == done


EDIT = b"changed by a teammate\n"


@pytest.mark.parametrize("interrupted", [False, True], ids=["live", "restart"])
async def test_s3_rollback_recognizes_its_own_rewrite_and_preserves_the_edit_that_refused_the_next(
    quota_world: StorageWorld, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interrupted: bool
) -> None:
    # Given a managed S3 folder and a teammate who edits the second file after the first rewrite.
    agent = await quota_world.agent()
    ws = tmp_path / str(agent)
    folder = ws / "skills" / "reporting"
    store = quota_world.backend
    monkeypatch.setattr(agent_context_cache, "_ttl", lambda: 0)
    await _seed(store, agent, ws)
    entry = quota_world.key(agent, "skills/reporting/SKILL.md")
    script = quota_world.key(agent, "skills/reporting/scripts/old.py")
    write = store.write_bytes_if_match

    async def race(
        key: str, data: bytes, *, condition: WriteCondition | None = None, content_type: str | None = None
    ) -> ConditionalWriteResult:
        if key == script:
            await store.write_bytes(script, EDIT)
        if interrupted and key == entry and data == OLD["SKILL.md"]:
            raise ProcessDied("before rollback")
        return await write(key, data, condition=condition, content_type=content_type)

    # When S3 refuses the stale write, the rollback runs either immediately or on the next start.
    with monkeypatch.context() as during:
        during.setattr(store, "write_bytes_if_match", race)
        with pytest.raises(ProcessDied if interrupted else SkillFilesConflictError):
            await replace_skill_folder(store, agent, folder, {"SKILL.md": NEW["SKILL.md"], "scripts/old.py": b"new"})
    assert not await _settle(ws)
    assert not await _settle(ws)

    # Then the recorded S3 version was rolled back exactly once; the edit and its charge remain.
    assert quota_world.stored(entry) == OLD["SKILL.md"]
    assert quota_world.stored(script) == EDIT
    assert quota_world.s3.state.count("PUT", entry) == 3
    assert await quota_world.usage(agent) == len(OLD["SKILL.md"]) + len(EDIT)
    assert tree(folder) == OLD
    assert not _journal(ws).exists()


@pytest.mark.parametrize(("event", "when"), boundaries(EVENTS), ids=boundary_ids(EVENTS))
async def test_an_edit_made_after_the_stop_is_never_overwritten(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, event: int, when: str
) -> None:
    # Given an install that stopped at one boundary, and a teammate who then edits SKILL.md in durable storage.
    world = await _world(monkeypatch, tmp_path)
    await interrupt_replacement(world, event, when)
    published = (event, when) == (EVENTS - 1, "after")
    await world.storage.write_bytes(f"{world.agent_id}/skills/reporting/SKILL.md", EDIT)

    # When the engine restarts and the guest starts.
    await _restart(world.agent_id)

    # Then the edit stays, and publication is blocked unless the new folder had already been published.
    assert (world.durable / "SKILL.md").read_bytes() == EDIT
    if published:
        assert not _unfinished(world.ws)
        assert tree(world.guest) == tree(world.durable)
        return
    assert _unfinished(world.ws) == {"reporting"}
    assert "SKILL.md" in (_journal(world.ws) / "blocked.json").read_text()
    # Everything the journal proves the engine wrote was put back; a write whose record was missing stays as found.
    kept = {path: data for path, data in OLD.items() if path != "SKILL.md"}
    if when == "after":
        match event:
            case 1:
                kept["scripts/report.py"] = NEW["scripts/report.py"]
            case 2:
                kept["references/schema.json"] = NEW["references/schema.json"]
            case 3:
                _ = kept.pop("scripts/old.py")
            case _:
                pass
    assert {path: data for path, data in tree(world.durable).items() if path != "SKILL.md"} == kept
    # The guest keeps the version it had, and a new install is refused, saying so differently from a failed download.
    assert tree(world.guest) == OLD
    result = await clawhub._install_skill(world.agent_id, world.ws, {"source": "reporting"})
    assert result.startswith("❌ Install blocked")
    assert (world.durable / "SKILL.md").read_bytes() == EDIT


async def test_an_editor_racing_the_install_keeps_their_edit_and_the_install_backs_out(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Given an editor who saves SKILL.md just before the installer replaces it.
    world = await _world(monkeypatch, tmp_path)
    key = f"{world.agent_id}/skills/reporting/SKILL.md"

    async def edit(when: str, label: str) -> None:
        if (when, label) == ("before", "put SKILL.md"):
            await LocalStorageBackend.write_bytes(world.storage, key, EDIT)

    world.killer.hook, world.killer.counting = edit, True

    # When the install runs.
    result = await clawhub._install_skill(world.agent_id, world.ws, {"source": "reporting"})

    # Then it reports the changed file, put everything else back, and left the edit alone.
    assert result.startswith("❌ Install failed")
    assert "SKILL.md" in result
    assert (world.durable / "SKILL.md").read_bytes() == EDIT
    assert {path: data for path, data in tree(world.durable).items() if path != "SKILL.md"} == {
        path: data for path, data in OLD.items() if path != "SKILL.md"
    }
    assert tree(world.guest) == OLD
    assert not _unfinished(world.ws)


async def test_the_previous_bytes_are_in_the_journal_before_the_first_remote_change(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Given an install that stops at the instant before its first remote change.
    world = await _world(monkeypatch, tmp_path)
    await interrupt_replacement(world, 0, "before")

    # Then everything that change could destroy is already on disk, outside both copies of the skill.
    journal = _journal(world.ws)
    kept = {file.read_bytes() for file in journal.rglob("*") if file.is_file()}
    assert set(OLD.values()) <= kept
    assert not journal.is_relative_to(world.ws)
    assert not journal.is_relative_to(Path(world.storage.root) / str(world.agent_id))


async def test_the_previous_tree_is_read_one_bounded_object_at_a_time(
    monkeypatch: pytest.MonkeyPatch, storage: LocalStorageBackend, tmp_path: Path
) -> None:
    # Given an old skill of many files, and a store that refuses any whole-object read.
    agent_id = uuid.uuid4()
    ws = tmp_path / "live" / str(agent_id)
    await _seed(storage, agent_id, ws)
    for number in range(8):
        await storage.write_text(f"{agent_id}/skills/reporting/references/old-{number}.md", f"old {number}")
    limits: list[int] = []
    snapshot = storage.read_snapshot_bounded

    async def bounded(key: str, max_bytes: int) -> StorageSnapshot:
        limits.append(max_bytes)
        return await snapshot(key, max_bytes)

    async def whole(key: str) -> bytes:
        raise AssertionError(f"{key} was read whole")

    monkeypatch.setattr(storage, "read_snapshot_bounded", bounded)
    monkeypatch.setattr(storage, "read_bytes", whole)

    # When the skill is replaced.
    result = await clawhub._install_skill(agent_id, ws, {"source": "reporting"})

    # Then every read of the previous tree was bounded by the size limit of one skill file.
    assert result.startswith("✅")
    assert limits
    assert max(limits) <= skill_provider.MAX_SKILL_SIZE


async def test_a_previous_file_too_large_to_back_up_refuses_the_replacement(
    storage: LocalStorageBackend, tmp_path: Path
) -> None:
    # Given an old skill folder that holds a file no journal backup could keep within the bound.
    agent_id = uuid.uuid4()
    ws = tmp_path / "live" / str(agent_id)
    await _seed(storage, agent_id, ws)
    await storage.write_bytes(
        f"{agent_id}/skills/reporting/references/dump.bin", b"x" * (skill_provider.MAX_SKILL_SIZE + 1)
    )
    before = _tree(Path(storage.root) / str(agent_id) / "skills" / "reporting")

    # When the skill is replaced.
    result = await clawhub._install_skill(agent_id, ws, {"source": "reporting"})

    # Then it is refused before anything changes, and nothing is left unfinished.
    assert result.startswith("❌ Install failed")
    assert "dump.bin" in result
    assert _tree(Path(storage.root) / str(agent_id) / "skills" / "reporting") == before
    assert not _unfinished(ws)


async def test_settling_a_replacement_of_many_large_files_never_holds_more_than_a_few_of_them(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Given an old skill of many large files, and an install that rewrote every one of them before its process stopped.
    world = await _world(monkeypatch, tmp_path)
    count, size = 40, 100_000
    for number in range(count):
        part = f"references/part-{number}.bin"
        await world.storage.write_bytes(f"{world.agent_id}/skills/reporting/{part}", bytes([number]) * size)
        (world.guest / part).parent.mkdir(parents=True, exist_ok=True)
        _ = (world.guest / part).write_bytes(bytes([number]) * size)
    old = tree(world.guest)
    files = {
        "SKILL.md": NEW["SKILL.md"],
        "scripts/old.py": b"new script",
        **{f"references/part-{number}.bin": bytes([255 - number]) * size for number in range(count)},
    }
    world.killer.die_at, world.killer.counting = (len(files), "before"), True
    with pytest.raises(ProcessDied):
        await replace_skill_folder(world.storage, world.agent_id, world.guest, files)
    world.killer.restore()

    # When the engine settles it, and the memory that takes is measured.
    tracemalloc.start()
    try:
        unsettled = await _settle(world.ws)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()

    # Then every file is back as it was, and the engine never held more than a quarter of their bytes at once.
    assert unsettled == frozenset()
    assert tree(world.durable) == old
    assert peak < count * size // 4, f"settling held {peak} bytes at once"


async def test_success_is_reported_only_after_the_new_skill_is_published_and_its_context_invalidated(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Given an old skill, a cached index, and a spy on the invalidation of the skills context.
    from app.services.storage_runtime import skill_replacement

    world = await _world(monkeypatch, tmp_path)
    observed = await _cached_index(monkeypatch, world.agent_id)
    invalidate = skill_replacement.invalidate_for_workspace_paths
    seen: list[tuple[dict[str, bytes], dict[str, bytes]]] = []

    async def spy(agent_id: uuid.UUID, *paths: str) -> None:
        seen.append((tree(world.durable), tree(world.guest)))
        await invalidate(agent_id, *paths)

    monkeypatch.setattr(skill_replacement, "invalidate_for_workspace_paths", spy)

    # When the skill is replaced.
    result = await clawhub._install_skill(world.agent_id, world.ws, {"source": "reporting"})

    # Then the invalidation ran once both copies were complete, before success was reported.
    assert result.startswith("✅")
    assert seen == [(NEW, NEW)]
    assert await _cache_version(world.agent_id) != observed
    assert not _unfinished(world.ws)


async def test_a_failed_invalidation_is_not_success_and_the_next_start_finishes_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Given a published install whose invalidation of the skills context fails.
    from app.services.storage_runtime import skill_replacement

    world = await _world(monkeypatch, tmp_path)
    observed = await _cached_index(monkeypatch, world.agent_id)
    invalidate = skill_replacement.invalidate_for_workspace_paths
    failing = AsyncMock(side_effect=ConnectionError("cache unavailable"))
    monkeypatch.setattr(skill_replacement, "invalidate_for_workspace_paths", failing)

    # When the tool installs the skill.
    result = await clawhub._install_skill(world.agent_id, world.ws, {"source": "reporting"})

    # Then it does not claim success, the new version stays published, and the journal waits for the invalidation.
    assert result.startswith("❌")
    assert tree(world.durable) == NEW
    assert tree(world.guest) == NEW
    assert _unfinished(world.ws) == {"reporting"}
    assert await _cache_version(world.agent_id) == observed

    # When the cache is back and the next start recovers.
    monkeypatch.setattr(skill_replacement, "invalidate_for_workspace_paths", invalidate)
    await _restart(world.agent_id)

    # Then the context is invalidated once and the journal is released with the new version in place.
    assert not _unfinished(world.ws)
    assert await _cache_version(world.agent_id) != observed
    assert tree(world.guest) == NEW


async def test_an_install_refuses_while_another_replacement_of_the_folder_is_running(
    monkeypatch: pytest.MonkeyPatch, storage: LocalStorageBackend, tmp_path: Path
) -> None:
    # Given a live replacement of the same folder that holds its journal.
    from app.services.storage_runtime.skill_journal import folder_guard

    agent_id = uuid.uuid4()
    ws = tmp_path / "live" / str(agent_id)
    await _seed(storage, agent_id, ws)
    before = _tree(ws / "skills" / "reporting")

    # When another install of that folder is asked for.
    async with folder_guard(ws, "reporting"):
        result = await clawhub._install_skill(agent_id, ws, {"source": "reporting"})

    # Then it is blocked, not failed, and nothing changed.
    assert result.startswith("❌ Install blocked")
    assert _tree(ws / "skills" / "reporting") == before


@pytest.mark.parametrize("when", ["before", "after"])
async def test_an_editor_who_saved_the_new_bytes_during_the_stop_is_kept_and_the_install_finishes_around_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, when: str
) -> None:
    # Given a stop around the first write, and an editor who then saves exactly the bytes the install would write.
    world = await _world(monkeypatch, tmp_path)
    await interrupt_replacement(world, 0, when)
    save_as_editor(world.durable / "SKILL.md", NEW["SKILL.md"])

    # When the engine restarts and the guest starts.
    stopped = len(world.killer.events)
    world.killer.counting = True
    await _restart(world.agent_id)

    # Then nothing proves who wrote that object, so the engine never touches it, and finishes the rest of the install.
    recovery = world.killer.events[stopped:]
    assert not any(label.endswith("SKILL.md") for label in recovery)
    assert recovery == [
        "create scripts/report.py",
        "create references/schema.json",
        "delete scripts/old.py",
        "rename aside",
        "publish",
    ]
    assert tree(world.durable) == NEW
    assert tree(world.guest) == NEW
    assert not _unfinished(world.ws)


async def test_only_the_recorded_version_proves_the_engine_wrote_an_object_not_its_bytes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Given a stop after the first write was recorded with the version it produced, and an editor who then saves the
    # very same bytes again, which makes a different version.
    world = await _world(monkeypatch, tmp_path)
    await interrupt_replacement(world, 1, "before")
    save_as_editor(world.durable / "SKILL.md", NEW["SKILL.md"])

    # When the engine restarts and the guest starts.
    stopped = len(world.killer.events)
    world.killer.counting = True
    await _restart(world.agent_id)

    # Then the object is not taken for the engine's own, so it is neither put back to the old bytes nor rewritten.
    assert not any(label.endswith("SKILL.md") for label in world.killer.events[stopped:])
    assert tree(world.durable) == NEW
    assert tree(world.guest) == NEW
    assert not _unfinished(world.ws)


async def test_a_new_object_deleted_after_the_stop_blocks_publication(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Given a stop right after the first write returned, and an editor who then deletes that object.
    world = await _world(monkeypatch, tmp_path)
    await interrupt_replacement(world, 0, "after")
    (world.durable / "SKILL.md").unlink()

    # When the engine restarts and the guest starts.
    await _restart(world.agent_id)

    # Then the folder stays unpublished with the evidence kept, the deletion stands, and the guest keeps its skill.
    assert _unfinished(world.ws) == {"reporting"}
    assert "SKILL.md" in (_journal(world.ws) / "blocked.json").read_text()
    assert not (world.durable / "SKILL.md").exists()
    assert (world.durable / "scripts" / "old.py").read_bytes() == OLD["scripts/old.py"]
    assert tree(world.guest) == OLD
    result = await clawhub._install_skill(world.agent_id, world.ws, {"source": "reporting"})
    assert result.startswith("❌ Install blocked")


async def test_a_removed_file_that_someone_created_again_is_not_overwritten_by_the_rollback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Given a stop after every storage change, and an editor who then creates the removed file again with new bytes.
    world = await _world(monkeypatch, tmp_path)
    await interrupt_replacement(world, 4, "before")
    mine = b"an editor's own old.py\n"
    await world.storage.write_bytes(f"{world.agent_id}/skills/reporting/scripts/old.py", mine)

    # When the engine restarts and the guest starts.
    await _restart(world.agent_id)

    # Then that file stays as the editor wrote it and blocks publication; every other change was put back.
    assert tree(world.durable) == {**OLD, "scripts/old.py": mine}
    assert tree(world.guest) == OLD
    assert _unfinished(world.ws) == {"reporting"}
    assert "scripts/old.py" in (_journal(world.ws) / "blocked.json").read_text()


async def test_a_local_edit_made_while_the_remote_files_change_is_never_swapped_away(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Given an install whose guest folder is edited inside the guest right after its first remote write.
    world = await _world(monkeypatch, tmp_path)
    edited = b"edited in the guest\n"

    async def edit_in_the_guest(when: str, label: str) -> None:
        if (when, label) == ("after", "put SKILL.md"):
            _ = (world.guest / "SKILL.md").write_bytes(edited)

    world.killer.hook, world.killer.counting = edit_in_the_guest, True

    # When the install runs to the point of publishing the guest folder.
    result = await clawhub._install_skill(world.agent_id, world.ws, {"source": "reporting"})

    # Then the folder is not swapped away: the install fails, the remote files are back, and the edit is still there.
    assert result.startswith("❌ Install failed")
    assert "skills/reporting" in result
    assert tree(world.guest) == {**OLD, "SKILL.md": edited}
    assert tree(world.durable) == OLD
    assert not _unfinished(world.ws)


async def test_a_local_edit_made_during_the_outage_keeps_the_guest_folder_and_blocks_the_unproven_write(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Given a stop right after the first write returned, and an edit inside the guest before the engine is back.
    world = await _world(monkeypatch, tmp_path)
    await interrupt_replacement(world, 0, "after")
    edited = b"edited in the guest\n"
    _ = (world.guest / "SKILL.md").write_bytes(edited)

    # When the engine repairs the folder.
    unsettled = await _settle(world.ws)

    # Then it will not finish the install over the edit: the guest keeps its folder and the journal keeps the evidence.
    assert unsettled == {"reporting"}
    assert tree(world.guest) == {**OLD, "SKILL.md": edited}
    assert "skills/reporting" in (_journal(world.ws) / "blocked.json").read_text()
    assert (world.durable / "scripts" / "old.py").read_bytes() == OLD["scripts/old.py"]


def _removal_stopping_after(removals: int, *, commit_marker_first: bool) -> Callable[[Path], None]:
    """A recursive removal in the worst order a filesystem may take, whose process stops after `removals` steps."""

    def remove(root: Path) -> None:
        if not root.exists():
            raise FileNotFoundError(root)
        files = sorted(path for path in root.rglob("*") if not path.is_dir())
        if commit_marker_first:
            files.sort(key=lambda path: path.name != "committed")
        folders = sorted((path for path in root.rglob("*") if path.is_dir()), key=lambda path: -len(path.parts))
        for number, path in enumerate([*files, *folders, root]):
            if number == removals:
                raise ProcessDied(f"stopped after {removals} removals")
            if path.is_dir():
                path.rmdir()
            else:
                path.unlink()

    return remove


@pytest.mark.parametrize("shared", [False, True], ids=["storage-beside-the-guest", "storage-is-the-guest"])
@pytest.mark.parametrize("commit_marker_first", [False, True], ids=["in-name-order", "commit-marker-first"])
async def test_a_stop_while_the_journal_is_released_never_undoes_or_holds_back_the_published_skill(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, shared: bool, commit_marker_first: bool
) -> None:
    # Given an install that finished and published, and the journal it has yet to release.
    world = await _world(monkeypatch, tmp_path, shared=shared)
    with monkeypatch.context() as unreleased:
        unreleased.setattr(Journal, "discard", lambda self: None)
        await install_agent_skill(world.agent_id, world.guest, replacement())
    assert tree(world.guest) == NEW
    world.killer.snapshot()

    # When the process stops after each step of the journal's removal in turn, and the engine then restarts.
    removals = 0
    while True:
        world.killer.restore()
        with monkeypatch.context() as removing:
            removal = _removal_stopping_after(removals, commit_marker_first=commit_marker_first)
            removing.setattr(skill_journal, "shutil", SimpleNamespace(rmtree=removal))
            try:
                Journal(world.ws, "reporting").discard()
            except ProcessDied:
                stopped = True
            else:
                stopped = False
        unsettled = await _settle(world.ws)

        # Then what was left of the journal is no unfinished replacement: the skill stays as published, and the
        # leftovers are gone.
        after = f"after {removals} removals"
        assert unsettled == frozenset(), after
        assert tree(world.guest) == NEW, after
        assert tree(world.durable) == NEW, after
        assert not _journal(world.ws).exists(), after
        if not stopped:
            break
        removals += 1
    assert removals > 0


PROMOTION = pytest.mark.parametrize("promote", [True, False], ids=["promoting", "not-promoting"])


@PROMOTION
async def test_behind_the_legacy_fallback_an_install_replaces_the_folder_in_storage_and_in_the_guest(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, promote: bool
) -> None:
    # Given the durable store with the guest's own tree behind it as its legacy fallback, as an S3 deployment has it.
    world = await _world(monkeypatch, tmp_path, promote=promote)

    # When a replacement that removes one of the old files is installed.
    await install_agent_skill(world.agent_id, world.guest, replacement())

    # Then storage and the guest hold the new skill, and nothing is left to settle.
    assert tree(world.durable) == NEW
    assert tree(world.guest) == NEW
    assert not _unfinished(world.ws)


@PROMOTION
async def test_behind_the_legacy_fallback_the_guests_own_files_stay_as_they_are_until_the_folder_is_swapped(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, promote: bool
) -> None:
    # Given the same layout, and an install that stops after its last change in storage, before the swap.
    world = await _world(monkeypatch, tmp_path, promote=promote)
    await interrupt_replacement(world, STORAGE_EVENTS, "before")

    # Then storage holds the new skill, and not one file of the guest's own tree changed, the removed one included.
    assert tree(world.durable) == NEW
    assert tree(world.guest) == OLD


@PROMOTION
@pytest.mark.parametrize(("event", "when"), boundaries(EVENTS), ids=boundary_ids(EVENTS))
async def test_behind_the_legacy_fallback_a_restart_after_a_stop_at_any_boundary_finds_one_complete_version(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, promote: bool, event: int, when: str
) -> None:
    # Given the durable store with the guest's own tree behind it, and an install whose process stops at one boundary.
    world = await _world(monkeypatch, tmp_path, promote=promote)
    await interrupt_replacement(world, event, when)

    # When the engine restarts with nothing in memory and the guest starts.
    await _restart(world.agent_id)

    # Then storage and the guest hold the same complete version, as they do without the fallback.
    expected = settled_version(event, when)
    assert tree(world.durable) == expected
    assert tree(world.guest) == expected
    assert not _unfinished(world.ws)


@PROMOTION
@pytest.mark.parametrize(("event", "when"), [(1, "after"), (3, "after")], ids=["after-1", "after-3"])
async def test_behind_the_legacy_fallback_a_mirror_pass_settles_a_stopped_replacement_the_way_a_start_does(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, promote: bool, event: int, when: str
) -> None:
    # Given a replacement that stopped part way, one that is undone and one that is finished.
    world = await _world(monkeypatch, tmp_path, promote=promote)
    await interrupt_replacement(world, event, when)

    # When the first step of a mirror pass settles the agent's skills.
    unsettled = await _settle(world.ws)

    # Then the one complete version is there, in storage and in the guest.
    expected = settled_version(event, when)
    assert unsettled == frozenset()
    assert tree(world.durable) == expected
    assert tree(world.guest) == expected
    assert not _unfinished(world.ws)


@PROMOTION
async def test_behind_the_legacy_fallback_a_file_only_the_guest_holds_does_not_block_a_new_file_at_its_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, promote: bool
) -> None:
    # Given a file at a path the new skill creates that only the guest's tree holds, not yet in storage.
    world = await _world(monkeypatch, tmp_path, promote=promote)
    _ = (world.guest / "scripts" / "report.py").write_text("print('written by the guest')\n")

    # When the replacement is installed.
    await install_agent_skill(world.agent_id, world.guest, replacement())

    # Then the folder is replaced as a whole: the guest's file went with the old folder.
    assert tree(world.durable) == NEW
    assert tree(world.guest) == NEW


@PROMOTION
@pytest.mark.parametrize("when", ["before", "after"], ids=["before-the-swap", "folder-set-aside"])
async def test_behind_the_legacy_fallback_a_file_only_the_guest_holds_is_still_there_after_a_rollback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, promote: bool, when: str
) -> None:
    # Given a file only the guest's tree holds, and an install that stopped after its last change in storage, just
    # before the guest's folder was set aside or just after.
    world = await _world(monkeypatch, tmp_path, promote=promote)
    _ = (world.guest / "notes.md").write_text("written by the guest\n")
    await interrupt_replacement(world, STORAGE_EVENTS, when)

    # When the next settle undoes the replacement.
    unsettled = await _settle(world.ws)

    # Then storage is the old skill again, and the guest has its own folder back, its own file included.
    assert unsettled == frozenset()
    assert tree(world.durable) == OLD
    assert tree(world.guest) == {**OLD, "notes.md": b"written by the guest\n"}


@PROMOTION
async def test_behind_the_legacy_fallback_an_editor_racing_the_install_keeps_their_edit_and_the_guest_is_untouched(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, promote: bool
) -> None:
    # Given an editor who saves SKILL.md in storage just before the installer replaces it.
    world = await _world(monkeypatch, tmp_path, promote=promote)
    key = f"{world.agent_id}/skills/reporting/SKILL.md"

    async def edit(when: str, label: str) -> None:
        if (when, label) == ("before", "put SKILL.md"):
            await LocalStorageBackend.write_bytes(world.storage, key, EDIT)

    world.killer.hook, world.killer.counting = edit, True

    # When the install runs.
    result = await clawhub._install_skill(world.agent_id, world.ws, {"source": "reporting"})

    # Then it fails, the edit stays, everything else in storage is as it was, and so is the guest's tree.
    assert result.startswith("❌ Install failed")
    assert (world.durable / "SKILL.md").read_bytes() == EDIT
    assert {path: data for path, data in tree(world.durable).items() if path != "SKILL.md"} == {
        path: data for path, data in OLD.items() if path != "SKILL.md"
    }
    assert tree(world.guest) == OLD
    assert not _unfinished(world.ws)
