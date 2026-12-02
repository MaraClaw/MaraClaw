"""A member's bulk delete in S3 mode is not undone by the workspace mirror (``MARACLAW_TEST_POSTGRES_DSN``)."""

import pytest

from agent_deletion_fixtures import deletion_scenario
from app.api import files
from app.services.storage_runtime.fallback import FallbackStorageBackend
from app.services.workspace_mirror import ReconcileReport
from app.services.workspace_mirror_plan import MASS_DELETE_MIN
from app.services.workspace_mirror_scope import in_scope
from managed_storage_fixtures import quota_world
from workspace_mirror_fixtures import Mirror, member_redis, member_storage, mirror

__all__ = ["deletion_scenario", "member_redis", "member_storage", "mirror", "quota_world"]

BULK = [f"workspace/bulk/b{index:02}.txt" for index in range(24)]
SINGLES = ["workspace/single/one.txt", "workspace/single/two.txt"]
KEPT = ["workspace/keep.txt", "memory/notes.md", "skills/s/SKILL.md"]


async def member_delete(mirror: Mirror, storage: FallbackStorageBackend, path: str, *, versioned: bool) -> None:
    """One member delete through the route's own helper; a file carries the version token the member's listing showed."""
    token = (await storage.get_version(mirror.key(path))).token if versioned else None
    result = await files._delete_workspace_file(mirror.world.scenario["owner"], await mirror.agent(), path, token)
    assert result.ok, result.message


async def remaining(mirror: Mirror) -> tuple[set[str], set[str], set[str]]:
    """The mirrored paths left on the guest, in storage and in the manifest."""
    guest = {path.relative_to(mirror.agent_dir).as_posix() for path in mirror.agent_dir.rglob("*") if path.is_file()}
    prefix = f"{mirror.agent_id}/"
    stored = {key.removeprefix(prefix) for key in mirror.world.s3.state.objects if key.startswith(prefix)}
    return {rel for rel in guest if in_scope(rel)}, stored, set(await mirror.entries())


@pytest.mark.parametrize("by_tree", [True, False])
async def test_a_member_bulk_delete_is_not_undone_by_the_mirror(
    mirror: Mirror, member_storage: FallbackStorageBackend, by_tree: bool
):
    seeded = [*BULK, *SINGLES, *KEPT]
    for rel in seeded:
        _ = mirror.write(rel, rel.encode())
    base = await mirror.run()
    assert (base.pushed, await remaining(mirror)) == (len(seeded), ({*seeded}, {*seeded}, {*seeded}))
    # Far past the mirror's mass-delete threshold, so a delete it had to carry out itself would have been held back.
    deleted = [*BULK, *SINGLES]
    assert len(deleted) >= MASS_DELETE_MIN
    assert len(deleted) * 2 >= len(seeded)

    if by_tree:
        await member_delete(mirror, member_storage, "workspace/bulk", versioned=False)
    else:
        for rel in BULK:
            await member_delete(mirror, member_storage, rel, versioned=True)
    for rel in SINGLES:
        await member_delete(mirror, member_storage, rel, versioned=True)
    kept = {*KEPT}
    assert await remaining(mirror) == (kept, kept, {*seeded})
    writes = mirror.store_writes()

    passes: list[tuple[ReconcileReport, set[str], set[str], set[str]]] = []
    for _ in range(2):
        report = await mirror.run()
        guest, stored, manifest = await remaining(mirror)
        passes.append((report, guest, stored, manifest))

    # Nothing to delete either way, no guard, no copy back, a dropped row per deleted path.
    assert passes == [(ReconcileReport(had_base=True), kept, kept, kept)] * 2
    assert mirror.store_writes() == writes
    assert [mirror.read(rel) for rel in KEPT] == [rel.encode() for rel in KEPT]
