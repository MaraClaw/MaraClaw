"""The host disk headroom check: when it refuses, what it measures, when it is off and what copies in flight hold.

Reservations are real files in a ledger of the test's own, taken by this process and by processes of their own; only the
disk's free bytes are faked. Also the tree size a copy is given.
"""

import errno
import os
import shutil
import stat
from pathlib import Path

import pytest

from app.services.host_disk_headroom import ENTRIES_PER_DEADLINE_CHECK, require_headroom, reserve_headroom, tree_bytes
from app.services.host_disk_ledger import ADMISSION, HOLD_SUFFIX
from headroom_process_fixtures import HostView, Workers, hold_room, race_for_room, workers
from host_disk_fakes import FLOOR, Ticks, fake_disk, room_left

__all__ = ["workers"]


@pytest.mark.parametrize(
    ("free", "expected_bytes"),
    [pytest.param(FLOOR, 0, id="the floor"), pytest.param(FLOOR + 100, 100, id="the floor and the expected write")],
)
def test_a_volume_with_the_floor_and_the_expected_write_free_is_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, free: int, expected_bytes: int
) -> None:
    _ = fake_disk(monkeypatch, free=free)
    require_headroom(tmp_path, expected_bytes)


@pytest.mark.parametrize(
    ("free", "expected_bytes"),
    [
        pytest.param(FLOOR - 1, 0, id="a byte under the floor"),
        pytest.param(FLOOR + 99, 100, id="a byte under the floor and the expected write"),
    ],
)
def test_a_volume_short_of_the_floor_plus_the_expected_write_is_refused_as_a_full_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, free: int, expected_bytes: int
) -> None:
    _ = fake_disk(monkeypatch, free=free)
    with pytest.raises(OSError, match="headroom") as raised:
        require_headroom(tmp_path, expected_bytes)
    assert raised.value.errno == errno.ENOSPC


def test_a_floor_of_zero_turns_the_check_off_without_reading_the_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    disk = fake_disk(monkeypatch, free=0, floor=0)
    require_headroom(tmp_path, 10**12)
    assert disk.asked == []


def test_a_path_that_does_not_exist_yet_is_measured_at_its_nearest_existing_ancestor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    disk = fake_disk(monkeypatch, free=FLOOR)
    require_headroom(tmp_path / "not" / "created" / "yet")
    assert disk.asked == [tmp_path]
    assert not (tmp_path / "not").exists()


def assert_refused(path: Path, expected_bytes: int) -> None:
    with pytest.raises(OSError, match="headroom") as raised, reserve_headroom(path, expected_bytes):
        pass
    assert raised.value.errno == errno.ENOSPC


def test_a_reservation_leaves_the_next_copy_only_the_rest_of_the_room(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given room for the floor and 150 bytes, and a copy that holds 100 of them.
    disk = fake_disk(monkeypatch, free=FLOOR + 150)
    with reserve_headroom(tmp_path, 100):
        # Then the next copy may have the other 50 and not a byte more.
        assert room_left(tmp_path, disk.free) == 50
        assert_refused(tmp_path, 51)
    # And all of it once the first one is over.
    assert room_left(tmp_path, disk.free) == 150


def test_a_refusal_holds_nothing_and_the_same_request_goes_through_once_room_returns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    disk = fake_disk(monkeypatch, free=FLOOR + 99)
    assert_refused(tmp_path, 100)
    assert room_left(tmp_path, disk.free) == 99
    disk.free = FLOOR + 100
    with reserve_headroom(tmp_path, 100):
        assert room_left(tmp_path, disk.free) == 0


def test_a_copy_that_fails_gives_its_room_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    disk = fake_disk(monkeypatch, free=FLOOR + 150)
    with pytest.raises(RuntimeError, match="copy failed"), reserve_headroom(tmp_path, 100):
        raise RuntimeError("copy failed")
    assert room_left(tmp_path, disk.free) == 150


def test_resizing_counts_only_what_the_copy_has_still_to_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Given a copy holding 100 of the 150 bytes of room.
    disk = fake_disk(monkeypatch, free=FLOOR + 150)
    with reserve_headroom(tmp_path, 100) as reservation:
        # When it has written 60 bytes, the disk shows them used, and held a second time they leave no room at all.
        disk.free = FLOOR + 90
        assert room_left(tmp_path, disk.free) == -1
        # Then telling the ledger what remains counts them once: 90 free, 40 still to come.
        reservation.resize(40)
        assert room_left(tmp_path, disk.free) == 50
        # And what remains may grow again as far as the room goes, ...
        reservation.resize(90)
        assert room_left(tmp_path, disk.free) == 0
        with pytest.raises(OSError, match="headroom") as grown:
            reservation.resize(91)
        assert grown.value.errno == errno.ENOSPC
        # ... a refused growth leaves the claim as it was, and a copy past what it expected has nothing left to hold.
        assert room_left(tmp_path, disk.free) == 0
        reservation.resize(-5)
        assert room_left(tmp_path, disk.free) == 90


def test_volumes_on_different_devices_do_not_charge_one_another(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given the temporary directory's device and the system's /dev, each with room for the floor and 100 bytes.
    system = Path("/dev/headroom-check")
    assert system.parent.stat().st_dev != tmp_path.stat().st_dev
    disk = fake_disk(monkeypatch, free=FLOOR + 100)
    # Then a copy holds nothing of the other device's room, and takes it from every directory of its own.
    with reserve_headroom(tmp_path, 100):
        assert room_left(system, disk.free) == 100
        assert room_left(tmp_path / "elsewhere", disk.free) == 0
    with reserve_headroom(system, 100):
        assert room_left(tmp_path, disk.free) == 100


def test_a_floor_of_zero_reserves_nothing_and_leaves_no_ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    disk = fake_disk(monkeypatch, free=0, floor=0)
    with reserve_headroom(tmp_path, 10**12) as reservation:
        reservation.resize(10**12)
    assert disk.asked == []
    assert list(disk.ledger.iterdir()) == []


def test_a_plain_check_counts_the_room_running_copies_hold(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _ = fake_disk(monkeypatch, free=FLOOR + 150)
    with reserve_headroom(tmp_path, 100):
        require_headroom(tmp_path, 50)
        with pytest.raises(OSError, match="headroom"):
            require_headroom(tmp_path, 51)
    require_headroom(tmp_path, 150)


def test_the_ledger_is_private_and_never_follows_a_link(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    disk = fake_disk(monkeypatch, free=FLOOR + 150)
    directory = disk.ledger / str(tmp_path.stat().st_dev)
    with reserve_headroom(tmp_path, 100):
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700
        assert {stat.S_IMODE(path.stat().st_mode) for path in directory.iterdir()} == {0o600}
    # Given the admission lock replaced by a link to somebody's file.
    victim = tmp_path / "victim.txt"
    _ = victim.write_text("keep", encoding="utf-8")
    (directory / ADMISSION).unlink()
    (directory / ADMISSION).symlink_to(victim)
    # Then admission refuses to follow it, and the file is as it was.
    with pytest.raises(OSError) as linked, reserve_headroom(tmp_path, 1):
        pass
    assert linked.value.errno == errno.ELOOP
    assert victim.read_text(encoding="utf-8") == "keep"


def test_a_write_that_stops_short_still_records_the_whole_amount(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given room for a 5 GiB copy and 1 GiB more, on a filesystem that takes at most 3 bytes of an amount per write.
    copy = 5 * 1024**3
    disk = fake_disk(monkeypatch, free=FLOOR + copy + 1024**3)
    pwrite = os.pwrite

    def stopping_short(descriptor: int, data: bytes, offset: int) -> int:
        return pwrite(descriptor, data[:3], offset)

    monkeypatch.setattr(os, "pwrite", stopping_short)
    # When the copy is reserved, the ledger holds all of it, not the three bytes (all zero) that the first write took.
    with reserve_headroom(tmp_path, copy):
        # Then the next copy is left the 1 GiB and not the whole disk.
        assert room_left(tmp_path, disk.free) == 1024**3


def test_a_resize_whose_write_fails_part_way_leaves_the_hold_as_it_was(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a copy holding 511 (0x01FF) of the room for 1,000, and a filesystem that takes one byte of the next amount
    # and then fails.
    disk = fake_disk(monkeypatch, free=FLOOR + 1000)
    pwrite = os.pwrite
    writes: list[int] = []

    def failing_part_way(descriptor: int, data: bytes, offset: int) -> int:
        writes.append(offset)
        if len(writes) == 1:
            return pwrite(descriptor, data[:1], offset)
        if len(writes) == 2:
            raise OSError(errno.ENOSPC, "No space left on device")
        return pwrite(descriptor, data, offset)

    with reserve_headroom(tmp_path, 511) as reservation:
        monkeypatch.setattr(os, "pwrite", failing_part_way)
        # When it grows to 512 (0x0200), the low byte lands and the rest does not: left so, 0x0100 would be held.
        with pytest.raises(OSError) as failed:
            reservation.resize(512)
        # Then the failure is raised and the copy still holds the 511 it held before.
        assert failed.value.errno == errno.ENOSPC
        assert room_left(tmp_path, disk.free) == 1000 - 511


def test_a_hold_whose_file_cannot_be_removed_is_still_released(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Given a copy holding 100 of the room for 150, whose hold file the filesystem refuses to remove.
    disk = fake_disk(monkeypatch, free=FLOOR + 150)
    unlink = Path.unlink

    def refusing(path: Path, missing_ok: bool = False) -> None:
        if path.suffix == HOLD_SUFFIX:
            raise OSError(errno.EIO, "Input/output error")
        unlink(path, missing_ok=missing_ok)

    # When the copy ends, the error is raised ...
    with monkeypatch.context() as broken, pytest.raises(OSError) as refused, reserve_headroom(tmp_path, 100):
        broken.setattr(Path, "unlink", refusing)
    assert refused.value.errno == errno.EIO
    # ... and the hold is released all the same: no later copy is charged for it.
    assert room_left(tmp_path, disk.free) == 150


def test_a_copy_in_another_process_keeps_its_room_until_it_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, workers: Workers
) -> None:
    # Given a copy in another process that holds 100 of the 150 bytes of room.
    disk = fake_disk(monkeypatch, free=FLOOR + 150)
    copying = workers.start(hold_room, HostView(str(disk.ledger), FLOOR, disk.free), str(tmp_path), 100)
    assert copying.heard() == "reserved"
    # Then this process is left the other 50 and refused more.
    assert room_left(tmp_path, disk.free) == 50
    assert_refused(tmp_path, 51)
    # And what the other copy tells the ledger it has written is room for this one,
    copying.say(("resize", 40))
    assert copying.heard() == "resized"
    assert room_left(tmp_path, disk.free) == 110
    # until the other copy ends and the whole room is free again.
    copying.finish()
    assert room_left(tmp_path, disk.free) == 150


def test_a_process_killed_mid_copy_gives_back_only_what_it_had_not_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, workers: Workers
) -> None:
    # Given a copy in another process holding 100 bytes, which then writes 60 of them and tells the ledger so.
    disk = fake_disk(monkeypatch, free=FLOOR + 150)
    copying = workers.start(hold_room, HostView(str(disk.ledger), FLOOR, disk.free), str(tmp_path), 100)
    assert copying.heard() == "reserved"
    disk.free = FLOOR + 90
    copying.say(("resize", 40))
    assert copying.heard() == "resized"
    assert room_left(tmp_path, disk.free) == 50
    # When it is killed outright, with no chance to release anything.
    copying.kill()
    # Then the 40 bytes it had not written are no longer held, while the 60 it wrote still take their room.
    assert room_left(tmp_path, disk.free) == 90
    assert_refused(tmp_path, 91)
    # And no record of the dead copy is left in the ledger.
    assert [path.name for path in (disk.ledger / str(tmp_path.stat().st_dev)).iterdir()] == [ADMISSION]


def test_processes_racing_for_room_for_one_copy_get_exactly_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, workers: Workers
) -> None:
    # Given room for one copy of 100 bytes and four processes asking for it at the same moment.
    disk = fake_disk(monkeypatch, free=FLOOR + 150)
    start = workers.barrier(4)
    view = HostView(str(disk.ledger), FLOOR, disk.free)
    racers = [workers.start(race_for_room, view, str(tmp_path), 100, start) for _ in range(4)]
    answers = [racer.heard() for racer in racers]
    # Then one is admitted and holds its room, and the other three are refused for lack of it.
    admitted = [racer for racer, answer in zip(racers, answers, strict=True) if answer == "reserved"]
    assert len(admitted) == 1
    assert answers.count(("refused", errno.ENOSPC)) == 3
    admitted[0].finish()


def _copied_bytes(root: Path) -> int:
    return sum(
        (Path(directory) / name).lstat().st_size
        for directory, _dirs, files in os.walk(root)
        for name in files
        if (Path(directory) / name).is_file() and not (Path(directory) / name).is_symlink()
    )


def test_a_tree_measures_what_a_symlink_keeping_copy_writes(tmp_path: Path) -> None:
    # Given nested files, a hard link, and symlinks to a large file and a directory outside the tree.
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "large.bin").write_bytes(b"x" * 5000)
    root = tmp_path / "root"
    (root / "sub" / "deeper").mkdir(parents=True)
    (root / "empty").mkdir()
    (root / "a.txt").write_bytes(b"a" * 10)
    (root / "sub" / "b.bin").write_bytes(b"b" * 100)
    (root / "sub" / "deeper" / "c").write_bytes(b"c" * 7)
    os.link(root / "a.txt", root / "sub" / "a-link")
    (root / "large-link").symlink_to(outside / "large.bin")
    (root / "outside-link").symlink_to(outside, target_is_directory=True)
    # When the tree is measured.
    measured = tree_bytes(root)
    # Then no symlink is followed or counted, each hard link counts as the copy writes it, and that is the copy's size.
    assert measured == 10 + 100 + 7 + 10
    assert measured == _copied_bytes(shutil.copytree(root, tmp_path / "copy", symlinks=True))


def test_a_missing_tree_is_empty(tmp_path: Path) -> None:
    assert tree_bytes(tmp_path / "missing") == 0


@pytest.mark.parametrize("shape", ["nested directories", "one large directory"])
def test_a_walk_past_its_deadline_raises_instead_of_returning_a_partial_total(tmp_path: Path, shape: str) -> None:
    # Given a tree the walk needs more clock reads for than its deadline allows (every read moves the clock a second).
    if shape == "nested directories":
        (tmp_path / "one" / "two" / "three").mkdir(parents=True)
        deadline = 3.0
    else:
        for index in range(ENTRIES_PER_DEADLINE_CHECK + 1):
            (tmp_path / f"{index}.txt").write_bytes(b"x")
        deadline = 2.0
    # When it is measured, it fails as a timeout, an OSError like the copy's own failures.
    with pytest.raises(TimeoutError) as raised:
        _ = tree_bytes(tmp_path, deadline, clock=Ticks())
    assert raised.value.errno == errno.ETIMEDOUT
    # And with time to spare the same tree is measured.
    expected = 0 if shape == "nested directories" else ENTRIES_PER_DEADLINE_CHECK + 1
    assert tree_bytes(tmp_path, 1000.0, clock=Ticks()) == expected
