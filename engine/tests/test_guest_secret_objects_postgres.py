"""Copies of a company's keys in the stored files of an agent (``MARACLAW_TEST_POSTGRES_DSN``)."""

import gzip
import sqlite3
import tempfile
from collections.abc import Callable, Sequence
from contextlib import closing
from pathlib import Path
from typing import BinaryIO, Final
from uuid import UUID

import pytest
from anyio import to_thread
from botocore.exceptions import ClientError

from agent_deletion_fixtures import deletion_scenario
from app.dao.workspace_mirror_entry_dao import workspace_mirror_entry_dao
from app.db.errors import PoolCheckoutTimeoutError
from app.records.workspace_mirror_entry import WorkspaceMirrorEntryRecord
from app.services import guest_secret_files
from app.services.guest_secret_copies import SecretCopies
from app.services.guest_secret_files import Cleaned, clean_folder
from app.services.guest_secret_objects import clean_stored_files
from app.services.isolated_calls import IsolatedCalls, LostCallError
from app.services.storage_runtime import quota_s3
from app.services.storage_runtime.base import DownloadedObject, StorageReadChangedError, StorageVersion
from app.services.storage_runtime.quota_errors import StorageAccountingUnavailableError, StorageKeyPendingError
from guest_config_fakes import CallsInThisProcess
from host_disk_fakes import full_disk, private_ledger
from im_token_cache_fakes import captured_app_log
from managed_storage_fixtures import quota_world
from s3_wire_server import Throttle
from secret_copy_fakes import files_with, hidden, make_key
from workspace_mirror_fixtures import Mirror, mirror

__all__ = ["deletion_scenario", "mirror", "quota_world"]

KEY: Final = make_key("uuid")
PASSWORD: Final = make_key("password")[:7]
COPIES: Final = SecretCopies([KEY], of_guest=[PASSWORD])
DIRTY: Final = files_with(KEY, PASSWORD)
CLEAN: Final = files_with(hidden(KEY), hidden(PASSWORD))
NOTES: Final = "workspace/as-it-is.md"
OTHER: Final = "workspace/in-base64.txt"
HARMLESS: Final = "Ghi chú: nothing in here is a secret.\n".encode()


@pytest.fixture(autouse=True)
def temporary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Where the engine puts what it fetches."""
    _ = private_ledger(monkeypatch)
    monkeypatch.setattr(IsolatedCalls, "call", CallsInThisProcess.call)
    folder = tmp_path / "temporary"
    folder.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(folder))
    return folder


async def clean(mirror: Mirror, before: Callable[[Path, Sequence[str]], None] = lambda _root, _names: None) -> str:
    """Clean the stored files of the agent, and answer what the engine says of it in its log.

    What a process would do is done in this one, and something happens ``before`` each time.
    """

    def call(
        _calls: IsolatedCalls,
        _seconds: float,
        function: Callable[[Path, Sequence[str], SecretCopies], Cleaned],
        root: Path,
        names: Sequence[str],
        copies: SecretCopies,
    ) -> Cleaned:
        before(root, names)
        return function(root, names, copies)

    with pytest.MonkeyPatch.context() as patch, captured_app_log() as log:
        patch.setattr(IsolatedCalls, "call", call)
        await to_thread.run_sync(clean_stored_files, mirror.world.backend, mirror.agent_id, COPIES, IsolatedCalls())
    return "".join(line for line in log if "[CompanyTransfer]" in line)


def names_in(folder: Path) -> list[str]:
    return [path.name for path in folder.iterdir()]


async def put_all(mirror: Mirror) -> None:
    for rel, text in DIRTY.items():
        await mirror.put(rel, text)


async def test_stored_files_lose_a_key_in_every_way_to_write_it(mirror: Mirror) -> None:
    # Given files of an agent with a key in them, others without one, and the same for another agent.
    await put_all(mirror)
    await mirror.put("workspace/packed.gz", gzip.compress(DIRTY[NOTES]))
    await mirror.put("workspace/harmless.md", HARMLESS)
    await mirror.put("workspace/empty.md", b"")
    another = f"{await mirror.world.agent()}/{NOTES}"
    await mirror.world.backend.write_bytes(another, DIRTY[NOTES])
    state = mirror.world.s3.state
    before = len(state.calls)
    # When its stored files are cleaned.
    log = await clean(mirror)
    # Then none has a copy any more, and each has the type that its name says.
    assert {rel: mirror.stored(rel) for rel in CLEAN} == CLEAN
    assert gzip.decompress(mirror.stored("workspace/packed.gz") or b"") == CLEAN[NOTES]
    assert state.content_types[mirror.key(NOTES)] == "text/markdown"
    # Only those were written, and nothing was asked of an empty file or of the other agent.
    calls = state.calls[before:]
    written = {key for verb, key in calls if verb == "PUT"}
    assert written == {mirror.key(rel) for rel in (*CLEAN, "workspace/packed.gz")}
    assert ("GET", mirror.key("workspace/empty.md")) not in calls
    assert not any(key.startswith(another.partition("/")[0]) for _, key in calls)
    assert mirror.world.stored(another) == DIRTY[NOTES]
    assert f"replaced the copies of a secret in 5 files of agent {mirror.agent_id}" in log
    # And a second time there is nothing left to do.
    puts = state.count("PUT")
    assert await clean(mirror) == ""
    assert state.count("PUT") == puts


@pytest.mark.parametrize("mode", ["DELETE", "WAL"])
async def test_a_stored_database_loses_a_key_and_stays_one(mirror: Mirror, tmp_path: Path, mode: str) -> None:
    file = tmp_path / "of-the-user.db"
    with closing(sqlite3.connect(file)) as db, db:
        _ = db.execute(f"PRAGMA journal_mode={mode}")
        _ = db.execute("CREATE TABLE notes(id INTEGER PRIMARY KEY, body TEXT)")
        _ = db.executemany("INSERT INTO notes(body) VALUES (?)", [("kept",), (f"API_KEY={KEY}",)])
    await mirror.put("workspace/of-the-user.db", file.read_bytes())
    _ = await clean(mirror)
    stored = mirror.stored("workspace/of-the-user.db") or b""
    assert KEY.encode() not in stored
    _ = file.write_bytes(stored)
    with closing(sqlite3.connect(file)) as db:
        assert db.execute("SELECT * FROM notes").fetchall() == [(1, "kept"), (2, f"API_KEY={hidden(KEY)}")]


async def test_the_mirror_finds_nothing_to_settle_afterwards(mirror: Mirror) -> None:
    # Given files that the mirror has stored, which are then cleaned on both sides.
    for rel, text in DIRTY.items():
        _ = mirror.write(rel, text)
    assert (await mirror.run()).pushed == len(DIRTY)
    _ = await clean(mirror)
    clean_folder(mirror.agent_dir, COPIES, IsolatedCalls(), whose="the agent")
    written = mirror.store_writes()
    # When the mirror compares them.
    report = await mirror.run()
    # Then they are equal, and it neither moves nor keeps a second copy of one.
    assert not report.changed
    assert mirror.store_writes() == written
    assert {rel: mirror.stored(rel) for rel in CLEAN} == CLEAN == {rel: mirror.read(rel) for rel in CLEAN}
    assert not (mirror.agent_dir / "workspace/conflicts").exists()


def lose_each_row_once(mirror: Mirror, patch: pytest.MonkeyPatch) -> None:
    """Have the database fail when the engine wants to say which version of a file it has just stored."""
    write, puts = workspace_mirror_entry_dao.upsert, set[str]()

    async def upsert(row: WorkspaceMirrorEntryRecord) -> None:
        if row.path not in puts and mirror.world.s3.state.count("PUT", mirror.key(row.path)) > 1:
            puts.add(row.path)
            raise PoolCheckoutTimeoutError("the database does not answer")
        await write(row)

    patch.setattr(workspace_mirror_entry_dao, "upsert", upsert)


@pytest.mark.parametrize("trouble", ["none", "a database that does not answer", "a store that does not answer"])
async def test_what_the_guest_did_last_still_counts(
    mirror: Mirror, monkeypatch: pytest.MonkeyPatch, trouble: str
) -> None:
    # Given two stored files, of which the guest then changes one and deletes the other.
    for rel in (NOTES, OTHER):
        _ = mirror.write(rel, DIRTY[rel])
    _ = await mirror.run()
    newer = DIRTY[NOTES] + b"And one more line.\n"
    _ = mirror.write(NOTES, newer)
    mirror.agent_dir.joinpath(OTHER).unlink()
    # When both sides are cleaned before the mirror comes to it, and some attempts end right after they stored a file.
    ended = 0
    with monkeypatch.context() as patch:
        match trouble:
            case "a database that does not answer":
                lose_each_row_once(mirror, patch)
            case "a store that does not answer":
                faults = mirror.world.s3.state.put_faults
                faults.update({mirror.key(rel): "apply_then_500" for rel in (NOTES, OTHER)})
            case _:
                pass
        for _ in range(3):
            try:
                _ = await clean(mirror)
            except PoolCheckoutTimeoutError, StorageKeyPendingError:
                ended += 1
    assert ended == (0 if trouble == "none" else 2)
    clean_folder(mirror.agent_dir, COPIES, IsolatedCalls(), whose="the agent")
    mirror.world.s3.state.put_faults.clear()
    report = await mirror.run()
    # Then the newer text is the one that is kept, and the deleted file does not come back.
    newer = CLEAN[NOTES] + b"And one more line.\n"
    assert (report.conflicts, report.pulled) == (0, 0)
    assert (mirror.read(NOTES), mirror.read(OTHER)) == (newer, None)
    if trouble != "a store that does not answer":  # it takes no other change before somebody has confirmed the last
        assert (mirror.stored(NOTES), mirror.stored(OTHER)) == (newer, None)


async def test_a_file_that_changes_while_it_is_fetched_ends_the_attempt(mirror: Mirror) -> None:
    await put_all(mirror)
    mirror.world.s3.state.replace_next_get[mirror.key(NOTES)] = b"newer"
    with pytest.raises(StorageReadChangedError):
        _ = await clean(mirror)
    assert mirror.stored(NOTES) == b"newer"


async def test_a_file_that_changes_while_it_is_cleaned_ends_the_attempt(mirror: Mirror) -> None:
    await put_all(mirror)
    newer = DIRTY[NOTES] + b"newer"

    def change(_root: Path, _names: Sequence[str]) -> None:
        mirror.world.s3.state.objects[mirror.key(NOTES)] = newer

    with pytest.raises(StorageReadChangedError):
        _ = await clean(mirror, change)
    assert mirror.stored(NOTES) == newer
    # The next one has it.
    _ = await clean(mirror)
    assert mirror.stored(NOTES) == CLEAN[NOTES] + b"newer"


async def test_a_file_that_is_deleted_meanwhile_is_no_reason_to_stop(
    mirror: Mirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    await put_all(mirror)
    download = mirror.world.backend.download_to

    async def vanish(key: str, destination: BinaryIO, *, expected: StorageVersion, max_bytes: int) -> DownloadedObject:
        _ = mirror.world.s3.state.objects.pop(mirror.key(NOTES), None)
        return await download(key, destination, expected=expected, max_bytes=max_bytes)

    monkeypatch.setattr(mirror.world.backend, "download_to", vanish)
    log = await clean(mirror)
    assert mirror.stored(NOTES) is None
    assert mirror.stored(OTHER) == CLEAN[OTHER]
    assert "copy of a secret left" not in log


async def test_a_file_that_the_store_does_not_give_out_is_named(mirror: Mirror) -> None:
    await put_all(mirror)
    mirror.archive(NOTES)
    log = await clean(mirror)
    assert f"1 files of agent {mirror.agent_id} in the store may have a copy of a secret left" in log
    assert repr(mirror.key(NOTES)) in log
    assert mirror.stored(OTHER) == CLEAN[OTHER]


async def test_a_file_whose_last_change_nobody_has_confirmed_is_named(mirror: Mirror) -> None:
    # Given a file whose change was sent, but never answered.
    await put_all(mirror)
    faults = mirror.world.s3.state.put_faults
    faults[mirror.key(NOTES)] = "reject_500"
    # When that change is the one of the engine, the attempt ends, since it may have landed.
    with pytest.raises(StorageKeyPendingError) as raised:
        _ = await clean(mirror)
    assert raised.value.sent
    faults.clear()
    # From then on nobody may change the file, which must not keep the agent for ever.
    log = await clean(mirror)
    assert repr(mirror.key(NOTES)) in log
    assert mirror.stored(NOTES) == DIRTY[NOTES]
    assert mirror.stored(OTHER) == CLEAN[OTHER]


async def test_a_file_that_the_plan_has_no_room_for_is_named(mirror: Mirror) -> None:
    await put_all(mirror)
    await mirror.put("workspace/large.md", large := DIRTY[NOTES] * 50)
    mirror.world.scale(storage_bytes=1024, file_bytes=1024)
    log = await clean(mirror)
    assert repr(mirror.key("workspace/large.md")) in log
    assert mirror.stored("workspace/large.md") == large
    # One that takes no more room than before is changed all the same.
    assert mirror.stored(NOTES) == CLEAN[NOTES]


@pytest.mark.parametrize("request_of_it", ["LIST", "GET", "HEAD", "PUT"])
async def test_a_store_that_refuses_the_engine_ends_the_attempt(mirror: Mirror, request_of_it: str) -> None:
    await put_all(mirror)
    key = f"{mirror.agent_id}/" if request_of_it == "LIST" else mirror.key(NOTES)
    mirror.world.s3.state.throttles[request_of_it, key] = Throttle(403, "AccessDenied", 1)
    with pytest.raises((ClientError, StorageKeyPendingError)):
        _ = await clean(mirror)
    assert mirror.stored(NOTES) == DIRTY[NOTES]


async def test_a_ledger_that_is_down_ends_the_attempt(mirror: Mirror, monkeypatch: pytest.MonkeyPatch) -> None:
    await put_all(mirror)

    async def down(*_args: object) -> None:
        raise StorageAccountingUnavailableError

    with monkeypatch.context() as patch:
        patch.setattr(quota_s3, "reserve_write", down)
        with pytest.raises(StorageAccountingUnavailableError):
            _ = await clean(mirror)
    _ = await clean(mirror)
    assert {rel: mirror.stored(rel) for rel in CLEAN} == CLEAN


async def test_a_full_disk_ends_the_attempt_before_anything_is_fetched(
    mirror: Mirror, monkeypatch: pytest.MonkeyPatch
) -> None:
    await put_all(mirror)
    with monkeypatch.context() as patch:
        _ = full_disk(patch)
        with pytest.raises(OSError, match="headroom is short"):
            _ = await clean(mirror)
    assert mirror.world.s3.state.count("GET") == 0


async def test_a_file_that_costs_a_process_is_named_and_the_others_are_done(mirror: Mirror) -> None:
    await put_all(mirror)
    costly = b"costly " + DIRTY[NOTES]
    await mirror.put("workspace/costly.md", costly)

    def die(root: Path, names: Sequence[str]) -> None:
        others = [name for name in names if root.joinpath(name).read_bytes() != costly]
        if len(others) < len(names):
            # What the process has done by then, nobody is told.
            _ = guest_secret_files.clean_files(root, others, COPIES)
            raise LostCallError("its process ended with -9")

    log = await clean(mirror, die)
    assert f"{mirror.key('workspace/costly.md')!r} (it cost a process)" in log
    assert {rel: mirror.stored(rel) for rel in CLEAN} == CLEAN


@pytest.mark.parametrize("end", ["-journal", "-wal"])
@pytest.mark.parametrize("left", [b"the other half", b""])
async def test_a_database_that_a_lost_process_has_left_half_done_is_not_put_back(
    mirror: Mirror, left: bytes, end: str
) -> None:
    await mirror.put("workspace/costly.db", DIRTY[NOTES])

    def die(root: Path, names: Sequence[str]) -> None:
        for name in names:
            _ = root.joinpath(name).write_bytes(CLEAN[NOTES])
            _ = root.joinpath(f"{name}{end}").write_bytes(left)
        raise LostCallError("its process ended with -9")

    log = await clean(mirror, die)
    assert f"{mirror.key('workspace/costly.db')!r} (it cost a process)" in log
    # One with nothing in its journal is all there.
    assert mirror.stored("workspace/costly.db") == (DIRTY if left else CLEAN)[NOTES]


async def test_a_database_whose_journal_is_stored_apart_stays_as_it_is(mirror: Mirror) -> None:
    # A journal without its database, or one for a database that has changed since, would destroy that.
    apart = {"workspace/a.db": DIRTY[NOTES], "workspace/a.db-wal": DIRTY[OTHER]}
    for rel, text in {**DIRTY, **apart}.items():
        await mirror.put(rel, text)
    log = await clean(mirror)
    assert {rel: mirror.stored(rel) for rel in apart} == apart
    assert all(repr(mirror.key(rel)) in log for rel in apart)
    assert {rel: mirror.stored(rel) for rel in CLEAN} == CLEAN


async def test_no_name_that_a_store_allows_is_in_the_way(mirror: Mirror) -> None:
    # Given names that no folder can have, or not both, and one that the engine cannot write.
    objects = mirror.world.s3.state.objects
    deep = f"workspace/{'a' * 200}/{'b' * 200}/{'c' * 200}/{'d' * 200}.md"
    longest = f"workspace/{'e' * 300}.md"
    names = (deep, longest, "workspace/both", "workspace/both/of-them.md", "workspace/-rf", "workspace/%s {} \n.md")
    for rel in names:
        objects[mirror.key(rel)] = DIRTY[NOTES]
    objects[mirror.key("workspace//of-nobody.md")] = DIRTY[NOTES]
    # When they are cleaned.
    log = await clean(mirror)
    # Then only the last one is left.
    assert {rel: mirror.stored(rel) for rel in names} == dict.fromkeys(names, CLEAN[NOTES])
    assert mirror.stored("workspace//of-nobody.md") == DIRTY[NOTES]
    assert "1 files of agent" in log


async def test_a_name_with_a_key_in_it_is_not_shown(mirror: Mirror) -> None:
    await mirror.put(f"workspace/{KEY}.md", DIRTY[NOTES])
    mirror.archive(f"workspace/{KEY}.md")
    log = await clean(mirror)
    assert hidden(KEY) in log
    assert KEY not in log


async def test_no_more_than_a_part_of_the_files_is_on_the_disk_at_once(
    mirror: Mirror, temporary: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await put_all(mirror)
    monkeypatch.setattr(guest_secret_files, "_MOST_FILES", 3)
    seen: list[int] = []

    def look(root: Path, names: Sequence[str]) -> None:
        assert [root.parent] == [temporary]
        seen.append(len(names))
        assert len(names_in(temporary)) == 1

    _ = await clean(mirror, look)
    assert seen == [3, 1]
    assert names_in(temporary) == []
    assert {rel: mirror.stored(rel) for rel in CLEAN} == CLEAN


async def test_what_an_engine_that_was_stopped_has_fetched_is_removed(mirror: Mirror, temporary: Path) -> None:
    # Given files that an earlier attempt could not remove any more, and those that another one works on.
    ours, theirs = (temporary / f"maraclaw-stored-files-{agent}-abc" for agent in (mirror.agent_id, UUID(int=7)))
    for folder in (ours, theirs):
        folder.mkdir()
        _ = folder.joinpath("0").write_bytes(DIRTY[NOTES])
    # When the stored files of the agent are cleaned.
    await put_all(mirror)
    _ = await clean(mirror)
    # Then only the others are left.
    assert names_in(temporary) == [theirs.name]


async def test_nothing_more_is_fetched_when_the_time_is_up(mirror: Mirror, monkeypatch: pytest.MonkeyPatch) -> None:
    await put_all(mirror)
    monkeypatch.setattr(guest_secret_files, "_MOST_FILES", 1)
    monkeypatch.setattr(guest_secret_files, "_SECONDS_FOR_ALL", -1.0)
    log = await clean(mirror)
    assert mirror.world.s3.state.count("GET") == 1
    assert "the time is up" in log
