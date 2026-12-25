from collections.abc import Sequence
from pathlib import Path

import anyio
import pytest
from botocore.config import Config

from agent_deletion_fixtures import deletion_scenario
from app.services.storage_runtime import quota_s3
from app.services.storage_runtime.base import ConditionalWriteResult, CopyRequest, StorageVersion, WriteCondition
from app.services.storage_runtime.quota_errors import (
    StorageAccountingUnavailableError,
    StorageKeyPendingError,
    StorageQuotaExceededError,
)
from app.services.storage_runtime.quota_keys import ManagedKey
from app.services.storage_runtime.quota_ledger import Reservation, reserve_write
from app.services.storage_runtime.quota_outcomes import Outcome
from app.services.storage_runtime.upload_source import open_upload_source
from managed_storage_fixtures import DRAFT, REPORT, StorageWorld, quota_world
from s3_wire_server import Gate

__all__ = ["deletion_scenario", "quota_world"]


@pytest.mark.parametrize("deleting", [False, True])
async def test_a_stale_version_cannot_change_the_current_object(quota_world: StorageWorld, deleting: bool):
    world = quota_world
    world.scale(1000, 400)
    agent = await world.agent()
    key = world.key(agent)
    await world.backend.write_bytes(key, b"old" * 100)
    previous = await world.backend.get_version(key)
    await world.backend.write_bytes(key, b"new" * 100)
    condition = WriteCondition(version_token=previous.token)
    result = (
        await world.backend.delete_if_match(key, condition=condition)
        if deleting
        else await world.backend.write_bytes_if_match(key, b"replacement", condition=condition)
    )
    assert (result.ok, result.conflict, world.stored(key), await world.usage(agent)) == (False, True, b"new" * 100, 300)


async def test_a_version_check_cannot_interleave_with_an_inflight_writer(quota_world: StorageWorld):
    world = quota_world
    world.scale(1000, 400)
    agent = await world.agent()
    key = world.key(agent)
    await world.backend.write_bytes(key, b"old" * 100)
    previous = await world.backend.get_version(key)
    gate = world.s3.state.gates[key] = Gate()
    async with anyio.create_task_group() as tasks:

        async def writer() -> None:
            await world.backend.write_bytes_if_match(
                key, b"new" * 100, condition=WriteCondition(version_token=previous.token)
            )

        tasks.start_soon(writer)
        assert await anyio.to_thread.run_sync(gate.arrived.wait, 10)
        try:
            with pytest.raises(StorageKeyPendingError):
                await world.backend.delete_if_match(key, condition=WriteCondition(version_token=previous.token))
        finally:
            gate.release.set()
    assert (world.stored(key), await world.usage(agent)) == (b"new" * 100, 300)


@pytest.mark.parametrize("deleting", [False, True])
async def test_an_absence_condition_preserves_an_occupied_key(quota_world: StorageWorld, deleting: bool):
    world = quota_world
    agent = await world.agent()
    key = world.key(agent)
    await world.backend.write_bytes(key, b"winner")
    condition = WriteCondition(require_absent=True)
    result = (
        await world.backend.delete_if_match(key, condition=condition)
        if deleting
        else await world.backend.write_bytes_if_match(key, b"loser", condition=condition)
    )
    assert (result.ok, result.conflict, world.stored(key), await world.usage(agent)) == (False, True, b"winner", 6)


async def test_a_timed_out_put_can_land_later_without_reusing_its_key_or_capacity(
    quota_world: StorageWorld, monkeypatch: pytest.MonkeyPatch
):
    world = quota_world
    world.scale(1000, 400)
    original = world.backend._boto_config()
    monkeypatch.setattr(world.backend, "_boto_config", lambda: original.merge(Config(read_timeout=0.2)))
    agent = await world.agent()
    key = world.key(agent)
    gate = world.s3.state.gates[key] = Gate()
    try:
        with pytest.raises(StorageKeyPendingError):
            await world.backend.write_bytes(key, b"late" * 75)
        assert gate.arrived.is_set()
        assert world.stored(key) is None
        assert not (await world.backend.get_version(key)).exists
        with pytest.raises(StorageKeyPendingError):
            await world.backend.write_bytes(key, b"replacement")
        await world.backend.write_bytes(world.key(agent, "b"), b"b" * 400)
        await world.backend.write_bytes(world.key(agent, "c"), b"c" * 300)
        assert (await world.usage(agent), world.s3.state.count("PUT", key)) == (1000, 1)
    finally:
        gate.release.set()


async def test_settlement_outage_returns_503_and_retains_the_committed_claim(
    quota_world: StorageWorld, monkeypatch: pytest.MonkeyPatch
):
    world = quota_world
    agent = await world.agent()
    key = world.key(agent)

    async def offline(*args: object) -> None:
        raise StorageAccountingUnavailableError

    monkeypatch.setattr(quota_s3, "settle", offline)
    with pytest.raises(StorageAccountingUnavailableError):
        await world.backend.write_bytes(key, b"stored")
    row = await world.row(agent)
    assert row is not None
    assert row.pending
    assert (world.stored(key), await world.usage(agent)) == (b"stored", 6)


async def test_an_overwrite_keeps_the_larger_charge_until_provider_success(quota_world: StorageWorld):
    world = quota_world
    world.scale(1000, 400)
    agent = await world.agent()
    key = world.key(agent)
    await world.backend.write_bytes(key, b"x" * 400)
    gate = world.s3.state.gates[key] = Gate()
    async with anyio.create_task_group() as tasks:

        async def shrink() -> None:
            await world.backend.write_bytes(key, b"y" * 100)

        tasks.start_soon(shrink)
        assert await anyio.to_thread.run_sync(gate.arrived.wait, 10)
        during = await world.usage(agent)
        gate.release.set()
        assert during == 400
    assert await world.usage(agent) == 100


async def test_fallback_conditional_delete_claims_the_key_before_checking_its_version(
    quota_world: StorageWorld, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    world = quota_world
    agent = await world.agent()
    key = world.key(agent)
    await world.backend.write_bytes(key, b"original")
    version = await world.backend.get_version(key)
    arrived, release = anyio.Event(), anyio.Event()
    original = world.backend.get_version

    async def paused_version(target: str) -> StorageVersion:
        result = await original(target)
        arrived.set()
        await release.wait()
        return result

    monkeypatch.setattr(world.backend, "get_version", paused_version)
    async with anyio.create_task_group() as tasks:

        async def delete() -> None:
            result = await world.fallback(str(tmp_path)).delete_if_match(
                key, condition=WriteCondition(version_token=version.token)
            )
            assert result.ok

        tasks.start_soon(delete)
        await arrived.wait()
        try:
            with pytest.raises(StorageKeyPendingError):
                await world.backend.write_bytes(key, b"replacement")
        finally:
            release.set()
    assert (world.stored(key), await world.usage(agent)) == (None, 0)


async def test_a_conditional_delete_settles_its_claim_and_asks_storage_nothing_once_it_landed(
    quota_world: StorageWorld,
):
    world = quota_world
    agent = await world.agent()
    key = world.key(agent)
    await world.backend.write_bytes(key, b"old")
    seen = await world.backend.get_version(key)

    result = await world.backend.delete_if_match(key, condition=WriteCondition(version_token=seen.token))

    assert result.ok
    assert result.current_version is not None
    assert not result.current_version.exists
    assert world.s3.state.calls[-1] == ("DELETE", key)
    assert (world.stored(key), await world.usage(agent), await world.row(agent)) == (None, 0, None)


@pytest.mark.parametrize("payload", ["bytes", "source"])
async def test_a_conditional_overwrite_settles_its_claim_and_asks_storage_nothing_once_it_landed(
    quota_world: StorageWorld, tmp_path: Path, payload: str
):
    world = quota_world
    agent = await world.agent()
    key = world.key(agent)
    await world.backend.write_bytes(key, b"old")
    condition = WriteCondition(version_token=(await world.backend.get_version(key)).token)

    if payload == "bytes":
        result = await world.backend.write_bytes_if_match(key, b"newer", condition=condition)
    else:
        _ = (tmp_path / "newer").write_bytes(b"newer")
        with open_upload_source(tmp_path / "newer", with_md5=True) as source:
            result = await world.backend.write_source_if_match(key, source, condition=condition)

    assert world.s3.state.calls[-1] == ("PUT", key)
    assert result.ok
    assert result.current_version is not None
    stored = await world.backend.get_version(key)
    assert (result.current_version.token, result.current_version.size) == (stored.token, 5)
    assert (world.stored(key), await world.usage(agent)) == (b"newer", 5)
    # The claim is settled, so the next change of the file is taken at once.
    assert (await world.backend.write_bytes_if_match(key, b"x", condition=WriteCondition(stored.token))).ok


@pytest.mark.parametrize("deleting", [False, True])
async def test_the_returned_version_is_the_callers_own_when_another_writer_claims_the_key_next(
    quota_world: StorageWorld, monkeypatch: pytest.MonkeyPatch, deleting: bool
):
    world = quota_world
    agent = await world.agent()
    key = world.key(agent)
    await world.backend.write_bytes(key, b"old")
    previous = await world.backend.get_version(key)
    settle = world.backend._finish
    rival_landed = False

    async def settle_then_let_a_rival_land(reservation: Reservation, outcome: Outcome, adopted_bytes: int = 0) -> None:
        nonlocal rival_landed
        await settle(reservation, outcome, adopted_bytes)
        if outcome is Outcome.LANDED and not rival_landed:
            rival_landed = True
            await world.backend.write_bytes(key, b"rival-bytes")

    monkeypatch.setattr(world.backend, "_finish", settle_then_let_a_rival_land)
    condition = WriteCondition(version_token=previous.token)

    result = (
        await world.backend.delete_if_match(key, condition=condition)
        if deleting
        else await world.backend.write_bytes_if_match(key, b"mine", condition=condition)
    )

    assert result.ok
    assert result.current_version is not None
    assert (result.current_version.exists, result.current_version.size) == (not deleting, 0 if deleting else 4)
    assert world.stored(key) == b"rival-bytes"


@pytest.mark.parametrize("rival", ["create", "edit", "delete"])
async def test_a_destination_changed_after_it_was_read_is_kept_and_its_charge_restored(
    quota_world: StorageWorld, rival: str
):
    world = quota_world
    world.scale(1000, 400)
    agent, draft, report = await world.seed_move(draft=b"d" * 300, report=None if rival == "create" else b"r" * 100)
    request = await world.publication(draft, report)
    if rival == "delete":
        await world.backend.delete(report)
    else:
        await world.backend.write_bytes(report, b"t" * 60)

    result = (await world.backend.copy_batch_if_match([request]))[draft]

    assert (result.ok, result.conflict, result.destination_conflict) == (False, True, True)
    theirs = None if rival == "delete" else b"t" * 60
    assert (world.stored(report), world.stored(draft)) == (theirs, b"d" * 300)
    assert await world.usage(agent) == 300 + len(theirs or b"")
    assert await world.scenario.rows("SELECT 1 FROM agent_storage_objects WHERE operation_id IS NOT NULL") == []


@pytest.mark.parametrize("change", ["edited", "removed"])
async def test_a_source_changed_after_it_was_read_is_reported_as_the_source_and_the_report_is_kept(
    quota_world: StorageWorld, change: str
):
    world = quota_world
    world.scale(1000, 400)
    agent, draft, report = await world.seed_move(draft=b"d" * 300, report=b"r" * 100)
    request = await world.publication(draft, report)
    if change == "removed":
        await world.backend.delete(draft)
    else:
        await world.backend.write_bytes(draft, b"e" * 50)

    result = (await world.backend.copy_batch_if_match([request]))[draft]

    assert (result.ok, result.conflict, result.destination_conflict) == (False, True, False)
    assert result.current_version is not None
    assert result.current_version.exists is (change == "edited")
    assert world.stored(report) == b"r" * 100
    assert await world.usage(agent) == 100 + (50 if change == "edited" else 0)


async def test_a_copy_pinned_to_the_destination_version_it_read_replaces_that_version(quota_world: StorageWorld):
    world = quota_world
    world.scale(1000, 400)
    agent, draft, report = await world.seed_move(draft=b"d" * 300, report=b"r" * 100)

    results = await world.backend.copy_batch_if_match([await world.publication(draft, report)])

    assert results[draft].ok
    assert (world.stored(report), world.stored(draft), await world.usage(agent)) == (b"d" * 300, b"d" * 300, 600)
    assert world.s3.state.count("COPY", report) == 1


async def test_a_replacement_that_does_not_fit_is_refused_before_the_provider_and_changes_nothing(
    quota_world: StorageWorld,
):
    world = quota_world
    world.scale(1000, 400)
    agent, draft, report = await world.seed_move(draft=b"d" * 400, report=b"r" * 100)
    await world.backend.write_bytes(world.key(agent, "workspace/other.bin"), b"o" * 400)
    request = await world.publication(draft, report)

    with pytest.raises(StorageQuotaExceededError):
        _ = await world.backend.copy_batch_if_match([request])

    assert (world.s3.state.count("COPY"), world.stored(report), await world.usage(agent)) == (0, b"r" * 100, 900)


async def test_a_replacement_of_equal_size_fits_an_account_that_is_full(quota_world: StorageWorld):
    world = quota_world
    world.scale(1000, 400)
    agent, draft, report = await world.seed_move(draft=b"d" * 400, report=b"r" * 400)
    await world.backend.write_bytes(world.key(agent, "workspace/other.bin"), b"o" * 200)

    results = await world.backend.copy_batch_if_match([await world.publication(draft, report)])

    assert (results[draft].ok, world.stored(report), await world.usage(agent)) == (True, b"d" * 400, 1000)


async def test_a_replacement_stays_charged_for_the_larger_size_until_the_provider_answers(quota_world: StorageWorld):
    world = quota_world
    world.scale(1000, 400)
    agent, draft, report = await world.seed_move(draft=b"d" * 100, report=b"r" * 400)
    request = await world.publication(draft, report)
    during: list[int] = []
    copy = world.backend.copy_if_match

    async def watched(copying: CopyRequest) -> ConditionalWriteResult:
        during.append(await world.usage(agent))
        return await copy(copying)

    world.monkeypatch.setattr(world.backend, "copy_if_match", watched)

    results = await world.backend.copy_batch_if_match([request])

    assert (results[draft].ok, during, await world.usage(agent)) == (True, [500], 200)


async def test_a_destination_held_by_an_unresolved_write_is_a_destination_conflict_without_a_provider_call(
    quota_world: StorageWorld,
):
    world = quota_world
    world.scale(1000, 400)
    agent, draft, report = await world.seed_move(draft=b"d" * 300, report=None)
    held = await reserve_write(ManagedKey(agent, REPORT), 300, "0" * 32)
    assert isinstance(held, Reservation)

    result = (await world.backend.copy_batch_if_match([await world.publication(draft, report)]))[draft]

    assert (result.ok, result.destination_conflict, world.s3.state.count("COPY")) == (False, True, 0)
    assert await world.usage(agent) == 600


async def test_a_draft_renamed_over_a_report_after_the_draft_changed_fails_with_the_report_in_place(
    quota_world: StorageWorld,
):
    world = quota_world
    world.scale(1000, 400)
    agent, draft, report = await world.seed_move(draft=b"the draft I opened", report=b"yesterday's report")
    opened = await world.backend.get_version(draft)
    await world.backend.write_bytes(draft, b"the draft, changed since I opened it")

    result = await world.move(agent, DRAFT, REPORT, overwrite=True, source_token=opened.token)

    assert (result.ok, "Conflict detected" in result.message) == (False, True)
    assert (world.stored(report), world.stored(draft)) == (
        b"yesterday's report",
        b"the draft, changed since I opened it",
    )
    assert (world.s3.state.count("COPY"), await world.usage(agent)) == (0, 18 + 36)
    assert (await world.revisions(agent), world.invalidated) == ([], [])


@pytest.mark.parametrize(
    ("rival", "overwrite", "message"),
    [
        ("create", False, "already exists"),
        ("create", True, "Conflict detected while replacing"),
        ("edit", True, "Conflict detected while replacing"),
        ("delete", True, "Conflict detected while replacing"),
    ],
)
async def test_a_destination_changed_during_a_move_is_respected_up_to_publication(
    quota_world: StorageWorld, rival: str, overwrite: bool, message: str
):
    world = quota_world
    world.scale(1000, 400)
    agent, draft, report = await world.seed_move(
        draft=b"the draft", report=None if rival == "create" else b"old report"
    )
    copy = world.backend.copy_batch_if_match

    async def after_another_writer(copies: Sequence[CopyRequest]) -> dict[str, ConditionalWriteResult]:
        if rival == "delete":
            await world.backend.delete(report)
        else:
            await world.backend.write_bytes(report, b"their report")
        return await copy(copies)

    world.monkeypatch.setattr(world.backend, "copy_batch_if_match", after_another_writer)

    result = await world.move(agent, DRAFT, REPORT, overwrite=overwrite)

    assert result.ok is False
    assert message in result.message
    assert REPORT in result.message
    theirs = None if rival == "delete" else b"their report"
    assert (world.stored(report), world.stored(draft)) == (theirs, b"the draft")
    assert await world.usage(agent) == 9 + len(theirs or b"")
    assert (await world.revisions(agent), world.invalidated) == ([], [])


@pytest.mark.parametrize("change", ["edited", "removed"])
async def test_a_draft_that_changes_after_the_copy_is_left_alone_and_only_the_copy_is_recorded(
    quota_world: StorageWorld, change: str
):
    world = quota_world
    world.scale(1000, 400)
    agent, draft, report = await world.seed_move(draft=b"the draft", report=b"yesterday's report")
    delete = world.backend.delete_batch_if_match

    async def after_another_writer(versions: Sequence[StorageVersion]) -> dict[str, ConditionalWriteResult]:
        if change == "removed":
            await world.backend.delete(draft)
        else:
            await world.backend.write_bytes(draft, b"edited after the copy")
        return await delete(versions)

    world.monkeypatch.setattr(world.backend, "delete_batch_if_match", after_another_writer)

    result = await world.move(agent, DRAFT, REPORT, overwrite=True)

    assert result.ok is False
    assert "finalizing" in result.message
    assert REPORT in result.message
    edited = None if change == "removed" else b"edited after the copy"
    assert (world.stored(report), world.stored(draft)) == (b"the draft", edited)
    assert await world.usage(agent) == 9 + len(edited or b"")
    assert (await world.revisions(agent), world.invalidated) == ([(REPORT, "move_destination")], [(REPORT,)])
    [published] = await world.scenario.rows(
        "SELECT before_content, after_content FROM workspace_file_revisions WHERE agent_id = %(a)s", {"a": agent}
    )
    assert (published["before_content"], published["after_content"]) == ("yesterday's report", "the draft")


async def test_a_move_over_a_report_leaves_one_file_charged_for_the_new_size_and_records_both_sides(
    quota_world: StorageWorld,
):
    world = quota_world
    world.scale(1000, 400)
    agent, _draft, report = await world.seed_move(draft=b"the draft", report=b"yesterday's report")

    result = await world.move(agent, DRAFT, REPORT, overwrite=True)

    assert (result.ok, result.path) == (True, REPORT)
    assert set(world.s3.state.objects) == {report}
    assert (world.stored(report), await world.usage(agent)) == (b"the draft", 9)
    assert await world.revisions(agent) == sorted([(DRAFT, "move_source"), (REPORT, "move_destination")])
    assert world.invalidated == [(DRAFT, REPORT)]
