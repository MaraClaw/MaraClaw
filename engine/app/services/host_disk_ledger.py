"""What running copies still have to write onto a volume, kept where every process that copies onto it can read it.

A volume's ledger is one directory. `admission.lock` is its mutex. Each reservation is a `<token>.hold` file holding the
bytes its owner has yet to write, and its owner keeps a `flock` on that file for as long as the reservation lives. The
kernel drops a lock the moment its process ends, however it ends, so a hold file that can be locked has no owner: it is a
copy that died, and the next reader deletes it and counts nothing of it. No pid, clock or timeout is involved, so none can
be reused, skewed or outlived, and nothing has to sweep the directory on a schedule.
"""

import errno
import fcntl
import os
from collections.abc import Generator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Final, final
from uuid import uuid4

ADMISSION: Final = "admission.lock"
HOLD_SUFFIX: Final = ".hold"
_AMOUNT_WIDTH: Final = 8
_PRIVATE_FILE: Final = 0o600
_PRIVATE_DIRECTORY: Final = 0o700


@dataclass(slots=True)
class Claim:
    """One reservation's hold file, locked by this process until `release`."""

    path: Path
    descriptor: int
    remaining: int

    def update(self, remaining: int) -> None:
        """Hold `remaining` bytes from now on, whole or not at all.

        A write that stops part-way leaves some bytes of the new amount beside some of the old one, which can come to
        less than either: a hold counted short. So a short write is finished, and one that fails is undone by writing
        the old amount again before the error is raised. Callers hold the volume's mutex, so no other process reads the
        file in between.
        """
        try:
            _write_amount(self.descriptor, remaining)
        except OSError:
            _write_amount(self.descriptor, self.remaining)
            raise
        self.remaining = remaining

    def release(self) -> None:
        """End the reservation: the file is closed, and its lock freed, even when it cannot be removed.

        Closing is what stops other copies counting the hold; removing the file only tidies up, and a file nobody holds
        is deleted by the next reader.
        """
        try:
            with suppress(FileNotFoundError):
                self.path.unlink()
        finally:
            os.close(self.descriptor)


@final
class Ledger:
    """The reservations on one volume, kept in `directory` (private to the engine's user, never followed through a link)."""

    def __init__(self, directory: Path) -> None:
        directory.parent.mkdir(mode=_PRIVATE_DIRECTORY, parents=True, exist_ok=True)
        directory.mkdir(mode=_PRIVATE_DIRECTORY, exist_ok=True)
        self._directory = directory

    @contextmanager
    def exclusive(self) -> Generator[None]:
        """Hold the volume's mutex: one thread or process at a time judges a request and records or changes a claim."""
        descriptor = os.open(self._directory / ADMISSION, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, _PRIVATE_FILE)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            yield
        finally:
            os.close(descriptor)

    def held(self, own: Claim | None = None) -> int:
        """Bytes the live reservations other than `own` have yet to write; the file of a dead one is deleted on the way."""
        with os.scandir(self._directory) as entries:
            return sum(
                _live_bytes(Path(entry.path))
                for entry in entries
                if entry.name.endswith(HOLD_SUFFIX) and (own is None or entry.name != own.path.name)
            )

    def claim(self, remaining: int) -> Claim:
        """Record a reservation of `remaining` bytes, locked by this process; call it inside `exclusive`."""
        path = self._directory / f"{uuid4().hex}{HOLD_SUFFIX}"
        claim = Claim(path, os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, _PRIVATE_FILE), 0)
        try:
            fcntl.flock(claim.descriptor, fcntl.LOCK_EX)
            claim.update(remaining)
        except BaseException:
            claim.release()
            raise
        return claim


def _write_amount(descriptor: int, remaining: int) -> None:
    """Write `remaining` at the start of a hold file.

    `pwrite` may take fewer bytes than it is given, so it goes on until all of them are in.
    """
    data = remaining.to_bytes(_AMOUNT_WIDTH, "little")
    written = 0
    while written < len(data):
        taken = os.pwrite(descriptor, data[written:], written)
        if taken <= 0:
            raise OSError(errno.EIO, "The host disk ledger could not record a reservation")
        written += taken


def _live_bytes(path: Path) -> int:
    """What the reservation file at `path` says its owner has yet to write; a file nobody holds is deleted and counts 0."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return 0
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return int.from_bytes(os.pread(descriptor, _AMOUNT_WIDTH, 0), "little")
        with suppress(FileNotFoundError):
            path.unlink()
        return 0
    finally:
        os.close(descriptor)
