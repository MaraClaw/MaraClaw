"""The managed storage change stamp the workspace mirror reuses listings by (``MARACLAW_TEST_POSTGRES_DSN``)."""

from uuid import UUID

import pytest

from agent_deletion_fixtures import deletion_scenario
from app.dao.agent_storage_dao import agent_storage_dao
from app.db.session import connection_ctx
from app.services.storage_runtime.quota_batch import (
    CopyCharge,
    begin_copy_batch,
    begin_delete_batch,
    finish_copy_batch,
    finish_delete_batch,
)
from app.services.storage_runtime.quota_errors import StorageFileTooLargeError, StorageQuotaExceededError
from app.services.storage_runtime.quota_keys import ManagedKey
from app.services.storage_runtime.quota_ledger import Reservation, begin_delete, reserve_write, settle
from app.services.storage_runtime.quota_outcomes import Outcome, content_md5
from managed_storage_fixtures import StorageWorld, quota_world

__all__ = ["deletion_scenario", "quota_world"]

ETAG = content_md5(b"payload")


async def stamp(world: StorageWorld, agent_id: UUID) -> int:
    row = await world.scenario.db.fetchone(
        "SELECT change_stamp FROM agent_storage_usage WHERE agent_id = %(a)s", {"a": agent_id}
    )
    return 0 if row is None else int(str(row["change_stamp"]))


async def listing_stamp(agent_id: UUID) -> int | None:
    async with connection_ctx() as db:
        return await agent_storage_dao.listing_stamp(db, agent_id)


def reserved(admission: object) -> Reservation:
    assert isinstance(admission, Reservation)
    return admission


async def test_every_ledger_transaction_advances_the_stamp_even_when_no_byte_count_moves(quota_world: StorageWorld):
    world = quota_world
    agent = await world.agent()
    a, b, c = (ManagedKey(agent, f"workspace/{name}.txt") for name in "abc")
    seen: list[tuple[str, int, int, int | None]] = []
    stamps = [await stamp(world, agent)]

    async def record(label: str) -> None:
        stamps.append(await stamp(world, agent))
        seen.append((label, stamps[-1] - stamps[-2], await world.usage(agent), await listing_stamp(agent)))

    write = reserved(await reserve_write(a, 5, ETAG))
    await record("reservation")
    await settle(write, Outcome.LANDED)
    await record("settlement")
    same_size = reserved(await reserve_write(a, 5, ETAG))
    await settle(same_size, Outcome.LANDED)
    await record("same-size overwrite")
    larger = reserved(await reserve_write(a, 9, ETAG))
    await settle(larger, Outcome.REJECTED)
    await record("refund")
    claim = await begin_copy_batch(agent, [CopyCharge(b.relative, 4, ETAG), CopyCharge(c.relative, 4, ETAG)])
    await record("batch write")
    await finish_copy_batch(claim, landed=[b.relative, c.relative], rejected=[])
    await record("batch write settled")
    deletes = await begin_delete_batch(agent, [b.relative, c.relative])
    await record("batch delete")
    await finish_delete_batch(deletes, deleted=[b.relative], rejected=[c.relative])
    await record("batch delete settled, one restored")
    delete = reserved(await begin_delete(a))
    await settle(delete, Outcome.LANDED)
    await record("delete")
    lost = reserved(await reserve_write(a, 3, ETAG))
    await settle(lost, Outcome.UNKNOWN)
    await record("unknown outcome")

    assert seen == [
        ("reservation", 1, 5, None),
        ("settlement", 1, 5, stamps[2]),
        ("same-size overwrite", 2, 5, stamps[3]),
        ("refund", 2, 5, stamps[4]),
        ("batch write", 1, 13, None),
        ("batch write settled", 1, 13, stamps[6]),
        ("batch delete", 1, 13, None),
        ("batch delete settled, one restored", 1, 9, stamps[8]),
        ("delete", 2, 4, stamps[9]),
        ("unknown outcome", 2, 7, None),
    ]
    restored = await world.row(agent, c.relative)
    assert restored is not None
    assert (restored.committed_bytes, restored.pending) == (4, False)


@pytest.mark.parametrize(("size", "refusal"), [(90, StorageFileTooLargeError), (70, StorageQuotaExceededError)])
async def test_a_refused_reservation_rolls_its_stamp_back_with_the_rest_of_its_transaction(
    quota_world: StorageWorld, size: int, refusal: type[Exception]
):
    world = quota_world
    world.scale(100, 80)
    agent = await world.agent()
    await settle(reserved(await reserve_write(ManagedKey(agent, "workspace/a.txt"), 40, ETAG)), Outcome.LANDED)
    before = await stamp(world, agent)

    with pytest.raises(refusal):
        _ = await reserve_write(ManagedKey(agent, "workspace/b.txt"), size, ETAG)

    assert (await stamp(world, agent), await listing_stamp(agent), await world.usage(agent)) == (before, before, 40)
