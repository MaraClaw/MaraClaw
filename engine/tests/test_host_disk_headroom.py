"""The host disk headroom check: when it refuses, what it measures and when it is off; and the tree size it is given."""

import errno
import os
import shutil
from pathlib import Path

import pytest

from app.services.host_disk_headroom import ENTRIES_PER_DEADLINE_CHECK, require_headroom, tree_bytes
from host_disk_fakes import FLOOR, Ticks, fake_disk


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
