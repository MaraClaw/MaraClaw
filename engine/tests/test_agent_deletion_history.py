"""The archive's history file: written and checked a bounded page at a time, rebuilt from scratch, never a foreign one."""

import errno
import os
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from math import ceil
from pathlib import Path
from typing import BinaryIO, Self
from uuid import uuid4

import pytest

from app.records.agent_deletion_cleanup import AgentDeletionCleanupRecord, HistoryPiece
from app.services import agent_deletion_archive
from app.services.agent_deletion_archive import publish_deletion_archive
from app.services.agent_deletion_history import HistoryIncompleteError
from deletion_archive_fixtures import MemoryHistory, cross_device_with_room, make_job, roomy_disk, tree_contents

LONG = bytes(range(65, 91)) * 25


@pytest.fixture(autouse=True)
def roomy_host_disk(monkeypatch: pytest.MonkeyPatch) -> None:
    _ = roomy_disk(monkeypatch)


def staging_of(job: AgentDeletionCleanupRecord) -> Path:
    return job.archive_path.with_name(f".{job.archive_path.name}.pending")


def test_the_history_is_written_and_then_checked_one_bounded_page_at_a_time(tmp_path: Path) -> None:
    # Given 41 pieces that a read serves 4 at a time.
    job, history = make_job(tmp_path, MemoryHistory(data=LONG, piece=16, page=4))
    pages = [*range(0, job.history_pieces, 4), job.history_pieces]
    # When the archive is published, and the publication replayed against the published archive.
    publish_deletion_archive(job, history)
    published = list(history.calls)
    publish_deletion_archive(job, history)
    # Then each pass asked for the pages in order, one after the other, and the file is the history.
    assert published == pages
    assert history.calls == pages * 2
    assert ceil(job.history_pieces / 4) == len(pages) - 1
    assert (job.archive_path / "task_history.json").read_bytes() == LONG


class ReadSpy:
    """A file whose reads are recorded."""

    def __init__(self, stream: BinaryIO, sizes: list[int]) -> None:
        self.stream = stream
        self.sizes = sizes

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.stream.close()

    def fileno(self) -> int:
        return self.stream.fileno()

    def read(self, size: int = -1) -> bytes:
        self.sizes.append(size)
        return self.stream.read(size)


def test_checking_a_published_archive_reads_its_history_a_piece_at_a_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a published archive whose history is 41 pieces of 16 bytes.
    job, history = make_job(tmp_path, MemoryHistory(data=LONG, piece=16, page=4))
    publish_deletion_archive(job, history)
    sizes: list[int] = []
    fdopen = os.fdopen
    monkeypatch.setattr(os, "fdopen", lambda fd, mode: ReadSpy(fdopen(fd, mode), sizes))
    # When the archive is read back for the replay.
    publish_deletion_archive(job, history)
    # Then it was read in pieces of at most 16 bytes, never whole, and every piece was read.
    assert len(sizes) >= job.history_pieces
    assert all(0 < size <= 16 for size in sizes)


def build_conflict(job: AgentDeletionCleanupRecord, history: MemoryHistory, conflict: str, outside: Path) -> None:
    """An archive at the job's path that is not the job's: its marker or its history is another's, or a link."""
    outside.mkdir()
    archive = job.archive_path
    archive.mkdir(parents=True)
    _ = (archive / ".deletion-cleanup").write_text(str(uuid4()) if conflict == "other agent" else str(job.agent_id))
    _ = (archive / "task_history.json").write_bytes(
        {"other text": history.data[:-1] + b"?", "shorter": history.data[:-1], "longer": history.data + b"\n"}.get(
            conflict, history.data
        )
    )
    if conflict == "no marker":
        (archive / ".deletion-cleanup").unlink()
    if conflict == "no history":
        (archive / "task_history.json").unlink()
    if conflict == "marker is a link":
        _ = (outside / "marker").write_text(str(job.agent_id))
        (archive / ".deletion-cleanup").unlink()
        (archive / ".deletion-cleanup").symlink_to(outside / "marker")
    if conflict == "history is a link":
        _ = (outside / "history").write_bytes(history.data)
        (archive / "task_history.json").unlink()
        (archive / "task_history.json").symlink_to(outside / "history")
    if conflict == "history is a directory":
        (archive / "task_history.json").unlink()
        (archive / "task_history.json").mkdir()
    if conflict == "archive is a link":
        archive.rename(outside / "real")
        archive.symlink_to(outside / "real", target_is_directory=True)


@pytest.mark.parametrize(
    "conflict",
    [
        "other agent",
        "no marker",
        "marker is a link",
        "other text",
        "shorter",
        "longer",
        "no history",
        "history is a link",
        "history is a directory",
        "archive is a link",
    ],
)
def test_an_archive_that_is_not_this_jobs_is_refused_and_the_workspace_stays(tmp_path: Path, conflict: str) -> None:
    # Given an archive at the job's path with another agent's marker, a history that differs by a byte, a missing
    # piece of identity, or a link to something that looks right.
    job, history = make_job(tmp_path)
    build_conflict(job, history, conflict, tmp_path / "outside")
    workspace, outside = tree_contents(job.workspace_path), tree_contents(tmp_path / "outside")
    # When cleanup publishes it.
    with pytest.raises(OSError, match="Deleted-agent archive"):
        publish_deletion_archive(job, history)
    # Then the conflict is refused without removing the workspace or touching anything behind a link.
    assert tree_contents(job.workspace_path) == workspace
    assert tree_contents(tmp_path / "outside") == outside


@pytest.mark.parametrize("kind", ["a link to a directory", "a file"])
def test_a_staging_path_that_is_not_a_directory_is_never_followed_or_removed(tmp_path: Path, kind: str) -> None:
    # Given something foreign where the staging directory goes.
    job, history = make_job(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    _ = (outside / "keep").write_text("kept")
    staging = staging_of(job)
    staging.parent.mkdir(parents=True)
    if kind == "a file":
        _ = staging.write_text("foreign")
    else:
        staging.symlink_to(outside, target_is_directory=True)
    # When cleanup publishes.
    with pytest.raises(OSError, match="staging"):
        publish_deletion_archive(job, history)
    # Then it was left as found, and so were the workspace and what the link led to.
    assert staging.is_symlink() is (kind != "a file")
    assert (outside / "keep").read_text() == "kept"
    assert (job.workspace_path / "SOUL.md").read_text() == "Workspace"
    assert not job.archive_path.exists()


@pytest.mark.parametrize("fault", ["a missing piece", "a repeated piece", "an early end", "a changed total"])
def test_a_history_that_is_not_the_one_frozen_is_never_published_and_the_retry_finishes(
    tmp_path: Path, fault: str
) -> None:
    # Given pieces from the database with a gap, a repeat, a missing tail or totals that do not match the job.
    job, history = make_job(tmp_path, MemoryHistory(data=LONG, piece=16, page=4))

    def faulty(after: int) -> Sequence[HistoryPiece]:
        page = list(history(after))
        match fault:
            case "a missing piece" if after == 4:
                return page[1:]
            case "a repeated piece" if after == 4:
                return [page[0], *page]
            case "an early end" if after >= 8:
                return page[:0]
            case _:
                return page

    broken = replace(job, history_bytes=job.history_bytes + 1) if fault == "a changed total" else job
    # When cleanup publishes them.
    with pytest.raises(HistoryIncompleteError):
        publish_deletion_archive(broken, faulty)
    # Then no archive exists, the workspace is held in staging, and the retry with the true history publishes one.
    assert not job.archive_path.exists()
    assert (staging_of(job) / "SOUL.md").read_text() == "Workspace"
    publish_deletion_archive(job, history)
    assert (job.archive_path / "task_history.json").read_bytes() == LONG
    assert (job.archive_path / "SOUL.md").read_text() == "Workspace"
    assert list(job.archive_path.parent.iterdir()) == [job.archive_path]


def test_a_publication_cut_off_inside_the_history_is_rewritten_and_never_appended_twice(tmp_path: Path) -> None:
    # Given a publication whose pages stop arriving after the second one, leaving a partial file in staging.
    job, history = make_job(tmp_path, MemoryHistory(data=LONG, piece=16, page=2))

    def failing(after: int) -> Sequence[HistoryPiece]:
        if after >= 4:
            raise OSError(errno.EIO, "pages stopped")
        return history(after)

    with pytest.raises(OSError, match="pages stopped"):
        publish_deletion_archive(job, failing)
    assert 0 < (staging_of(job) / "task_history.json").stat().st_size < len(LONG)
    # When the job is replayed.
    publish_deletion_archive(job, history)
    # Then the history is the frozen one once, not the partial text with the whole after it.
    assert (job.archive_path / "task_history.json").read_bytes() == LONG


@pytest.mark.parametrize("cross", [False, True])
def test_workspace_entries_named_like_the_archives_files_are_replaced_and_never_followed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cross: bool
) -> None:
    # Given a workspace the guest filled with a link named task_history.json and a directory named like the marker.
    job, history = make_job(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    _ = (outside / "target").write_text("untouched")
    (job.workspace_path / "task_history.json").symlink_to(outside / "target")
    (job.workspace_path / ".deletion-cleanup").mkdir()
    _ = (job.workspace_path / ".deletion-cleanup" / "inner").write_text("inner")
    if cross:
        _ = cross_device_with_room(monkeypatch)
    # When the archive is published.
    publish_deletion_archive(job, history)
    # Then the archive's own files are regular files with the frozen history and the marker, and the link's target is as it was.
    archive = job.archive_path
    assert not (archive / "task_history.json").is_symlink()
    assert (archive / "task_history.json").read_bytes() == history.data
    assert (archive / ".deletion-cleanup").read_text() == str(job.agent_id)
    assert (outside / "target").read_text() == "untouched"


@contextmanager
def recorded(
    monkeypatch: pytest.MonkeyPatch, log: list[tuple[str, int]], staged: Path | None = None
) -> Generator[None]:
    """Log each reservation as (kind, bytes); with `staged`, also what its history file holds on disk at each resize."""
    reserve = agent_deletion_archive.reserve_headroom

    @contextmanager
    def recording(path: Path, expected_bytes: int = 0) -> Generator[object]:
        log.append(("reserve", expected_bytes))
        with reserve(path, expected_bytes) as reservation:

            class Spy:
                def resize(self, remaining_bytes: int) -> None:
                    if staged is not None:
                        written = staged / "task_history.json"
                        log.append(("on_disk", written.stat().st_size if written.exists() else 0))
                    log.append(("resize", remaining_bytes))
                    reservation.resize(remaining_bytes)

            yield Spy()
        log.append(("release", 0))

    with monkeypatch.context() as patch:
        patch.setattr(agent_deletion_archive, "reserve_headroom", recording)
        yield


def test_a_cross_device_copy_holds_the_history_then_the_workspace_too_and_gives_room_back_as_it_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given an archive on another filesystem and a history of 41 pieces.
    job, history = make_job(tmp_path, MemoryHistory(data=LONG, piece=16, page=4))
    _ = cross_device_with_room(monkeypatch)
    log: list[tuple[str, int]] = []
    # When it is published.
    with recorded(monkeypatch, log):
        publish_deletion_archive(job, history)
    # Then one reservation started with the history, grew by the measured workspace once the rename crossed filesystems,
    # shrank to the history when the copy landed and then by each page written, and was given back after the archive was
    # published, never charged twice.
    held = [size for kind, size in log if kind in ("reserve", "resize")]
    assert log[0] == ("reserve", len(LONG))
    assert log[1] == ("resize", len("Workspace") + len(LONG))
    assert held[2] == len(LONG)
    assert held[1:] == sorted(held[1:], reverse=True)
    assert held[-1] == 0
    assert [kind for kind, _ in log].count("reserve") == 1
    assert log[-1] == ("release", 0)
    assert not job.workspace_path.exists()


def test_an_in_place_publication_holds_the_history_alone_and_gives_room_back_as_it_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given an archive on the workspace's filesystem and a history of 41 pieces.
    job, history = make_job(tmp_path, MemoryHistory(data=LONG, piece=16, page=4))
    log: list[tuple[str, int]] = []
    # When it is published.
    with recorded(monkeypatch, log):
        publish_deletion_archive(job, history)
    # Then the reservation was the history, no larger at any time, shrank page by page to nothing and was given back.
    held = [size for kind, size in log if kind in ("reserve", "resize")]
    assert held[0] == len(LONG)
    assert held == sorted(held, reverse=True)
    assert held[-1] == 0
    assert [kind for kind, _ in log].count("reserve") == 1
    assert log[-1] == ("release", 0)


@pytest.mark.parametrize("cross", [False, True], ids=["in place", "across filesystems"])
def test_room_is_given_back_only_for_history_bytes_already_flushed_to_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cross: bool
) -> None:
    # Given a history of 41 pieces, 11 pages, small enough for the file's write buffer to hold it whole.
    job, history = make_job(tmp_path, MemoryHistory(data=LONG, piece=16, page=4))
    if cross:
        _ = cross_device_with_room(monkeypatch)
    log: list[tuple[str, int]] = []
    # When it is published.
    with recorded(monkeypatch, log, staging_of(job)):
        publish_deletion_archive(job, history)
    # Then each time room was given back for the history written so far, the file already held at least those bytes.
    pages = [(log[index - 1][1], remaining) for index, (kind, remaining) in enumerate(log) if kind == "resize"]
    given_back = [(on_disk, remaining) for on_disk, remaining in pages if remaining < len(LONG)]
    assert len(given_back) == ceil(job.history_pieces / 4)
    assert all(on_disk >= len(LONG) - remaining for on_disk, remaining in given_back)
