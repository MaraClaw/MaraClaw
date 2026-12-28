"""Copies of a company's keys in what the engine keeps of an agent outside of its folder (``MARACLAW_TEST_POSTGRES_DSN``)."""

import errno
import os
from collections.abc import Awaitable, Callable, Sequence
from contextlib import AsyncExitStack
from functools import partial
from pathlib import Path
from typing import Final
from uuid import UUID

import pytest
from anyio import to_thread
from botocore.exceptions import ClientError

from agent_deletion_fixtures import deletion_scenario
from app.dao.workspace_dao import workspace_file_revision_dao
from app.services import (
    company_transfer_cleanup as cleanup,
    company_transfer_copies as copies,
    company_transfer_credentials as credentials,
)
from app.services.company_transfer_copies import clean_elsewhere
from app.services.guest_secret_copies import SecretCopies
from app.services.guest_secret_spellings import SpelledSecrets
from app.services.isolated_calls import IsolatedCalls
from app.services.storage_runtime import facade
from app.services.storage_runtime.fallback import FallbackStorageBackend
from app.services.storage_runtime.local import LocalStorageBackend
from app.services.storage_runtime.quota_errors import StorageKeyPendingError
from app.services.storage_runtime.skill_journal import (
    Journal,
    Plan,
    Previous,
    SkillReplacementBlockedError,
    Step,
    Version,
    folder_guard,
)
from app.services.workspace_collaboration import record_revision
from guest_config_fakes import CallsInThisProcess
from host_disk_fakes import private_ledger
from managed_storage_fixtures import quota_world
from s3_wire_server import Throttle
from secret_copy_fakes import hidden, make_key
from workspace_mirror_fixtures import Mirror, mirror, sha256_hex

__all__ = ["deletion_scenario", "mirror", "quota_world"]

KEY: Final = make_key("uuid")
COPIES: Final = SecretCopies([KEY])
DIRTY: Final = f"It was {KEY}.\n".encode()
CLEAN: Final = f"It was {hidden(KEY)}.\n".encode()
HARMLESS: Final = b"Nothing in here is a secret.\n"
NOTES: Final = "workspace/notes.md"
OTHER: Final = "workspace/other.md"
SKILL: Final = "skills/reporting/SKILL.md"


@pytest.fixture(autouse=True)
def in_this_process(monkeypatch: pytest.MonkeyPatch) -> None:
    _ = private_ledger(monkeypatch)
    monkeypatch.setattr(IsolatedCalls, "call", CallsInThisProcess.call)


@pytest.fixture
def scrub(mirror: Mirror, monkeypatch: pytest.MonkeyPatch) -> Callable[[], Awaitable[None]]:
    """One attempt to clean all that there is of the agent, as a transfer makes it."""
    monkeypatch.setattr(cleanup.agent_manager, "_agent_dir", lambda _agent_id: mirror.agent_dir)
    return partial(
        cleanup._scrub, mirror.agent_id, free=False, source_names=frozenset(), secrets=COPIES, is_patient=True
    )


async def clean(mirror: Mirror, *, is_patient: bool = True) -> None:
    work = partial(clean_elsewhere, mirror.agent_dir, mirror.agent_id, COPIES, IsolatedCalls(), is_patient=is_patient)
    await to_thread.run_sync(work)


async def revise(mirror: Mirror) -> None:
    """Have the key in the history of a file."""
    _ = await record_revision(
        agent_id=mirror.agent_id,
        path=NOTES,
        operation="write",
        actor_type="agent",
        actor_id=mirror.agent_id,
        before_content=None,
        after_content=DIRTY.decode(),
    )


async def history(mirror: Mirror) -> list[str | None]:
    ids = [revision_id for revision_id, _ in await workspace_file_revision_dao.text_sizes(mirror.agent_id)]
    return [revision.after_content for revision in await workspace_file_revision_dao.get_many(ids)]


async def stop_replacing(
    mirror: Mirror, old: bytes, new: bytes, *, confirmed: bool, folders: LocalStorageBackend | None = None
) -> Path:
    """The journal of an engine that stopped while it replaced a skill, after it had stored the only file of it.

    Whether the store has ``confirmed`` that decides who has to have written what is there now. The store is a bucket,
    or the ``folders`` of the agents.
    """
    store, key = folders or mirror.world.backend, mirror.key(SKILL)
    await store.write_bytes(key, old)
    journal = Journal(mirror.agent_dir, "reporting")
    journal.reset()
    journal.keep(0, old)
    journal.stage({"SKILL.md": new})
    token = (await store.get_version(key)).token
    step = Step(
        rel="SKILL.md",
        old=Previous(sha256=sha256_hex(old), size=len(old), token=token, backup=0),
        new=Version(sha256=sha256_hex(new), size=len(new)),
    )
    prefix, shared = mirror.key("skills/reporting"), folders is not None
    journal.arm(Plan(agent_id=mirror.agent_id, folder="reporting", prefix=prefix, shared=shared, steps=[step]))
    journal.start(0)
    await store.write_bytes(key, new)
    if confirmed:
        journal.finish(0, (await store.get_version(key)).token)
    return journal.root


def files_in(root: Path) -> dict[str, bytes]:
    return {path.relative_to(root).as_posix(): path.read_bytes() for path in root.rglob("*") if path.is_file()}


@pytest.mark.parametrize("storage", ["a bucket", "a bucket before the folders", "the folders"])
async def test_the_stored_files_and_the_records_lose_their_copies(
    mirror: Mirror, monkeypatch: pytest.MonkeyPatch, storage: str
) -> None:
    # Given a key in a file of the agent's folder, in the bucket and in the history of that file.
    folders = LocalStorageBackend(str(mirror.agent_dir.parent))
    match storage:
        case "a bucket":
            pass
        case "a bucket before the folders":
            behind = FallbackStorageBackend(mirror.world.backend, folders, promote=False)
            monkeypatch.setattr(facade, "_storage_backend", behind)
        case _:
            monkeypatch.setattr(facade, "_storage_backend", folders)
    _ = mirror.write(NOTES, DIRTY)
    await mirror.put(NOTES, DIRTY)
    await revise(mirror)
    # When what is elsewhere is cleaned.
    await clean(mirror)
    # Then the bucket is clean if the engine has one, the history is in any case, and the folder is not its business.
    assert mirror.stored(NOTES) == (DIRTY if storage == "the folders" else CLEAN)
    assert await history(mirror) == [CLEAN.decode()]
    assert mirror.read(NOTES) == DIRTY


async def test_a_skill_that_is_put_back_is_put_back_before_the_store_is_cleaned(mirror: Mirror) -> None:
    # Given an engine that stopped while it replaced a skill with a key by one without.
    journal = await stop_replacing(mirror, old=DIRTY, new=HARMLESS, confirmed=True)
    # When what is elsewhere is cleaned.
    await clean(mirror)
    # Then the old skill is back, as after a start of the guest, but without the key.
    assert mirror.stored(SKILL) == CLEAN
    assert not journal.exists()


async def test_the_journal_of_a_skill_that_nobody_may_settle_loses_its_copies(mirror: Mirror) -> None:
    # Given such an engine, and a member who has changed the file since.
    journal = await stop_replacing(mirror, old=DIRTY, new=b"New: " + DIRTY, confirmed=False)
    before = files_in(journal)
    await mirror.put(SKILL, b"Mine: " + DIRTY)
    # When what is elsewhere is cleaned.
    await clean(mirror)
    # Then the file of the member stays, and so does the journal, but neither has the key.
    after = files_in(journal)
    assert after.pop("blocked.json")
    assert after == {**before, "bak/0": CLEAN, "new/SKILL.md": b"New: " + CLEAN}
    assert mirror.stored(SKILL) == b"Mine: " + CLEAN


async def test_a_store_that_refuses_the_engine_ends_the_attempt_before_a_journal_changes(mirror: Mirror) -> None:
    # Given a journal that could not be settled, and a store that does not say which files it has.
    journal = await stop_replacing(mirror, old=DIRTY, new=HARMLESS, confirmed=False)
    await mirror.put(SKILL, b"Mine")
    before = files_in(journal)
    mirror.world.s3.state.throttles["LIST", mirror.key("")] = Throttle(403, "AccessDenied", 1)
    # When what is elsewhere is to be cleaned.
    with pytest.raises(ClientError):
        await clean(mirror)
    # Then the journal can still be settled, once a person has put the file right.
    assert {name: text for name, text in files_in(journal).items() if name != "blocked.json"} == before


@pytest.mark.parametrize("is_patient", [True, False])
async def test_a_journal_that_is_in_use_ends_the_attempt_before_anything_changes(
    mirror: Mirror, is_patient: bool
) -> None:
    journal = await stop_replacing(mirror, old=DIRTY, new=HARMLESS, confirmed=True)
    await mirror.put(NOTES, DIRTY)
    before = files_in(journal)
    async with folder_guard(mirror.agent_dir, "reporting"):
        with pytest.raises(SkillReplacementBlockedError):
            await clean(mirror, is_patient=is_patient)
        assert (files_in(journal), mirror.stored(NOTES)) == (before, DIRTY)
    await clean(mirror)
    assert not journal.exists()


async def test_a_journal_that_somebody_takes_meanwhile_is_not_changed(
    mirror: Mirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a journal that could not be settled, and somebody who takes the folder of the skill after that.
    journal = await stop_replacing(mirror, old=DIRTY, new=HARMLESS, confirmed=False)
    await mirror.put(SKILL, b"Mine")
    clean_records = copies.clean_records

    async with AsyncExitStack() as stack:

        async def take(agent_id: UUID, secrets: SpelledSecrets, calls: IsolatedCalls) -> None:
            await clean_records(agent_id, secrets, calls)
            await stack.enter_async_context(folder_guard(mirror.agent_dir, "reporting"))

        monkeypatch.setattr(copies, "clean_records", take)
        # When what is elsewhere is cleaned.
        with pytest.raises(SkillReplacementBlockedError):
            await clean(mirror)
        # Then the journal still has all that the other one needs.
        assert files_in(journal)["bak/0"] == DIRTY


@pytest.mark.parametrize("storage", ["a bucket", "the folders"])
async def test_a_skill_that_cannot_be_settled_now_is_settled_by_the_next_attempt(
    mirror: Mirror, monkeypatch: pytest.MonkeyPatch, storage: str
) -> None:
    # Given an engine that stopped while it replaced a skill with a key by one without, and a stored file with that key.
    folders = LocalStorageBackend(str(mirror.agent_dir.parent)) if storage == "the folders" else None
    if folders is not None:
        monkeypatch.setattr(facade, "_storage_backend", folders)
    journal = await stop_replacing(mirror, old=DIRTY, new=HARMLESS, confirmed=True, folders=folders)
    await mirror.put(NOTES, DIRTY)
    before = files_in(journal)

    async def fail(*_arguments: object, **_options: object) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    # When the store refuses the skill, or the disk has no room for it, just as what is elsewhere is to be cleaned.
    with monkeypatch.context() as patch:
        if folders is None:
            mirror.world.s3.state.throttles["GET", mirror.key(SKILL)] = Throttle(403, "AccessDenied", 1)
        else:
            patch.setattr(folders, "write_bytes_if_match", fail)
        with pytest.raises((ClientError, OSError)):
            await clean(mirror)
    # Then nothing has changed, and the next attempt puts the old skill back, as a start of the guest would.
    assert (files_in(journal), mirror.stored(NOTES)) == (before, DIRTY)
    await clean(mirror)
    assert (mirror.stored(SKILL) if folders is None else mirror.read(SKILL)) == (CLEAN if folders is None else DIRTY)
    assert not journal.exists()


@pytest.mark.parametrize("why", ["it is in an archive", "its last write is not confirmed"])
async def test_a_skill_that_the_store_does_not_give_back_does_not_keep_the_agent(mirror: Mirror, why: str) -> None:
    # Given an engine that stopped while it replaced a skill, a file of which nobody can read or write any more.
    journal = await stop_replacing(mirror, old=DIRTY, new=HARMLESS, confirmed=True)
    await mirror.put(NOTES, DIRTY)
    before = files_in(journal)
    if why == "it is in an archive":
        mirror.archive(SKILL)
    else:
        mirror.world.s3.state.put_faults[mirror.key(SKILL)] = "reject_500"
        with pytest.raises(StorageKeyPendingError):
            await mirror.put(SKILL, HARMLESS)
        mirror.world.s3.state.put_faults.clear()
    # When what is elsewhere is cleaned.
    await clean(mirror)
    # Then no copy is left in the journal, nor in the other file.
    assert (files_in(journal), mirror.stored(NOTES)) == ({**before, "bak/0": CLEAN}, CLEAN)


@pytest.mark.skipif(os.geteuid() == 0, reason="root looks into any folder")
async def test_a_guest_cannot_keep_its_agent_with_a_skill_that_nobody_can_settle(mirror: Mirror) -> None:
    # Given an engine that stopped while it replaced a skill, and a guest that has closed the folder for it.
    journal = await stop_replacing(mirror, old=DIRTY, new=HARMLESS, confirmed=False)
    await mirror.put(NOTES, DIRTY)
    before = files_in(journal)
    skills = mirror.agent_dir / "skills"
    skills.mkdir(mode=0, parents=True)
    # When the first attempts end, since that could pass.
    with pytest.raises(PermissionError):
        await clean(mirror)
    assert (files_in(journal), mirror.stored(NOTES)) == (before, DIRTY)
    # Then a later one goes on without it.
    await clean(mirror, is_patient=False)
    skills.chmod(0o700)
    assert (files_in(journal), mirror.stored(NOTES)) == ({**before, "bak/0": CLEAN}, CLEAN)


@pytest.mark.parametrize("attempts", [1, 2])
@pytest.mark.parametrize("when", ["before the cleaning", "after it"])
@pytest.mark.parametrize("newer", [HARMLESS, None])
async def test_what_a_member_did_last_still_counts(
    mirror: Mirror,
    scrub: Callable[[], Awaitable[None]],
    monkeypatch: pytest.MonkeyPatch,
    newer: bytes | None,
    when: str,
    attempts: int,
) -> None:
    # Given two files with a key that the mirror knows, one of which a member changes or deletes in the store.
    async def by_a_member() -> None:
        await (mirror.world.backend.delete(mirror.key(NOTES)) if newer is None else mirror.put(NOTES, newer))

    for rel in (NOTES, OTHER):
        _ = mirror.write(rel, DIRTY)
    _ = await mirror.run()
    if when == "before the cleaning":
        await by_a_member()
    # When the engine takes the key out of the files, and an attempt can end after it has done so in the folder.
    if attempts == 2:

        def fail(*_arguments: object, **_options: object) -> None:
            raise OSError("the disk is full")

        with monkeypatch.context() as patch:
            patch.setattr(credentials._Databases, "clean", fail)
            with pytest.raises(OSError, match="full"):
                await scrub()
        assert mirror.read(OTHER) == CLEAN
    await scrub()
    if when == "after it":
        await by_a_member()
    report = await mirror.run()
    # Then the mirror does what the member did, and takes nothing for a change of the guest.
    assert (report.conflicts, report.pushed) == (0, 0)
    assert mirror.read(NOTES) == mirror.stored(NOTES) == newer
    assert mirror.read(OTHER) == mirror.stored(OTHER) == CLEAN


@pytest.mark.parametrize("last", [DIRTY + b"And more.\n", None])
async def test_what_the_guest_did_last_counts_after_a_whole_attempt(
    mirror: Mirror, scrub: Callable[[], Awaitable[None]], last: bytes | None
) -> None:
    # Given a file with a key that the mirror knows, and that the guest has changed or deleted since.
    path = mirror.write(NOTES, DIRTY)
    _ = await mirror.run()
    if last is None:
        path.unlink()
    else:
        _ = mirror.write(NOTES, last)
    # When the files are cleaned.
    await scrub()
    report = await mirror.run()
    # Then the mirror does the same in the store, but without the key.
    expected = None if last is None else CLEAN + b"And more.\n"
    assert report.conflicts == 0
    assert mirror.read(NOTES) == mirror.stored(NOTES) == expected


NOT_FOR_ROOT: Final = pytest.mark.skipif(os.geteuid() == 0, reason="root looks into any folder")


def close(mirror: Mirror, folders: Sequence[str], mode: int) -> None:
    """Take the guest's own rights on these folders away, on the inner ones first."""
    for folder in reversed(folders):
        mirror.agent_dir.joinpath(folder).chmod(mode)


@NOT_FOR_ROOT
@pytest.mark.parametrize("mode", [0o644, 0])
@pytest.mark.parametrize(
    "folders", [["workspace/reports"], ["workspace/reports", "workspace/reports/old"], [".", "workspace"]]
)
async def test_what_a_member_did_last_still_counts_in_a_folder_that_the_guest_has_closed(
    mirror: Mirror, scrub: Callable[[], Awaitable[None]], folders: list[str], mode: int
) -> None:
    # Given a file with a key that the mirror knows, in a folder that nobody may look into since, and that a member
    # changes in the store.
    notes = f"{folders[-1]}/notes.md"
    _ = mirror.write(notes, DIRTY)
    _ = await mirror.run()
    close(mirror, folders, mode)
    await mirror.put(notes, HARMLESS)
    # When the files are cleaned.
    await scrub()
    report = await mirror.run()
    # Then the guest gets the text of the member, and no second copy of the old one.
    assert (report.conflicts, report.pulled, report.pushed) == (0, 1, 0)
    assert mirror.read(notes) == mirror.stored(notes) == HARMLESS
    assert not mirror.agent_dir.joinpath("workspace/conflicts").exists()


@NOT_FOR_ROOT
@pytest.mark.parametrize("by_a_member", [True, False])
async def test_what_the_guest_did_last_counts_in_a_folder_that_it_has_closed(
    mirror: Mirror, scrub: Callable[[], Awaitable[None]], by_a_member: bool
) -> None:
    # Given a file that the guest has changed since the mirror knew it, before it closed the folder.
    notes = "workspace/reports/notes.md"
    _ = mirror.write(notes, HARMLESS)
    _ = await mirror.run()
    mirror.write(notes, DIRTY).chmod(0o440)
    if by_a_member:
        await mirror.put(notes, b"Mine")
    close(mirror, ["workspace/reports"], 0)
    # When the files are cleaned.
    await scrub()
    assert mirror.agent_dir.joinpath(notes).stat().st_mode & 0o777 == 0o440
    report = await mirror.run()
    # Then the change is stored without the key, or is kept beside that of a member.
    assert (report.conflicts, report.pushed) == ((1, 0) if by_a_member else (0, 1))
    assert mirror.read(notes) == mirror.stored(notes) == (b"Mine" if by_a_member else CLEAN)
    beside = mirror.agent_dir.glob("workspace/conflicts/workspace/reports/*")
    assert [path.read_bytes() for path in beside] == ([CLEAN] if by_a_member else [])


@NOT_FOR_ROOT
async def test_a_look_for_a_known_file_opens_nothing_behind_a_link(
    mirror: Mirror, scrub: Callable[[], Awaitable[None]], tmp_path: Path
) -> None:
    # Given a closed folder in which the guest has put a link to somewhere else in place of one with a known file.
    _ = mirror.write("workspace/reports/old/notes.md", DIRTY)
    _ = await mirror.run()
    elsewhere = tmp_path / "elsewhere"
    mirror.agent_dir.joinpath("workspace/reports/old").rename(elsewhere)
    mirror.agent_dir.joinpath("workspace/reports/old").symlink_to(elsewhere)
    elsewhere.chmod(0)
    close(mirror, ["workspace/reports"], 0)
    # When the files are cleaned.
    await scrub()
    # Then what is there is as closed as it was.
    assert elsewhere.stat().st_mode & 0o777 == 0
    elsewhere.chmod(0o700)
    assert (elsewhere / "notes.md").read_bytes() == DIRTY


@NOT_FOR_ROOT
async def test_a_folder_that_nobody_may_open_does_not_keep_the_agent(
    mirror: Mirror, scrub: Callable[[], Awaitable[None]], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a closed folder with a known file, on which the engine has no right, as on that of another user.
    notes = "workspace/reports/notes.md"
    for rel in (notes, OTHER):
        _ = mirror.write(rel, DIRTY)
    _ = await mirror.run()
    close(mirror, ["workspace/reports"], 0)
    chmod = os.chmod

    def refuse(path: str | Path, mode: int, *, dir_fd: int | None = None) -> None:
        if Path(path).name == "reports":
            raise PermissionError(errno.EPERM, "Operation not permitted")
        chmod(path, mode, dir_fd=dir_fd)

    # When the files are cleaned.
    with monkeypatch.context() as patch:
        patch.setattr(os, "chmod", refuse)
        await scrub()
    # Then the others are clean, and that one is as it was.
    assert mirror.read(OTHER) == CLEAN
    mirror.agent_dir.joinpath("workspace/reports").chmod(0o700)
    assert mirror.read(notes) == DIRTY


async def test_a_file_that_both_sides_have_changed_is_still_a_conflict(
    mirror: Mirror, scrub: Callable[[], Awaitable[None]]
) -> None:
    # Given a file that the guest has changed since the mirror knew it, and a member in the store as well.
    _ = mirror.write(NOTES, HARMLESS)
    _ = await mirror.run()
    _ = mirror.write(NOTES, DIRTY)
    await mirror.put(NOTES, b"Mine")
    # When the files are cleaned.
    await scrub()
    report = await mirror.run()
    # Then the one of the member counts, and that of the guest is kept beside it, without the key.
    assert report.conflicts == 1
    assert mirror.read(NOTES) == mirror.stored(NOTES) == b"Mine"
    assert [path.read_bytes() for path in mirror.agent_dir.glob("workspace/conflicts/workspace/*")] == [CLEAN]


async def test_a_file_that_the_engine_only_looked_at_is_still_the_one_that_the_mirror_knows(
    mirror: Mirror, scrub: Callable[[], Awaitable[None]]
) -> None:
    # Given a file without a key, which its owner has to be given the right to before anybody can look for one.
    mirror.write(NOTES, HARMLESS).chmod(0o200)
    mirror.agent_dir.joinpath(NOTES).chmod(0o444)
    _ = await mirror.run()
    # When the files are cleaned, and a member changes that one.
    await scrub()
    await mirror.put(NOTES, b"Newer")
    report = await mirror.run()
    # Then the guest gets the new one, and no second copy of the old one.
    assert (report.conflicts, report.pulled) == (0, 1)
    assert mirror.read(NOTES) == b"Newer"


async def test_a_file_that_the_store_has_to_keep_is_replaced_by_the_mirror_later(
    mirror: Mirror, scrub: Callable[[], Awaitable[None]]
) -> None:
    # Given a stored file with a key for which the plan has no room any more.
    _ = mirror.write(NOTES, DIRTY * 50)
    _ = await mirror.run()
    mirror.world.scale(storage_bytes=1024, file_bytes=1024)
    # When the files are cleaned, and there is room for it later.
    await scrub()
    assert (mirror.read(NOTES), mirror.stored(NOTES)) == (CLEAN * 50, DIRTY * 50)
    mirror.world.scale(storage_bytes=1024**2, file_bytes=1024**2)
    _ = await mirror.run()
    # Then the mirror stores the clean one.
    assert mirror.stored(NOTES) == CLEAN * 50
