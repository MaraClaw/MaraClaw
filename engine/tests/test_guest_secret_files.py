"""What the engine takes out of the files that a guest left in its folder, and what it leaves as it was."""

import errno
import gzip
import io
import json
import lzma
import os
import random
import re
import shutil
import signal
import sqlite3
import stat
import struct
import tarfile
import tempfile
import warnings
import zipapp
import zlib
from asyncio import create_subprocess_exec
from asyncio.subprocess import PIPE
from base64 import b64decode, b64encode
from collections.abc import Callable, Collection, Generator, Iterable, Iterator, Mapping, Sequence
from compression import zstd
from contextlib import closing, contextmanager
from itertools import count
from pathlib import Path
from typing import Final
from zipfile import ZIP_BZIP2, ZIP_DEFLATED, ZIP_LZMA, ZIP_ZSTANDARD, ZipFile, ZipInfo

import pytest
from pydantic import TypeAdapter

from app.services import guest_secret_copies, guest_secret_files as files, guest_secret_spellings
from app.services.guest_database_rebuild import quoted_sql
from app.services.guest_secret_copies import NO_SECRETS, SecretCopies
from app.services.isolated_calls import IsolatedCalls, LostCallError
from app.services.storage_runtime import guest_sqlite
from app.services.storage_runtime.guest_sqlite import GuestDatabase
from app.services.storage_runtime.local_contained import MAX_DEPTH
from guest_config_fakes import CallsInThisProcess, plant_journal, write_schema
from host_disk_fakes import full_disk, private_ledger
from im_token_cache_fakes import captured_app_log
from secret_copy_fakes import WRITTEN, WRITTEN_WITH_OTHERS, hidden, make_key
from test_guest_sqlite import wal_header

KEY: Final = make_key()
SHORT: Final = "hunter2"
COPIES: Final = SecretCopies([KEY, SHORT])
WORD: Final = max(re.findall("[0-9A-Za-z]+", KEY), key=len)  # one that a search index has
TEXT: Final = f"PORT=1\nAPI_KEY={KEY}\nDB_PASSWORD={SHORT}\nNEXT=2\n"
CLEAN: Final = f"PORT=1\nAPI_KEY={hidden(KEY)}\nDB_PASSWORD=xxxxxxx\nNEXT=2\n"
NAME: Final = "báo cáo tháng 12.txt"
ROWS: Final = TypeAdapter(list[tuple[object, ...]])

type Statement = str | tuple[str, Sequence[object]]


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> IsolatedCalls:
    """Calls without the other process, which would not see what a test replaces."""
    monkeypatch.setattr(IsolatedCalls, "call", CallsInThisProcess.call)
    _ = private_ledger(monkeypatch)
    return IsolatedCalls()


@pytest.fixture
def root(tmp_path: Path) -> Path:
    folder = tmp_path / "guest"
    folder.mkdir()
    return folder


def clean(root: Path, calls: IsolatedCalls, *but: str, copies: SecretCopies = COPIES) -> str:
    """Clean the folder, and answer what the engine says of it in its log."""
    with captured_app_log() as log:
        files.clean_folder(root, copies, calls, whose="guest 7", but=but)
    return "".join(line for line in log if "[CompanyTransfer]" in line)


def shown_in(root: Path) -> list[str]:
    """The files that still show a copy in their bytes."""
    found = (path for path in root.rglob("*") if path.is_file() and not path.is_symlink())
    return sorted(path.name for path in found if COPIES.spelled.shown(path.read_bytes()))


def look(path: Path) -> tuple[bytes, int, int, int]:
    """All that has to stay the same of a file in which nothing is replaced."""
    info = path.lstat()
    return path.read_bytes(), info.st_ino, info.st_mode, info.st_mtime_ns


def execute(db: sqlite3.Connection, statements: Iterable[Statement]) -> None:
    for statement in statements:
        sql, values = (statement, ()) if isinstance(statement, str) else statement
        _ = db.execute(sql, values)


def run(database: Path, *statements: Statement) -> None:
    with closing(sqlite3.connect(database)) as db, db:
        _ = db.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, False)
        execute(db, ("PRAGMA secure_delete=OFF", *statements))


def ask(database: Path, query: str) -> list[tuple[object, ...]]:
    with closing(sqlite3.connect(database)) as db:
        return ROWS.validate_python(db.execute(query).fetchall())


def make_gzip(path: Path, text: bytes = TEXT.encode()) -> None:
    _ = path.write_bytes(gzip.compress(text))


def make_zstd(path: Path, text: bytes = TEXT.encode()) -> None:
    _ = path.write_bytes(zstd.compress(text))


def make_zip(path: Path, text: bytes = TEXT.encode(), kind: int = ZIP_DEFLATED) -> None:
    with ZipFile(path, "w", kind) as archive:
        archive.writestr(ZipInfo("first.txt"), b"first")
        member = ZipInfo("notes/second.txt", (2024, 2, 29, 12, 30, 58))
        member.compress_type = kind
        archive.writestr(member, text)


def make_database(path: Path, text: str = TEXT) -> None:
    run(
        path,
        "CREATE TABLE notes(id INTEGER PRIMARY KEY, body TEXT)",
        ("INSERT INTO notes(body) VALUES ('kept'), (?)", (text,)),
        "CREATE INDEX by_body ON notes(body)",
    )


def make_plain(path: Path) -> None:
    _ = path.write_text(TEXT, encoding="utf-8")


KINDS: Final[Mapping[str, Callable[[Path], None]]] = {
    "plain": make_plain,
    "gzip": make_gzip,
    "zstd": make_zstd,
    "zip": make_zip,
    "database": make_database,
}


def is_clean(path: Path, kind: str) -> bool:
    """Whether everything is there but the copies."""
    if kind == "database":
        return ask(path, "SELECT body FROM notes ORDER BY id") == [("kept",), (CLEAN,)]
    if kind == "zip":
        with ZipFile(path) as archive:
            return [archive.read(info) for info in archive.infolist()] == [b"first", CLEAN.encode()]
    data = path.read_bytes()
    unpacked = gzip.decompress(data) if kind == "gzip" else zstd.decompress(data) if kind == "zstd" else data
    return unpacked == CLEAN.encode()


@pytest.mark.parametrize(
    ("name", "encode"),
    [
        (".env", str.encode),
        ("run.sh", lambda text: f"#!/bin/sh\n{text}exec app\n".encode()),
        ("log.jsonl", lambda text: b"\n".join(json.dumps({"n": n, "text": text}).encode() for n in range(3))),
        ("notes.txt", lambda text: text.partition("DB_PASSWORD")[0].encode("utf-16")),
        ("core.bin", lambda text: bytes(range(256)) + b"\xff\n" + text.encode() + b"\0\xfe" + bytes(range(256))),
    ],
)
def test_a_copy_in_a_file_is_replaced_where_it_stands(
    root: Path, calls: IsolatedCalls, name: str, encode: Callable[[str], bytes]
) -> None:
    # Given a file with a key and a password in it, that others may read.
    path = root / name
    _ = path.write_bytes(encode(TEXT))
    path.chmod(0o754)
    before = path.stat()
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then only their letters are others, and it is the same file with the same mode.
    after = path.stat()
    assert path.read_bytes() == encode(CLEAN)
    assert (after.st_ino, after.st_mode, after.st_size) == (before.st_ino, before.st_mode, before.st_size)
    assert "in 1 files of guest 7" in log
    assert "WARNING" not in log


def test_a_key_is_replaced_in_every_way_to_write_it(root: Path, calls: IsolatedCalls) -> None:
    # Given a file for each way to write a key.
    ways = {**WRITTEN, **WRITTEN_WITH_OTHERS}
    for number, way in enumerate(ways.values()):
        _ = (root / f"{number}.txt").write_text(f"before\n{way(KEY)}\nbehind\n", encoding="utf-8")
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then each file is as if a key without a meaning had been written there.
    assert f"in {len(ways)} files" in log
    assert shown_in(root) == []
    for number, way in enumerate(WRITTEN.values()):
        assert (root / f"{number}.txt").read_text(encoding="utf-8") == f"before\n{way(hidden(KEY))}\nbehind\n"


@pytest.mark.parametrize(
    ("encode", "decode"),
    [(b64encode, b64decode), (lambda text: text.hex().encode(), lambda text: bytes.fromhex(text.decode()))],
)
def test_a_copy_in_base64_or_hex_is_replaced(
    root: Path, calls: IsolatedCalls, encode: Callable[[bytes], bytes], decode: Callable[[bytes], bytes]
) -> None:
    # Given a text with a key, in an encoding that a program can undo.
    path = root / "secret.yaml"
    text = f"PORT=1\nAPI_KEY={KEY}\nNEXT=2\n".encode()
    _ = path.write_bytes(b"data: " + encode(text) + b"\nkind: Secret\n")
    # When the folder is cleaned.
    _ = clean(root, calls)
    # Then the key is gone, and what stands around it can still be decoded.
    assert shown_in(root) == []
    first, second, rest = path.read_bytes().split(b"\n", 2)
    decoded = decode(first.removeprefix(b"data: "))
    assert (len(decoded), second, rest) == (len(text), b"kind: Secret", b"")
    assert decoded.startswith(b"PORT=1\nAPI_KEY=")
    assert decoded.endswith(b"\nNEXT=2\n")


def test_a_copy_over_the_border_of_two_windows_is_replaced(
    root: Path, calls: IsolatedCalls, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a file that is read in many small windows, with a key at every distance from the end of one.
    monkeypatch.setattr(files, "_PIECE", 700)
    monkeypatch.setattr(guest_secret_spellings, "_AT_ONCE", 1024)
    monkeypatch.setattr(guest_secret_spellings, "_READ_AGAIN", 512)
    monkeypatch.setattr(guest_secret_spellings, "_LONGEST_COPY", 1024)
    path = root / "long.txt"
    text = "".join(f"{'word ' * (40 + n % 7)}{'.' * n}{KEY}\n" for n in range(300))
    _ = path.write_text(text, encoding="utf-8")
    # When the folder is cleaned.
    _ = clean(root, calls)
    # Then none of them is left, and nothing else is another.
    assert path.read_text(encoding="utf-8") == text.replace(KEY, hidden(KEY))


@pytest.mark.parametrize("mode", [0o000, 0o200, 0o440, 0o604])
@pytest.mark.parametrize("kind", KINDS)
def test_a_file_that_its_owner_may_not_open_is_clean_and_has_its_mode(
    root: Path, calls: IsolatedCalls, kind: str, mode: int
) -> None:
    # Given a file with a key, whose owner took a right to it away.
    path = root / "locked"
    KINDS[kind](path)
    path.chmod(mode)
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then it is clean, and still has that mode.
    assert stat.S_IMODE(path.stat().st_mode) == mode
    path.chmod(0o600)
    assert is_clean(path, kind)
    assert "WARNING" not in log


def test_a_file_has_its_mode_and_its_bytes_when_it_cannot_be_cleaned(root: Path, calls: IsolatedCalls) -> None:
    # Given an archive that ends too early, and that nobody may read.
    path = root / "locked.gz"
    make_gzip(path)
    _ = path.write_bytes(data := path.read_bytes()[:-9])
    path.chmod(0o000)
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then it is as it was, and the log says so.
    assert stat.S_IMODE(path.stat().st_mode) == 0o000
    path.chmod(0o600)
    assert path.read_bytes() == data
    assert "'locked.gz'" in log


@pytest.mark.parametrize("mode", [0o050, 0o500, 0o305])
@pytest.mark.parametrize("name", [".", "locked", "locked/below"])
def test_a_folder_without_a_right_is_opened_for_its_owner(
    root: Path, calls: IsolatedCalls, name: str, mode: int
) -> None:
    # Given a folder that its owner may not list, enter or change.
    path = root / "locked/below/archive.gz"
    path.parent.mkdir(parents=True)
    make_gzip(path)
    (root / name).chmod(mode)
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then what is in it is clean, and only the owner has got a right to it.
    assert stat.S_IMODE((root / name).stat().st_mode) == mode | 0o700
    assert is_clean(path, "gzip")
    assert "WARNING" not in log


def test_a_folder_that_belongs_to_somebody_else_is_named(
    root: Path, calls: IsolatedCalls, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a folder whose mode the engine may not change.
    for name in ("theirs", "ours"):
        (root / name).mkdir()
        make_plain(root / name / ".env")
    (root / "theirs").chmod(0o500)
    change = os.chmod

    def chmod(path: str, mode: int, *, dir_fd: int | None = None) -> None:
        if path == "theirs":
            raise PermissionError(errno.EPERM, "Operation not permitted")
        change(path, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "chmod", chmod)
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then the log names it, and the others are clean.
    assert "'theirs' (the engine has no right to it)" in log
    assert is_clean(root / "ours/.env", "plain")


def test_a_folder_that_the_engine_may_not_enter_is_named(
    root: Path, calls: IsolatedCalls, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a folder of another user, whose mode says nothing of it, below another one.
    for name in ("work/theirs", "work/ours"):
        (root / name).mkdir(parents=True)
        make_plain(root / name / ".env")
    opened = os.open

    def refuse(path: str, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
        if path == "theirs":
            raise PermissionError(errno.EACCES, "Permission denied")
        return opened(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", refuse)
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then the log names it, and the others are clean.
    assert "'work/theirs' (the engine has no right to it)" in log
    assert shown_in(root / "work/ours") == []
    assert "in 1 files" in log


@pytest.mark.parametrize("right", ["list", "search", "list,search"])
async def test_a_folder_that_the_system_locks_is_named(root: Path, calls: IsolatedCalls, right: str) -> None:
    # Given a folder that the system lets nobody list or enter, also its owner, as macOS can.
    (locked := root / "work/theirs").mkdir(parents=True)
    make_plain(locked / ".env")
    make_plain(root / "work/.env")
    denied = await create_subprocess_exec("/bin/chmod", "+a", f"everyone deny {right}", locked, stderr=PIPE)
    _ = await denied.communicate()
    if denied.returncode != 0:
        pytest.skip("the mode is all that can lock a folder here")
    # When the folder is cleaned.
    try:
        log = clean(root, calls)
    finally:
        freed = await create_subprocess_exec("/bin/chmod", "-N", locked)
        _ = await freed.wait()
    # Then the log names it, and the others are clean.
    assert "'work/theirs' (the engine has no right to it)" in log
    assert is_clean(root / "work/.env", "plain")


def test_a_folder_on_a_disk_that_fails_is_for_the_caller(
    root: Path, calls: IsolatedCalls, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a folder that cannot be read, which may pass.
    (root / "folder").mkdir()
    make_plain(root / "folder/.env")
    opened = os.open

    def fail(path: str, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
        if path == "folder":
            raise OSError(errno.EIO, "The disk fails")
        return opened(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", fail)
    # When the folder is cleaned, then the caller hears of it.
    with pytest.raises(OSError, match="The disk fails"):
        _ = clean(root, calls)


@pytest.mark.parametrize("kind", KINDS)
def test_both_names_of_one_file_are_clean(root: Path, calls: IsolatedCalls, kind: str) -> None:
    # Given a file with two names.
    KINDS[kind](root / "first")
    (root / "second").hardlink_to(root / "first")
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then no copy is left under either.
    assert is_clean(root / "first", kind)
    assert is_clean(root / "second", kind)
    assert "in 2 files" in log


@pytest.mark.parametrize("mode", [0o600, 0o400])
@pytest.mark.parametrize("kind", KINDS)
def test_a_second_name_does_not_change_a_file_that_stays(
    root: Path, calls: IsolatedCalls, kind: str, mode: int
) -> None:
    # Given a file that somebody else cleans, under a second name.
    kept, second = root / "openclaw.json", root / "notes/second"
    second.parent.mkdir()
    KINDS[kind](kept)
    kept.chmod(mode)
    second.hardlink_to(kept)
    before = look(kept)
    # When the folder is cleaned but for that one.
    _ = clean(root, calls, "openclaw.json")
    # Then the second name has a clean file of its own, and the first is as it was.
    assert look(kept) == before
    assert stat.S_IMODE(second.stat().st_mode) == mode
    second.chmod(0o600)
    assert is_clean(second, kind)


def test_what_is_no_file_is_not_touched(root: Path, calls: IsolatedCalls, tmp_path: Path) -> None:
    # Given links that lead out of the folder, and a pipe that nobody writes to.
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o500)
    outside.chmod(0o700)
    make_plain(outside / ".env")
    outside.chmod(0o500)
    (root / "file").symlink_to(outside / ".env")
    (root / "folder").symlink_to(outside, target_is_directory=True)
    (root / "nowhere").symlink_to(tmp_path / "nowhere")
    os.mkfifo(root / "pipe")
    make_plain(root / ".env")
    before = look(outside / ".env")
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then only the file in it is, and what is outside is as it was.
    assert look(outside / ".env") == before
    assert stat.S_IMODE(outside.stat().st_mode) == 0o500
    assert (root / "file").is_symlink()
    assert (root / "pipe").is_fifo()
    assert is_clean(root / ".env", "plain")
    assert "in 1 files" in log
    assert "WARNING" not in log


@pytest.mark.parametrize("what", ["link", "file"])
def test_a_folder_that_is_none_is_refused(root: Path, calls: IsolatedCalls, tmp_path: Path, what: str) -> None:
    # Given a link, or a file, where the folder should be.
    make_plain(root / ".env")
    place = tmp_path / "place"
    if what == "link":
        place.symlink_to(root, target_is_directory=True)
    else:
        make_plain(place)
    # When it is cleaned, then the caller hears of it.
    with pytest.raises(NotADirectoryError):
        _ = clean(place, calls)
    # And nothing has changed.
    assert shown_in(root) == [".env"]


def test_a_folder_that_is_not_there_has_nothing_to_clean(root: Path, calls: IsolatedCalls) -> None:
    # Given an agent that never had a folder.
    # When it is cleaned, then nothing is said.
    assert clean(root / "none", calls) == ""


def test_the_rest_is_clean_when_folders_are_nested_too_deep(root: Path, calls: IsolatedCalls) -> None:
    # Given folders in folders, with a file in the last one that is looked at, and one in the next.
    deepest = root / "/".join("d" * MAX_DEPTH)
    (deepest / "d").mkdir(parents=True)
    for folder in (deepest / "d", deepest, root):
        make_plain(folder / ".env")
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then all but the last are clean, and the log says where there is more.
    assert is_clean(root / ".env", "plain")
    assert is_clean(deepest / ".env", "plain")
    assert shown_in(root) == [".env"]
    assert f"'{'/'.join('d' * MAX_DEPTH)}' (the folders in it are nested too deep)" in log


def test_a_packed_folder_has_the_same_files_without_the_copies(root: Path, calls: IsolatedCalls) -> None:
    # Given a packed folder.
    path = root / "backup.tar.gz"
    with tarfile.open(path, "w:gz") as archive:
        for number, text in enumerate((TEXT, "nothing " * 1000, TEXT)):
            member = tarfile.TarInfo(f"home/{number}.txt")
            member.size, member.mtime = len(text), 1_700_000_000 + number
            archive.addfile(member, io.BytesIO(text.encode()))
    with tarfile.open(path) as archive:
        before = [(member.name, member.size, member.mtime) for member in archive]
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then it has the same members, and their texts have no copy.
    with tarfile.open(path) as archive:
        assert [(member.name, member.size, member.mtime) for member in archive] == before
        first = archive.extractfile("home/0.txt")
        assert first is not None
        assert first.read() == CLEAN.encode()
    assert not COPIES.spelled.shown(gzip.decompress(path.read_bytes()))
    assert "in 1 files" in log


@pytest.mark.parametrize(
    ("pack", "unpack"), [(gzip.compress, gzip.decompress), (zstd.compress, zstd.decompress)], ids=["gzip", "zstd"]
)
def test_an_archive_in_two_parts_is_clean(
    root: Path, calls: IsolatedCalls, pack: Callable[[bytes], bytes], unpack: Callable[[bytes], bytes]
) -> None:
    # Given a log that a program packed in two goes, with a key that starts in the first and ends in the second.
    path = root / "app.log"
    half = len(KEY) // 2
    _ = path.write_bytes(pack(b"one " * 90_000 + KEY[:half].encode()) + pack(KEY[half:].encode() + b" two" * 90_000))
    path.chmod(0o640)
    # When the folder is cleaned.
    _ = clean(root, calls)
    # Then the whole text is there but the key.
    assert unpack(path.read_bytes()) == b"one " * 90_000 + hidden(KEY).encode() + b" two" * 90_000
    assert stat.S_IMODE(path.stat().st_mode) == 0o640
    assert [*root.iterdir()] == [path]


def members(path: Path) -> list[tuple[object, ...]]:
    with ZipFile(path) as archive:
        return [
            (
                info.orig_filename,
                info.flag_bits & 0x800,
                info.date_time,
                info.compress_type,
                info.create_system,
                info.create_version,
                info.extract_version,
                info.internal_attr,
                info.external_attr,
                info.comment,
                info.extra,
                archive.read(info),
            )
            for info in archive.infolist()
        ]


def make_document(path: Path, text: str) -> None:
    """A document as a word processor packs one, with a file whose name macOS wrote without saying that it is UTF-8."""
    placeholder = "#" * len(NAME.encode())
    with ZipFile(path, "w", ZIP_DEFLATED) as archive:
        archive.comment = "một lời".encode()
        archive.writestr(ZipInfo("mimetype"), "application/vnd.oasis.opendocument.text")
        folder = ZipInfo("word/", (2024, 2, 29, 12, 30, 58))
        folder.external_attr = 0o40755 << 16 | 0x10
        archive.writestr(folder, b"")
        document = ZipInfo("word/document.xml", (2107, 12, 31, 23, 59, 58))
        document.compress_type, document.create_system, document.internal_attr = ZIP_DEFLATED, 0, 1
        document.comment, document.extra = b"of the member", b"UT\x05\x00\x01\x00\x00\x00\x00" + b"zz\x00\x00"
        with archive.open(document, "w") as stream:
            document.external_attr = 0  # as Java and Word write it, which `ZipFile` does not
            _ = stream.write(f"<w:t>{text}</w:t>".encode() * 50)
        for name, kind in ((placeholder, ZIP_DEFLATED), ("bản đồ.txt", ZIP_BZIP2), ("a.txt", ZIP_ZSTANDARD)):
            member = ZipInfo(name)
            member.compress_type = kind
            archive.writestr(member, text)
    _ = path.write_bytes(path.read_bytes().replace(placeholder.encode(), NAME.encode()))


def test_a_document_is_the_same_but_for_the_copies(root: Path, calls: IsolatedCalls) -> None:
    # Given a document with a key in most of its members.
    path = root / "report.docx"
    make_document(path, TEXT)
    make_document(expected := root.parent / "expected.docx", CLEAN)
    assert path.read_bytes().count(NAME.encode()) == 2
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then it has the same members in the same order, with all that stands beside each, and the bytes of their names.
    assert members(path) == members(expected)
    assert path.read_bytes().count(NAME.encode()) == 2
    assert path.read_bytes()[30:38] == b"mimetype"
    with ZipFile(path) as archive:
        assert archive.comment == "một lời".encode()
        assert archive.testzip() is None
    assert "in 1 files" in log


def test_a_copy_beside_the_members_of_an_archive_is_replaced(root: Path, calls: IsolatedCalls) -> None:
    # Given an archive with a key in its comment, in that of a member, and in the name of one.
    path = root / "keys.zip"
    with ZipFile(path, "w") as archive:
        archive.comment = f"key={KEY}".encode()
        member = ZipInfo(f"{KEY}.txt")
        member.comment = f"key={KEY}".encode()
        archive.writestr(member, b"nothing")
    # When the folder is cleaned.
    _ = clean(root, calls)
    # Then each has the letters of the hidden key.
    with ZipFile(path) as archive:
        assert archive.comment == f"key={hidden(KEY)}".encode()
        assert [(info.filename, info.comment) for info in archive.infolist()] == [
            (f"{hidden(KEY)}.txt", f"key={hidden(KEY)}".encode())
        ]
    assert shown_in(root) == []


def test_two_members_with_one_name_are_both_kept(root: Path, calls: IsolatedCalls) -> None:
    # Given an archive to which a file was added twice.
    path = root / "twice.zip"
    with ZipFile(path, "w") as archive:
        archive.writestr(ZipInfo("a.txt"), TEXT)
        with pytest.warns(UserWarning, match="Duplicate name"):
            archive.writestr(ZipInfo("a.txt"), f"{TEXT}again")
    # When the folder is cleaned, then nobody is warned: a warning would have the name in it.
    with warnings.catch_warnings(action="error"):
        _ = clean(root, calls)
    # And both are there.
    assert [row[-1] for row in members(path)] == [CLEAN.encode(), f"{CLEAN}again".encode()]


def _in_the_name_of_a_gzip_file(path: Path) -> None:
    with path.open("wb") as file, gzip.GzipFile(f"{KEY}.txt", "wb", fileobj=file) as packed:
        _ = packed.write(b"nothing")


def _in_a_frame_that_is_skipped(path: Path) -> None:
    _ = path.write_bytes(zstd.compress(b"nothing") + struct.pack("<II", 0x184D2A50, len(TEXT)) + TEXT.encode())


def _in_a_member_that_was_removed(path: Path) -> None:
    with ZipFile(path, "w") as archive:
        archive.writestr(ZipInfo("first.txt"), b"nothing")
        archive.writestr(ZipInfo("removed.txt"), TEXT)
        del archive.infolist()[1]


@pytest.mark.parametrize(
    ("make", "read"),
    [
        (_in_the_name_of_a_gzip_file, lambda path: gzip.decompress(path.read_bytes())),
        (_in_a_frame_that_is_skipped, lambda path: zstd.decompress(path.read_bytes())),
        (_in_a_member_that_was_removed, lambda path: ZipFile(path).read("first.txt")),
    ],
)
def test_a_copy_that_nobody_unpacks_is_gone_from_an_archive(
    root: Path, calls: IsolatedCalls, make: Callable[[Path], None], read: Callable[[Path], bytes]
) -> None:
    # Given an archive with a key in its bytes that is in none of its texts.
    path = root / "archive"
    make(path)
    assert shown_in(root) == ["archive"]
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then the key is gone, and the text is there.
    assert shown_in(root) == []
    assert read(path) == b"nothing"
    assert "in 1 files" in log


def test_equal_archives_are_equal_afterwards(root: Path, calls: IsolatedCalls) -> None:
    # Given two copies of each archive, one of which was changed at another time.
    for kind in ("gzip", "zstd", "zip"):
        KINDS[kind](root / f"first.{kind}")
        shutil.copyfile(root / f"first.{kind}", root / f"second.{kind}")
        os.utime(root / f"second.{kind}", (1_000_000_000, 1_000_000_000))
    make_document(root / "first.docx", TEXT)
    shutil.copyfile(root / "first.docx", root / "second.docx")
    # When the folder is cleaned.
    _ = clean(root, calls)
    # Then the two are still equal, so that a program that compares them finds nothing new.
    for kind in ("gzip", "zstd", "zip", "docx"):
        assert (root / f"first.{kind}").read_bytes() == (root / f"second.{kind}").read_bytes()
        assert (root / f"first.{kind}").stat().st_ino != (root / f"second.{kind}").stat().st_ino


def _with_password(path: Path) -> None:
    make_zip(path, kind=0)
    data = bytearray(path.read_bytes())
    for start, flags in ((b"PK\3\4", 6), (b"PK\1\2", 8)):
        data[data.rfind(start) + flags] |= 1
    _ = path.write_bytes(data)


def _in_an_unknown_way(path: Path) -> None:
    make_zip(path)
    data = bytearray(path.read_bytes())
    for start, method in ((b"PK\3\4", 8), (b"PK\1\2", 10)):
        data[data.rfind(start) + method] = 9
    _ = path.write_bytes(data)


def _damaged(make: Callable[[Path], None]) -> Callable[[Path], None]:
    def damaged(path: Path) -> None:
        make(path)
        data = bytearray(path.read_bytes())
        data[len(data) // 3 : len(data) // 3 + 12] = b"\xa5" * 12
        _ = path.write_bytes(data)

    return damaged


def _cut(make: Callable[[Path], None]) -> Callable[[Path], None]:
    def cut(path: Path) -> None:
        make(path)
        _ = path.write_bytes(path.read_bytes()[:-9])

    return cut


def _long(make: Callable[[Path, bytes], None]) -> Callable[[Path], None]:
    return lambda path: make(path, TEXT.encode() + b"and so on, " * 10_000)


@pytest.mark.parametrize(
    ("make", "reason"),
    [
        (_damaged(make_gzip), "it is damaged"),
        (_cut(make_gzip), "it is damaged"),
        (_damaged(make_zstd), "it is damaged"),
        (_cut(make_zstd), "it is damaged"),
        (_damaged(make_zip), "it is damaged"),
        (_cut(make_zip), "it is damaged"),
        (_with_password, "it has a password"),
        (_in_an_unknown_way, "it is packed in a way that the engine does not know"),
        (lambda path: make_zip(path, kind=ZIP_LZMA), "it is packed in a way that the engine does not know"),
        (_long(make_gzip), "its text is too long"),
        (_long(make_zstd), "its text is too long"),
        (_long(make_zip), "its text is too long"),
    ],
)
def test_an_archive_that_cannot_be_read_to_its_end_stays_as_it_is(
    root: Path, calls: IsolatedCalls, monkeypatch: pytest.MonkeyPatch, make: Callable[[Path], None], reason: str
) -> None:
    # Given an archive of which nobody can say what is in it, or only in too long a time.
    monkeypatch.setattr(files, "_LONGEST_TEXT", 50_000)
    make(root / "archive")
    make_plain(root / ".env")
    before = look(root / "archive")
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then it is the same, the log names it and says why, and the other file is clean.
    assert look(root / "archive") == before
    assert f"'archive' ({reason})" in log
    assert is_clean(root / ".env", "plain")


def test_an_archive_with_too_many_members_stays_as_it_is(
    root: Path, calls: IsolatedCalls, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given an archive whose list of members takes more memory than there is for one.
    monkeypatch.setattr(files, "_LONGEST_LIST", 100_000)
    with ZipFile(root / "many.zip", "w") as archive:
        for number in range(2_000):
            archive.writestr(ZipInfo(f"{number}.txt"), KEY)
    before = look(root / "many.zip")
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then it is the same, and the log says why.
    assert look(root / "many.zip") == before
    assert "'many.zip' (it has too many members)" in log


type _Members = Sequence[tuple[str, bytes | str]]


def tar_of(members: _Members, form: int = tarfile.PAX_FORMAT) -> bytes:
    """A tar archive with these files; one with a text instead of bytes is a link to that name."""
    with io.BytesIO() as file:
        with tarfile.open(fileobj=file, mode="w", format=form) as archive:
            for name, content in members:
                member = tarfile.TarInfo(name)
                if isinstance(content, str):
                    member.type, member.linkname, content = tarfile.SYMTYPE, content, b""
                member.size, member.mtime, member.uname = len(content), 1_700_000_000, "somebody"
                archive.addfile(member, io.BytesIO(content))
        return file.getvalue()


def zip_of(members: Mapping[str, bytes]) -> bytes:
    """A zip archive in which these files are as they are."""
    with io.BytesIO() as file:
        with ZipFile(file, "w") as archive:
            for name, content in members.items():
                archive.writestr(ZipInfo(name), content)
        return file.getvalue()


def _only_member(data: bytes) -> bytes:
    with ZipFile(io.BytesIO(data)) as archive:
        assert archive.testzip() is None
        return archive.read("only")


PACKED: Final[Mapping[str, tuple[Callable[[bytes], bytes], Callable[[bytes], bytes]]]] = {
    "as it is": (bytes, bytes),
    "gzip": (gzip.compress, gzip.decompress),
    "zstd": (zstd.compress, zstd.decompress),
    "zip": (lambda data: zip_of({"only": data}), _only_member),
}
IN_A_NAME: Final = make_key("deepseek", 7)
IN_ONE_FIELD: Final = make_key("mistral")  # as long as the place for the name of an owner
FORMS: Final = {"ustar": tarfile.USTAR_FORMAT, "gnu": tarfile.GNU_FORMAT, "pax": tarfile.PAX_FORMAT}


def _with_names(key: str, text: str) -> _Members:
    return [
        ("notes/first.txt", b"first"),
        (f"notes/data?api_key={key}", text.encode()),
        ("notes/link", f"data?api_key={key}"),
        (f"{'long/' * 20}{key}.txt", b"a long name"),
        (f"{key}/{'x' * 99}", b"in the name of a folder"),
        ("notes/last.txt", b"." * 507 + text.encode()),
    ]


@pytest.mark.parametrize("form", FORMS)
@pytest.mark.parametrize("packed", PACKED)
def test_a_packed_folder_can_be_unpacked_when_a_key_was_in_a_name(
    root: Path, calls: IsolatedCalls, packed: str, form: str
) -> None:
    # Given a tar archive with a key in the name of a file, of a folder and behind a link, and in the texts.
    pack, unpack = PACKED[packed]
    path = root / "backup"
    _ = path.write_bytes(pack(tar_of(_with_names(IN_A_NAME, TEXT), FORMS[form])))
    # When the folder is cleaned.
    log = clean(root, calls, copies=SecretCopies([KEY, SHORT, IN_A_NAME]))
    # Then it is the one that `tarfile` writes of the same files without the copies, with a right sum in every header.
    assert unpack(path.read_bytes()) == tar_of(_with_names(hidden(IN_A_NAME), CLEAN), FORMS[form])
    assert "in 1 files" in log
    assert "WARNING" not in log


@pytest.mark.parametrize("packed", PACKED)
def test_a_tar_archive_in_a_tar_archive_can_be_unpacked(root: Path, calls: IsolatedCalls, packed: str) -> None:
    # Given a tar archive in another one, with a key in a name there.
    pack, unpack = PACKED[packed]
    path = root / "backup"

    def both(key: str, text: str) -> bytes:
        return tar_of([("inner.tar", tar_of(_with_names(key, text))), ("last.txt", text.encode())])

    _ = path.write_bytes(pack(both(IN_A_NAME, TEXT)))
    # When the folder is cleaned.
    _ = clean(root, calls, copies=SecretCopies([KEY, SHORT, IN_A_NAME]))
    # Then both are as if the key had never been there.
    assert unpack(path.read_bytes()) == both(hidden(IN_A_NAME), CLEAN)


@pytest.mark.parametrize("letters", [8, 11, 16, 20])
def test_a_key_that_ends_with_a_file_does_not_reach_into_the_next_header(
    root: Path, calls: IsolatedCalls, letters: int
) -> None:
    # Given a file that ends in the middle of a key, right before the header of one whose name goes on like the key.
    path = root / "backup.tar"
    first, rest = IN_A_NAME[:letters], IN_A_NAME[letters:]
    members = [("first.txt", b"." * (1024 - letters) + first.encode()), (rest, b"kept"), ("last.txt", TEXT.encode())]
    _ = path.write_bytes(tar_of(members))
    # When the folder is cleaned.
    _ = clean(root, calls, copies=SecretCopies([KEY, SHORT, IN_A_NAME]))
    # Then every file is still found, and only a copy in the last one is another.
    with tarfile.open(path) as archive:
        assert [(member.size, len(member.name)) for member in archive] == [(1024, 9), (4, len(rest)), (len(TEXT), 8)]
        texts = [file.read() for member in archive if (file := archive.extractfile(member))]
    assert texts[0][:-letters] == b"." * (1024 - letters)
    assert texts[1:] == [b"kept", CLEAN.encode()]


async def test_the_tar_of_the_system_unpacks_what_was_cleaned(root: Path, calls: IsolatedCalls) -> None:
    # Given a tar archive of each kind with a key in names and texts.
    if (program := shutil.which("tar")) is None:
        pytest.skip("this host has no tar")
    for form, number in FORMS.items():
        _ = (root / f"{form}.tar").write_bytes(tar_of(_with_names(IN_A_NAME, TEXT), number))
    # When the folder is cleaned.
    _ = clean(root, calls, copies=SecretCopies([KEY, SHORT, IN_A_NAME]))
    # Then the program lists every member and complains of nothing.
    for form in FORMS:
        process = await create_subprocess_exec(program, "-tf", root / f"{form}.tar", stdout=PIPE, stderr=PIPE)
        listed, complaints = await process.communicate()
        assert (process.returncode, complaints) == (0, b"")
        assert len(listed.splitlines()) == len(_with_names("", ""))


def test_a_header_with_a_wrong_sum_is_a_text(root: Path, calls: IsolatedCalls) -> None:
    # Given a text that has what a header has at the same place, but for the sum, and one that has it elsewhere.
    header = bytearray(tar_of([(f"key={IN_A_NAME}", b"")])[:512])
    elsewhere = b"." * 100 + header
    header[148:156] = b"9999999\0"
    _ = (root / "wrong.bin").write_bytes(header)
    _ = (root / "elsewhere.bin").write_bytes(elsewhere)
    # When the folder is cleaned.
    log = clean(root, calls, copies=SecretCopies([IN_A_NAME]))
    # Then only the letters of the key are others.
    for name, before in {"wrong.bin": header, "elsewhere.bin": elsewhere}.items():
        assert (root / name).read_bytes() == before.replace(IN_A_NAME.encode(), hidden(IN_A_NAME).encode())
    assert "in 2 files" in log


@pytest.mark.parametrize("signed", [False, True])
def test_a_header_with_a_letter_beyond_ascii_is_one(root: Path, calls: IsolatedCalls, signed: bool) -> None:
    # Given a header with such a letter, which an older program takes for a negative number when it makes the sum.
    path = root / "old.tar"
    data = bytearray(tar_of([(f"é{IN_A_NAME}", b"kept")], tarfile.GNU_FORMAT))
    if signed:
        data[148:156] = b"%06o\0 " % (int(data[148:154], 8) - 256 * len("é".encode()))
    _ = path.write_bytes(data)
    # When the folder is cleaned.
    _ = clean(root, calls, copies=SecretCopies([IN_A_NAME]))
    # Then the file is still found, under a name without the key.
    with tarfile.open(path) as archive:
        assert archive.getnames() == [f"é{hidden(IN_A_NAME)}"]


def test_a_key_in_the_name_of_an_owner_is_replaced(root: Path, calls: IsolatedCalls) -> None:
    # Given an archive in which a key is the name of an owner and that of a group.
    path = root / "backup.tar"
    with tarfile.open(path, "w") as archive:
        for number, (owner, group) in enumerate([(IN_ONE_FIELD, "staff"), ("root", IN_ONE_FIELD)]):
            member = tarfile.TarInfo(f"{number}.txt")
            member.uname, member.gname = owner, group
            archive.addfile(member)
    # When the folder is cleaned.
    log = clean(root, calls, copies=SecretCopies([IN_ONE_FIELD]))
    # Then it is there no more, and the archive can be read.
    masked = hidden(IN_ONE_FIELD)
    with tarfile.open(path) as archive:
        assert [(member.uname, member.gname) for member in archive] == [(masked, "staff"), ("root", masked)]
    assert "in 1 files" in log


@pytest.mark.parametrize("letters", [8, 11, 16, 20])
def test_a_key_that_a_name_cuts_does_not_reach_into_the_numbers(root: Path, calls: IsolatedCalls, letters: int) -> None:
    # Given a member whose name takes all of its place and ends in the middle of a key, right before its mode.
    path = root / "backup.tar"
    name = "n" * (100 - letters) + IN_ONE_FIELD[:letters]
    _ = path.write_bytes(tar_of([(name, b"kept"), ("last.txt", TEXT.encode())], tarfile.USTAR_FORMAT))
    # When the folder is cleaned.
    _ = clean(root, calls, copies=SecretCopies([KEY, SHORT, IN_ONE_FIELD]))
    # Then both members are still there, with their modes.
    with tarfile.open(path) as archive:
        assert [(len(member.name), member.mode, member.size) for member in archive] == [
            (100, 0o644, 4),
            (8, 0o644, len(TEXT)),
        ]


def _files_of_a_database(folder: Path, text: str, *, in_the_log: bool) -> dict[str, bytes]:
    """A database with an index and a search index, as a guest left it, and the file beside it if there is one."""
    folder.mkdir()
    database = folder / "app.sqlite"
    make_database(database, "first")
    index = "CREATE VIRTUAL TABLE found USING fts5(body, content='notes', content_rowid='id')"
    rows: list[Statement] = [("INSERT INTO notes(body) VALUES (?)", (f"{n} {text}",)) for n in range(60)]
    statements = (index, *rows, "INSERT INTO found(found) VALUES ('rebuild')")
    if in_the_log:
        leave_in_the_log(database, *statements)
        (folder / "app.sqlite-shm").unlink()
    else:
        run(database, *statements)
    return {path.name: path.read_bytes() for path in sorted(folder.iterdir())}


@pytest.mark.parametrize("in_the_log", [False, True])
@pytest.mark.parametrize(
    ("pack", "unpack"),
    [
        (lambda members: tar_of([*members.items()]), bytes),
        (lambda members: gzip.compress(tar_of([*members.items()])), gzip.decompress),
        (lambda members: zstd.compress(tar_of([*members.items()])), zstd.decompress),
        (zip_of, bytes),
    ],
    ids=["tar", "tar.gz", "tar.zst", "zip"],
)
def test_a_database_in_an_archive_is_not_changed_behind_the_back_of_sqlite(
    root: Path,
    calls: IsolatedCalls,
    pack: Callable[[Mapping[str, bytes]], bytes],
    unpack: Callable[[bytes], bytes],
    in_the_log: bool,
) -> None:
    # Given an archive with a database that has a key in it, and one with a database without.
    dirty = _files_of_a_database(root.parent / "dirty", TEXT, in_the_log=in_the_log)
    honest = _files_of_a_database(root.parent / "honest", "nothing", in_the_log=in_the_log)
    _ = (root / "dirty").write_bytes(pack({"notes.txt": TEXT.encode(), **dirty}))
    _ = (root / "honest").write_bytes(pack({"notes.txt": TEXT.encode(), **honest, "last.txt": TEXT.encode()}))
    before = look(root / "dirty")
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then the first stays, and the log says why. A letter in it that is another one would cost the database its rows.
    assert look(root / "dirty") == before
    assert "'dirty' (there is a copy in the pages of a database)" in log
    # And the second one is clean, with the same database.
    expected = pack({"notes.txt": CLEAN.encode(), **honest, "last.txt": CLEAN.encode()})
    assert unpack((root / "honest").read_bytes()) == unpack(expected)
    assert "in 1 files" in log


# How a file starts whose parts a program checks, as these wrote it.
_STARTS_OF_A_DATABASE: Final = {
    "a log of SQLite": "377f0682",
    "another log of SQLite": "377f0683",
    "a journal of SQLite": "d9d505f920a163d7",
    "Redis": b"REDIS0012".hex(),
    "Valkey": b"VALKEY080".hex(),
    "DuckDB": "31d30ba9ff7e30c6 4455434b e703000000000000",
    "a log of DuckDB": "6400626500026600",
    "PostgreSQL": "090000001027e062 d9eb 0000 f8021003 0020 0420",
    "a log of PostgreSQL": "18d10700 01000000 0000006209000000 3800000000000000 27808ad49421316b 00000001 00200000",
    "a table of MySQL": "a8a4bd1c 00000000 00016250 00000001 0000000001c5cd87 0008 0000000000000000 00000002",
    "all tables of MySQL": "d7e87fa7 00000000 00016250 00000001 0000000001375800 0008 0000000001c600d9 00000000",
    "what MySQL writes twice": "10f7bba7 00000005 00000000 00000000 0000000001c5fcf4 0007 0000000000000000 00000000",
    "a table that MySQL writes twice": "5b1c9e20 00000004 ffffffff ffffffff 0000000001c5cd87 45bf 0000000000000000 00000002",
    "a log of MySQL": "00000006 8dfdb2b9 0000000001c1d800 4d7953514c20392e372e34 00000000",
    "the changes of MySQL": "fe62696e 52a7316b 0f 01000000 7b000000 7f000000 0000 0400 392e372e34 00000000",
    "a table of MariaDB": "00000000 00000000 ffffffff ffffffff 000000000000b688 0008 0000000000000000 00000008",
    "a log of MariaDB": "50687973 00000000 0000000000003000 4d6172696144422031322e332e34 00000000",
    "MongoDB": "41d80100 0100 0000 d80823b7 00000000 0000000000000000",
    "a log of MongoDB": "80000000 325daef0 0000 0000 00000000 64101000 0500 0000 0000400600000000",
}


@pytest.mark.parametrize("kind", _STARTS_OF_A_DATABASE)
@pytest.mark.parametrize("text", [TEXT, "nothing"])
def test_a_file_whose_parts_a_database_checks_stays_as_it_is(
    root: Path, calls: IsolatedCalls, kind: str, text: str
) -> None:
    # Given such a file, like the log of a database of SQLite that is elsewhere, and one with holes.
    data = bytes.fromhex(_STARTS_OF_A_DATABASE[kind]) + b"\0" * 600 + text.encode()
    _ = (root / "app.sqlite-wal").write_bytes(data)
    with (root / "long-wal").open("wb") as file:
        _ = file.write(data[:600])
        _ = file.seek(1 << 24)
        _ = file.write(text.encode())
    before = [look(root / name) for name in ("app.sqlite-wal", "long-wal")]
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then it is the same, and the log names it when there is a copy in it.
    assert [look(root / name) for name in ("app.sqlite-wal", "long-wal")] == before
    named = [f"'{name}' (there is a copy in the pages of a database)" in log for name in ("app.sqlite-wal", "long-wal")]
    assert named == [text == TEXT] * 2


@pytest.mark.parametrize(
    "inner",
    [
        zip_of({"a.txt": TEXT.encode()}),
        gzip.compress(TEXT.encode(), 0),
        zstd.compress(KEY.encode() + b"\n"),
        b"#!/usr/bin/env python3\n" + zip_of({"__main__.py": TEXT.encode()}),
        b"MZ" + bytes(range(256)) * 5_000 + zip_of({"empty": b"", "setup.ini": TEXT.encode()}) + b"a certificate",
    ],
    ids=["zip", "gzip", "zstd", "a program", "an installer"],
)
@pytest.mark.parametrize("packed", PACKED)
def test_an_archive_in_an_archive_is_not_damaged(root: Path, calls: IsolatedCalls, inner: bytes, packed: str) -> None:
    # Given an archive with another one in it, in whose bytes a key can be seen, and one in which there is no key.
    pack, unpack = PACKED[packed]
    _ = (root / "dirty").write_bytes(pack(tar_of([("inner", inner), ("notes.txt", TEXT.encode())])))
    honest = zip_of({"a.txt": b"nothing"})
    _ = (root / "honest").write_bytes(pack(tar_of([("inner", honest), ("notes.txt", TEXT.encode())])))
    before = look(root / "dirty")
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then the first stays, since the sum in the inner one would be wrong, and the other is clean.
    assert look(root / "dirty") == before
    assert "'dirty' (there is a copy in a packed file that has a sum of its text)" in log
    assert unpack((root / "honest").read_bytes()) == tar_of([("inner", honest), ("notes.txt", CLEAN.encode())])


@pytest.mark.parametrize("packed", PACKED)
def test_a_zip_archive_in_the_middle_of_a_file_is_not_damaged(root: Path, calls: IsolatedCalls, packed: str) -> None:
    # Given a letter with an archive in it, too far from its end to be one itself, and one with a key only before that.
    pack, unpack = PACKED[packed]
    end = b"\n" + b"Yours sincerely\n" * 5_000
    _ = (root / "inside").write_bytes(pack(b"Dear Bob\n" + zip_of({"a.txt": TEXT.encode()}) + end))
    honest = zip_of({"a.txt": b"nothing"}) + end
    _ = (root / "before").write_bytes(pack(TEXT.encode() + honest))
    before = look(root / "inside")
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then the first stays, since the sum in the archive would be wrong, and the other is clean.
    assert look(root / "inside") == before
    assert "'inside' (there is a copy in a packed file that has a sum of its text)" in log
    assert unpack((root / "before").read_bytes()) == CLEAN.encode() + honest


def test_the_start_of_a_zip_archive_is_found_over_the_border_of_two_windows(
    root: Path, calls: IsolatedCalls, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given programs that are read in small windows, whose archive starts at every distance from the end of one. Such a
    # start has 30 letters, so that every third of them is enough.
    monkeypatch.setattr(files, "_PIECE", 700)
    monkeypatch.setattr(guest_secret_spellings, "_AT_ONCE", 1024)
    monkeypatch.setattr(guest_secret_spellings, "_READ_AGAIN", 512)
    monkeypatch.setattr(guest_secret_spellings, "_LONGEST_COPY", 1024)
    inner = zip_of({"a.txt": b"." * 3_000 + TEXT.encode()})
    for size in range(1, 3_000, 9):
        _ = (root / f"{size}.gz").write_bytes(gzip.compress(b"#" * size + inner))
    before = {path: look(path) for path in root.iterdir()}
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then all of them stay.
    assert {path: look(path) for path in root.iterdir()} == before
    assert f"{len(before)} files of guest 7 may have a copy" in log


@pytest.mark.parametrize(
    "start",
    [
        b"GIF8\0PK\3\4" + bytes(40) + b"PK\3\4 is a zip archive\n",
        b"REDIS0_URL=redis://cache-0.example.com\n",
        b"VALKEY_PORT=6379\n",
        b"Donald  DUCK is a name\n",
        b"# of the server MySQL 9.7\n",
        b"# of a new one: MariaDB 12.3\n",
    ],
)
def test_the_word_for_a_kind_of_files_makes_none(root: Path, calls: IsolatedCalls, start: bytes) -> None:
    # Given a file that starts almost as one that a program checks, and has a key behind that.
    _ = (root / "words").write_bytes(start + TEXT.encode())
    # When the folder is cleaned.
    _ = clean(root, calls)
    # Then the key is gone.
    assert (root / "words").read_bytes() == start + CLEAN.encode()


_ANY_SUM: Final = bytes.fromhex("8a1f03c4")  # which no test here has to be right


def _record_of_leveldb(data: bytes) -> bytes:
    return _ANY_SUM + struct.pack("<HB", len(data), 1) + data


def _log_of_leveldb(text: bytes) -> bytes:
    """The last changes in the storage of a browser: two values of a site."""
    values = b"".join(
        b"\1" + bytes([len(name)]) + name + bytes([len(value)]) + value
        for name, value in (
            (b"_https://crm.example.com\0\1first", b"\1one"),
            (b"_https://crm.example.com\0\1second", b"\1" + text),
        )
    )
    return _record_of_leveldb(struct.pack("<QI", 7, 2) + values)


def _list_of_leveldb(text: bytes) -> bytes:
    """Which files there are, with the first name and the last name in each."""
    order = b"\1\x1aleveldb.BytewiseComparator"
    return _record_of_leveldb(order + b"\2\3\3\4\4\7") + _record_of_leveldb(b"\7\0\5" + b"\x40" + text)


def _table_of_leveldb(text: bytes) -> bytes:
    """The older values: a block with some, and where to find the others."""
    return b"\0\x20" + text + b"\0" + _ANY_SUM + b"\x80\x20\x08" + bytes(37) + bytes.fromhex("57fb808b247547db")


def _table_of_rocksdb(text: bytes) -> bytes:
    """A program with more to store has the same files, in which another number stands at the end."""
    return _table_of_leveldb(text)[:-8] + bytes.fromhex("f7cff485b741e288")


def _log_of_rocksdb(text: bytes) -> bytes:
    """With the number of a family of names before the first of them."""
    return _record_of_leveldb(struct.pack("<QI", 7, 1) + b"\5\1\4name" + bytes([len(text)]) + text)


@pytest.mark.parametrize(
    "make", [_log_of_leveldb, _list_of_leveldb, _table_of_leveldb, _log_of_rocksdb, _table_of_rocksdb]
)
@pytest.mark.parametrize("packed", PACKED)
@pytest.mark.parametrize("wrap", [bytes, lambda data: tar_of([("a.txt", b"first"), ("inner", data)])], ids=["", "tar"])
def test_the_storage_of_a_browser_is_not_damaged(
    root: Path, calls: IsolatedCalls, make: Callable[[bytes], bytes], packed: str, wrap: Callable[[bytes], bytes]
) -> None:
    # Given a file of LevelDB with a key in it. A browser that finds a wrong sum there drops all that it has stored.
    pack, _ = PACKED[packed]
    _ = (root / "000003").write_bytes(pack(wrap(make(KEY.encode()))))
    _ = (root / "000004").write_bytes(pack(wrap(make(b"nothing"))))
    before = [look(root / name) for name in ("000003", "000004")]
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then it is the same, and the log names it, but not the one without a key.
    assert [look(root / name) for name in ("000003", "000004")] == before
    assert "1 files of guest 7 may have a copy" in log
    assert "'000003' (there is a copy in the pages of a database)" in log


def _with_a_tar_at_a_multiple_of_its_blocks(start: bytes = b"") -> bytes:
    """A zip archive in which a tar archive is as it is, with its first header where one in a tar archive could be."""
    return start + zip_of({"n" * (512 - 30 - len(start)): tar_of([("notes.txt", TEXT.encode())])})


@pytest.mark.parametrize(
    "make",
    [
        lambda: tar_of([("inner.zip", _with_a_tar_at_a_multiple_of_its_blocks()), ("last.txt", b"nothing")]),
        lambda: gzip.compress(tar_of([("inner.zip", _with_a_tar_at_a_multiple_of_its_blocks())])),
        lambda: tar_of([("tool", _with_a_tar_at_a_multiple_of_its_blocks(b"#!/bin/sh\n")), ("last.txt", b"nothing")]),
        lambda: gzip.compress(_with_a_tar_at_a_multiple_of_its_blocks()),
        lambda: bytes.fromhex("377f0682") + bytes(508) + tar_of([("notes.txt", TEXT.encode())]),
    ],
    ids=["zip in tar", "zip in tar.gz", "a program in tar", "zip in gz", "wal"],
)
def test_a_tar_archive_in_what_must_not_change_does_not_end_that(
    root: Path, calls: IsolatedCalls, make: Callable[[], bytes]
) -> None:
    # Given a text that has a sum of its parts, with a tar archive in it whose headers look like those around it.
    _ = (root / "backup").write_bytes(make())
    before = look(root / "backup")
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then it stays, and the log names it.
    assert look(root / "backup") == before
    assert "'backup' (there is a copy in " in log


def test_what_follows_a_file_that_must_not_change_is_clean(root: Path, calls: IsolatedCalls) -> None:
    # Given such a zip archive without a key, and a text with one behind it.
    inner = zip_of({"n" * (512 - 30): tar_of([("notes.txt", b"nothing")])})
    _ = (root / "backup.tar").write_bytes(tar_of([("inner.zip", inner), ("last.txt", TEXT.encode())]))
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then the text is clean.
    assert (root / "backup.tar").read_bytes() == tar_of([("inner.zip", inner), ("last.txt", CLEAN.encode())])
    assert "WARNING" not in log


def _between_what_cannot_be_packed(text: bytes) -> bytes:
    """A file that a program leaves as it is when it packs it, as it does with a picture."""
    return b"".join((random.Random(1).randbytes(20_000), text, random.Random(2).randbytes(20_000)))


def _picture_with_words(text: bytes) -> bytes:
    """A picture of which a program says how it was made."""
    chunks = (b"IHDR" + struct.pack(">2L5B", 1, 1, 8, 0, 0, 0, 0), b"tEXtparameters\0" + text, b"IEND")
    return b"\x89PNG\r\n\x1a\n" + b"".join(
        struct.pack(">L", len(chunk) - 4) + chunk + struct.pack(">L", zlib.crc32(chunk)) for chunk in chunks
    )


@pytest.mark.parametrize(
    "data",
    [
        lzma.compress(KEY.encode()),
        bytes.fromhex("04224d18") + b"..." + KEY.encode(),
        b"7z" + bytes.fromhex("bcaf271c") + KEY.encode(),
        b"Rar!" + bytes.fromhex("1a07") + KEY.encode(),
        zlib.compress(b"blob 40051\0" + _between_what_cannot_be_packed(KEY.encode()), 1),
        zlib.compress(_between_what_cannot_be_packed(KEY.encode())),
        zlib.compress(_between_what_cannot_be_packed(KEY.encode()), 9),
        b"PACK"
        + struct.pack(">2L", 2, 1)
        + b"\xb3\x9c\x12"
        + zlib.compress(_between_what_cannot_be_packed(KEY.encode())),
        _picture_with_words(KEY.encode()),
        b"DIRC" + struct.pack(">2L", 2, 1) + bytes(60) + struct.pack(">H", len(KEY)) + KEY.encode() + bytes(24),
    ],
    ids=["xz", "lz4", "7z", "rar", "a file in git", "zlib", "zlib at its best", "a pack of git", "png", "index of git"],
)
def test_a_packed_file_that_the_engine_cannot_unpack_stays_as_it_is(
    root: Path, calls: IsolatedCalls, data: bytes
) -> None:
    # Given a packed file of another kind, in which a short text is as it was before.
    assert KEY.encode() in data
    _ = (root / "packed").write_bytes(data)
    before = look(root / "packed")
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then it can still be unpacked, and the log names it.
    assert look(root / "packed") == before
    assert "'packed' (there is a copy in a packed file that has a sum of its text)" in log


@pytest.mark.parametrize("text", [TEXT, "nothing"])
@pytest.mark.parametrize(
    "make",
    [
        lambda text: zip_of({"first.txt": text.encode()}) + zip_of({"second.txt": text.encode()}),
        lambda text: zip_of({"first.txt": text.encode()}) + zip_of({}),
        lambda text: zip_of({"first.txt": text.encode()}) + b"behind it",
        lambda text: zip_of({"first.txt": text.encode()}) + gzip.compress(text.encode()),
    ],
    ids=["another zip", "an empty zip", "a text", "a gzip file"],
)
def test_a_zip_archive_with_something_beside_it_stays_as_it_is(
    root: Path, calls: IsolatedCalls, make: Callable[[str], bytes], text: str
) -> None:
    # Given an archive with something in the same file that is in no list of its members, and that it would lose.
    path = root / "both.zip"
    _ = path.write_bytes(make(text))
    make_zip(root / "one.zip")
    before = look(path)
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then it is the same, and the log says that a part of it was not looked at.
    assert look(path) == before
    assert "'both.zip' (something is in it that is none of its members)" in log
    assert is_clean(root / "one.zip", "zip")


def _a_program(path: Path, text: str) -> None:
    """What ``python -m zipapp`` makes: a line for the system, and the archive behind it."""
    _program(path, text, compressed=False)


def _a_compressed_program(path: Path, text: str) -> None:
    _program(path, text, compressed=True)


def _program(path: Path, text: str, *, compressed: bool) -> None:
    source = path.parent.parent / "source"
    source.mkdir()
    _ = (source / "__main__.py").write_text(f"SETTINGS = '''{text}'''\n", encoding="utf-8")
    zipapp.create_archive(source, path, "/usr/bin/env python3", compressed=compressed)


def _an_installer(path: Path, text: str) -> None:
    """The numbers in the archive say where a member would be without the program in front of it."""
    _ = path.write_bytes(b"MZ" + bytes(range(256)) * 300 + zip_of({"setup.ini": text.encode()}))


@pytest.mark.parametrize("text", [TEXT, "nothing"])
@pytest.mark.parametrize("make", [_a_program, _a_compressed_program, _an_installer])
def test_a_zip_archive_behind_something_else_stays_as_it_is(
    root: Path, calls: IsolatedCalls, make: Callable[[Path, str], None], text: str
) -> None:
    # Given an archive behind a program that unpacks it, and that a new archive would not have.
    path = root / "tool"
    make(path, text)
    make_zip(root / "one.zip")
    before = look(path)
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then it is the same and can be unpacked, and the log names it, also without a copy, since nobody looked for one.
    assert look(path) == before
    with ZipFile(path) as archive:
        assert archive.testzip() is None
    assert "1 files of guest 7 may have a copy" in log
    assert "'tool' (something is in it that is none of its members)" in log
    assert is_clean(root / "one.zip", "zip")


def test_a_text_that_only_ends_like_a_zip_archive_is_clean(root: Path, calls: IsolatedCalls) -> None:
    # Given texts that end with the letters by which one finds the list of an archive, or with a list of nothing there is.
    ends = {"letters": b"PK\5\6", "list": struct.pack("<4s4H2LH", b"PK\5\6", 0, 0, 1, 1, 4_000_000_000, 0, 0)}
    for name, end in ends.items():
        _ = (root / name).write_bytes(TEXT.encode() + end)
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then they are clean like any other text.
    assert {name: (root / name).read_bytes() for name in ends} == {
        name: CLEAN.encode() + end for name, end in ends.items()
    }
    assert "in 2 files" in log
    assert "WARNING" not in log


def test_a_tar_archive_that_ends_with_a_zip_archive_is_clean(root: Path, calls: IsolatedCalls) -> None:
    # Given a tar archive with a key in one file, and a zip archive without one as the last.
    last = zip_of({"b.txt": b"nothing"})
    _ = (root / "both.tar").write_bytes(tar_of([("a.txt", TEXT.encode()), ("b.zip", last)]))
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then the first is clean, and the other is as it was.
    assert (root / "both.tar").read_bytes() == tar_of([("a.txt", CLEAN.encode()), ("b.zip", last)])
    assert "WARNING" not in log


def test_an_empty_zip_archive_is_no_reason_for_a_warning(root: Path, calls: IsolatedCalls) -> None:
    # Given an archive without a member, and one that has a key in the words beside its list.
    _ = (root / "empty.zip").write_bytes(zip_of({}))
    with ZipFile(root / "words.zip", "w") as archive:
        archive.comment = TEXT.encode()
    before = look(root / "empty.zip")
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then the first is the same, the other has clean words, and the log names none.
    assert look(root / "empty.zip") == before
    with ZipFile(root / "words.zip") as archive:
        assert (archive.namelist(), archive.comment) == ([], CLEAN.encode())
    assert "in 1 files" in log
    assert "WARNING" not in log


@pytest.mark.parametrize("kind", [0x184D2A50, 0x184D2A5E, 0x184D2A5F])
@pytest.mark.parametrize("behind", [False, True])
def test_a_zstd_file_that_starts_with_a_skippable_frame_is_clean(
    root: Path, calls: IsolatedCalls, kind: int, behind: bool
) -> None:
    # Given a file as programs write it that pack in parts, with a frame that says something of the others.
    path = root / "app.log.zst"
    frame = struct.pack("<III", kind, 4, 7)
    packed = zstd.compress(TEXT.encode() * 20)
    assert not COPIES.spelled.shown(packed)
    _ = path.write_bytes(packed + frame if behind else frame + packed)
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then its text is.
    assert zstd.decompress(path.read_bytes()) == CLEAN.encode() * 20
    assert "in 1 files" in log


_IN_ROWS: Final = [("kept",), (TEXT,), (f"again: {TEXT}",)]


def _filled(table: str, columns: str = "id, body") -> tuple[Statement, ...]:
    insert = "INSERT INTO TABLE(COLUMNS) VALUES (?, ?)".replace("TABLE", table).replace("COLUMNS", columns)
    return tuple((insert, (number, text)) for number, (text,) in enumerate(_IN_ROWS, 1))


@pytest.mark.parametrize(
    ("statements", "query"),
    [
        (
            (
                "CREATE TABLE notes(id INTEGER PRIMARY KEY, body TEXT UNIQUE)",
                "CREATE INDEX by_body ON notes(body, id)",
                *_filled("notes"),
            ),
            "SELECT body FROM notes ORDER BY id",
        ),
        (
            ("CREATE TABLE notes(id TEXT, body TEXT, PRIMARY KEY (body, id)) WITHOUT ROWID", *_filled("notes")),
            "SELECT body FROM notes ORDER BY id",
        ),
        (
            (
                'CREATE TABLE "My Notes"("Id" INTEGER PRIMARY KEY, "The Body" TEXT)',
                *_filled('"My Notes"', "Id, 'The Body'"),
            ),
            'SELECT "The Body" FROM "My Notes" ORDER BY Id',
        ),
        (
            (
                "CREATE TABLE notes(id INTEGER PRIMARY KEY, body TEXT)",
                *_filled("notes"),
                "CREATE TRIGGER no BEFORE UPDATE ON notes BEGIN SELECT RAISE(ABORT, 'no'); END",
            ),
            "SELECT body FROM notes ORDER BY id",
        ),
    ],
    ids=["unique", "without a rowid", "capitals", "trigger"],
)
def test_a_database_keeps_every_row(
    root: Path, calls: IsolatedCalls, statements: Sequence[Statement], query: str
) -> None:
    # Given a database of the user with a key in some rows.
    database = root / "Notes.db"
    run(database, *statements)
    before = database.stat().st_ino
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then only the letters of the key are others, also in the raw bytes.
    assert ask(database, query) == [("kept",), (CLEAN,), (f"again: {CLEAN}",)]
    assert ask(database, "PRAGMA integrity_check") == [("ok",)]
    assert shown_in(root) == []
    assert database.stat().st_ino == before
    assert "in 1 files" in log
    assert "WARNING" not in log


def test_a_database_in_utf_16_is_clean(root: Path, calls: IsolatedCalls) -> None:
    # Given a database whose texts have two bytes for a letter.
    database = root / "app.sqlite"
    run(
        database,
        "PRAGMA encoding='UTF-16le'",
        "CREATE TABLE notes(id INTEGER PRIMARY KEY, body TEXT UNIQUE)",
        ("INSERT INTO notes(body) VALUES ('kept'), (?)", (f"key={KEY}, and more",)),
    )
    # When the folder is cleaned.
    _ = clean(root, calls)
    # Then only the letters of the key are others.
    assert ask(database, "SELECT body FROM notes ORDER BY id") == [("kept",), (f"key={hidden(KEY)}, and more",)]
    assert ask(database, "PRAGMA integrity_check") == [("ok",)]
    assert shown_in(root) == []


def test_a_blob_in_a_database_is_clean_also_when_it_is_compressed(root: Path, calls: IsolatedCalls) -> None:
    # Given a database with bytes that are no text, and with a text that was compressed.
    database = root / "blobs.db"
    data = b"\xff\0" + TEXT.encode() + b"\0\xfe"
    run(
        database,
        "CREATE TABLE blobs(id INTEGER PRIMARY KEY, data BLOB)",
        ("INSERT INTO blobs(data) VALUES (?), (?), (x'ff00ff')", (data, zstd.compress(TEXT.encode()))),
    )
    # When the folder is cleaned.
    _ = clean(root, calls)
    # Then both are, and still blobs.
    first, second, third = (row[0] for row in ask(database, "SELECT data FROM blobs ORDER BY id"))
    assert first == b"\xff\0" + CLEAN.encode() + b"\0\xfe"
    assert isinstance(second, bytes)
    assert zstd.decompress(second) == CLEAN.encode()
    assert third == b"\xff\0\xff"


def test_a_search_index_forgets_the_words_of_a_key(root: Path, calls: IsolatedCalls) -> None:
    # Given a search index of the texts in another table.
    database = root / "search.db"
    run(
        database,
        "CREATE TABLE notes(id INTEGER PRIMARY KEY, body TEXT)",
        *_filled("notes"),
        "CREATE VIRTUAL TABLE found USING fts5(body, content='notes', content_rowid='id')",
        "INSERT INTO found(found) VALUES ('rebuild')",
    )
    find = "SELECT rowid FROM found WHERE found MATCH '{}' ORDER BY rowid"
    assert ask(database, find.format(WORD)) == [(2,), (3,)]
    # When the folder is cleaned.
    _ = clean(root, calls)
    # Then it finds the other words, and none of the key.
    assert ask(database, find.format(WORD)) == []
    assert ask(database, find.format("again")) == [(3,)]
    assert ask(database, "SELECT body FROM notes ORDER BY id") == [("kept",), (CLEAN,), (f"again: {CLEAN}",)]
    run(database, "INSERT INTO found(found) VALUES ('integrity-check')")
    assert WORD.lower().encode() not in database.read_bytes().lower()


@pytest.mark.parametrize("kind", ["fts3(body)", "fts4(body)", "fts4(body, content='notes')"])
def test_an_older_search_index_forgets_the_words_of_a_key(root: Path, calls: IsolatedCalls, kind: str) -> None:
    # Given a search index as older programs make one.
    database = root / "search.db"
    run(
        database,
        "CREATE TABLE notes(id INTEGER PRIMARY KEY, body TEXT)",
        *_filled("notes"),
        f"CREATE VIRTUAL TABLE found USING {kind}",
        "INSERT INTO found(rowid, body) SELECT id, body FROM notes",
    )
    find = "SELECT rowid FROM found WHERE found MATCH '{}' ORDER BY rowid"
    assert ask(database, find.format(WORD)) == [(2,), (3,)]
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then it finds the other words, and none of the key.
    assert ask(database, find.format(WORD)) == []
    assert ask(database, find.format("again")) == [(3,)]
    assert ask(database, "PRAGMA integrity_check") == [("ok",)]
    assert WORD.lower().encode() not in database.read_bytes().lower()
    assert "WARNING" not in log


def test_a_row_keeps_its_number(root: Path, calls: IsolatedCalls) -> None:
    # Given tables whose rows have no number of their own, but those by which a search index finds their texts, and a
    # deleted row with a key, whose bytes are still in the file.
    database = root / "search.db"
    texts = ("one", TEXT * 40, "three", "four")
    run(
        database,
        "CREATE TABLE notes(body TEXT)",
        "CREATE TABLE \"My Notes\"(body TEXT GENERATED ALWAYS AS ('made'), other TEXT)",
        *(("INSERT INTO notes VALUES (?)", (text,)) for text in texts),
        'INSERT INTO "My Notes"(other) SELECT body FROM notes',
        'DELETE FROM "My Notes" WHERE rowid = 2',
        "DELETE FROM notes WHERE rowid = 2",
        "CREATE VIRTUAL TABLE found USING fts5(body, content='notes')",
        "INSERT INTO found(found) VALUES ('rebuild')",
    )
    schema = ask(database, "SELECT type, name, tbl_name, sql FROM sqlite_schema ORDER BY name")
    assert shown_in(root) == ["search.db"]
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then the bytes are gone, each row has the number it had, and the schema is the same.
    assert shown_in(root) == []
    assert ask(database, "SELECT rowid, body FROM notes") == [(1, "one"), (3, "three"), (4, "four")]
    assert ask(database, 'SELECT rowid, other FROM "My Notes"') == [(1, "one"), (3, "three"), (4, "four")]
    assert ask(database, "SELECT rowid, body FROM found WHERE found MATCH 'four'") == [(4, "four")]
    assert ask(database, "SELECT type, name, tbl_name, sql FROM sqlite_schema ORDER BY name") == schema
    assert "in 1 files" in log


def make_rows_with_only_a_number(database: Path, table: str, texts: Sequence[str], *, gone: int) -> None:
    """A table without a column for the numbers of its rows, one of which is deleted then."""
    run(
        database,
        quoted_sql(t"CREATE TABLE {table}(body)"),
        *((quoted_sql(t"INSERT INTO {table} VALUES (?)"), (text,)) for text in texts),
        (quoted_sql(t"DELETE FROM {table} WHERE rowid = ?"), (gone,)),
    )


def rows_by_number(database: Path, table: str) -> list[tuple[object, ...]]:
    return ask(database, quoted_sql(t"SELECT rowid, body FROM {table}"))


@pytest.mark.parametrize("table", ["pragma_table_list(schema, name, type, wr)", "pragma_index_list(name)"])
def test_a_row_keeps_its_number_beside_a_table_with_the_name_of_a_function(
    root: Path, calls: IsolatedCalls, table: str
) -> None:
    # Given a table called like one of the functions by which SQLite tells what tables and indexes there are, and two
    # whose rows are found by their numbers, one of which has a name with quotes in it.
    database = root / "app.sqlite"
    names = ("notes", 'it\'s "mine"')
    run(database, f"CREATE TABLE {table}")
    for name in names:
        make_rows_with_only_a_number(database, name, ["one", TEXT * 40, "three", "four"], gone=2)
    schema = ask(database, "SELECT type, name, tbl_name, sql FROM sqlite_schema ORDER BY name")
    assert shown_in(root) == ["app.sqlite"]
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then the bytes of the deleted rows are gone, and the others have the numbers that they had.
    assert shown_in(root) == []
    for name in names:
        assert rows_by_number(database, name) == [(1, "one"), (3, "three"), (4, "four")]
    assert ask(database, "SELECT type, name, tbl_name, sql FROM sqlite_schema ORDER BY name") == schema
    assert "in 1 files" in log
    assert "WARNING" not in log


def _clean_until(statement: str, number: int, root: Path) -> files.Cleaned:
    """Clean the database, but have the process end when it comes to a statement that starts like this one."""
    execute = guest_sqlite._Connection.execute
    seen = count(1)

    def end(self: guest_sqlite._Connection, sql: str, parameters: Sequence[object] = (), /) -> sqlite3.Cursor:
        if sql.startswith(statement) and next(seen) == number:
            os.kill(os.getpid(), signal.SIGKILL)
        return execute(self, sql, parameters)

    pytest.MonkeyPatch().setattr(guest_sqlite._Connection, "execute", end)
    return files.clean_files(root, ["app.sqlite"], COPIES)


@pytest.mark.parametrize(
    ("statement", "number", "left"),
    [("CREATE INDEX", 2, 0), ("VACUUM", 1, 3), ("DROP INDEX", 1, 3), ("DROP INDEX", 2, 3)],
)
def test_a_row_keeps_its_number_when_a_process_was_lost(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, statement: str, number: int, left: int
) -> None:
    # Given a database with three tables whose rows have only the numbers that SQLite gave them, a search index that
    # finds its texts by these, and a deleted row with a key. The process that cleans it is lost.
    _of_its_own(monkeypatch, tmp_path)
    database = root / "app.sqlite"
    tables = ("first", "notes", "third")
    texts = [TEXT * 40, "two", "three", "four", "five", "six"]
    for table in tables:
        make_rows_with_only_a_number(database, table, texts, gone=1)
    run(
        database,
        "CREATE VIRTUAL TABLE found USING fts5(body, content='notes')",
        "INSERT INTO found(found) VALUES ('rebuild')",
    )
    schema = ask(database, "SELECT type, name, tbl_name, sql FROM sqlite_schema ORDER BY name")
    with IsolatedCalls() as calls:
        with pytest.raises(LostCallError):
            _ = calls.call(60, _clean_until, statement, number, root)
        _ = shutil.copytree(root, tmp_path / "lost")
        # When the folder is cleaned once more.
        log = clean(root, calls)
    # Then every row has the number it had, the search finds it, and nothing of the engine is there any more, of which
    # the lost process had left all indexes or none.
    assert shown_in(root) == []
    for table in tables:
        assert rows_by_number(database, table) == [*enumerate(texts, start=1)][1:]
    assert ask(database, "SELECT rowid, body FROM found WHERE found MATCH 'four'") == [(4, "four")]
    assert ask(database, "SELECT type, name, tbl_name, sql FROM sqlite_schema ORDER BY name") == schema
    assert ask(database, "PRAGMA integrity_check") == [("ok",)]
    assert "WARNING" not in log
    indexes = "SELECT count(*) FROM sqlite_schema WHERE name LIKE 'maraclaw%'"
    assert ask(tmp_path / "lost/app.sqlite", indexes) == [(left,)]


@pytest.mark.parametrize("text", [TEXT * 40, "nothing"])
def test_an_index_that_a_lost_process_left_is_gone_and_a_row_keeps_its_number(
    root: Path, calls: IsolatedCalls, text: str
) -> None:
    # Given such an index on one table, another table that the guest has made since then, and a copy or none.
    database = root / "app.sqlite"
    for table in ("first", "second"):
        make_rows_with_only_a_number(database, table, ["one", text, "three", "four"], gone=2)
    run(database, "CREATE INDEX maraclaw_keeps_the_numbers_0 ON first((0)) WHERE 0")
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then both have their numbers, and the index is gone.
    assert shown_in(root) == []
    for table in ("first", "second"):
        assert rows_by_number(database, table) == [(1, "one"), (3, "three"), (4, "four")]
    assert ask(database, "SELECT name FROM sqlite_schema ORDER BY name") == [("first",), ("second",)]
    assert "WARNING" not in log


def leave_in_the_log(database: Path, *statements: Statement) -> None:
    """Commit ``statements`` as a guest does that is killed then: they are only in the ``-wal``."""
    live = database.parent.parent / f"live-{database.name}"
    if database.exists():
        shutil.copyfile(database, live)
    with closing(sqlite3.connect(live, isolation_level=None)) as db:
        execute(db, ("PRAGMA journal_mode=WAL", "PRAGMA wal_autocheckpoint=0", *statements))
        for suffix in ("", "-wal", "-shm"):
            shutil.copyfile(f"{live}{suffix}", f"{database}{suffix}")


def test_a_row_that_is_only_in_the_log_of_a_database_is_clean_and_not_lost(root: Path, calls: IsolatedCalls) -> None:
    # Given a database whose last commit is in the file beside it.
    database = root / "app.sqlite"
    make_database(database, "first")
    leave_in_the_log(database, ("INSERT INTO notes(body) VALUES (?)", (TEXT,)))
    assert shown_in(root) == ["app.sqlite-wal"]
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then the row is there without the copies, and none is left in a file.
    assert shown_in(root) == []
    assert ask(database, "SELECT body FROM notes ORDER BY id") == [("kept",), ("first",), (CLEAN,)]
    assert ask(database, "PRAGMA integrity_check") == [("ok",)]
    assert "in 1 files" in log


def test_the_second_name_of_a_log_beside_a_database_does_not_change(root: Path, calls: IsolatedCalls) -> None:
    # Given a database whose ``-wal`` has a second name that somebody else cleans.
    leave_in_the_log(root / "app.sqlite", "CREATE TABLE notes(body)", ("INSERT INTO notes VALUES (?)", (TEXT,)))
    (root / "kept").hardlink_to(root / "app.sqlite-wal")
    before = look(root / "kept")
    # When the folder is cleaned but for that one.
    _ = clean(root, calls, "kept")
    # Then the database is clean, and that one is as it was.
    assert ask(root / "app.sqlite", "SELECT body FROM notes") == [(CLEAN,)]
    assert look(root / "kept") == before


def test_a_deleted_row_leaves_nothing_in_the_file(root: Path, calls: IsolatedCalls) -> None:
    # Given a database with a key in a row that is deleted, whose bytes are still there.
    database = root / "app.sqlite"
    make_database(database, TEXT * 40)
    run(database, "DELETE FROM notes WHERE id = 2")
    assert shown_in(root) == ["app.sqlite"]
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then they are gone, and the other row is not.
    assert shown_in(root) == []
    assert ask(database, "SELECT body FROM notes") == [("kept",)]
    assert "in 1 files" in log


def test_a_journal_that_names_another_file_harms_neither(root: Path, calls: IsolatedCalls, tmp_path: Path) -> None:
    # Given a database with a journal that has SQLite delete another file after a change.
    make_database(root / "app.sqlite")
    other = tmp_path / "other"
    make_plain(other)
    plant_journal(root / "app.sqlite", other)
    # When the folder is cleaned.
    _ = clean(root, calls)
    # Then the database is, at the first attempt, and the other file is there.
    assert is_clean(root / "app.sqlite", "database")
    assert other.read_text(encoding="utf-8") == TEXT


def _two_keys_with_one_mask() -> tuple[str, str]:
    seen: dict[str, str] = {}
    for number in count():
        key = make_key("deepseek", number)
        if hidden(key) in seen:
            return seen[hidden(key)], key
        seen[hidden(key)] = key
    raise AssertionError


ALIKE: Final = _two_keys_with_one_mask()


def _with_a_broken_schema(path: Path) -> None:
    make_database(path)
    with closing(sqlite3.connect(path)) as db, db:
        write_schema(db, "notes", "CREATE TABLE notes(id INTEGER PRIMARY KEY, body TEXT")


def _with_a_broken_page(path: Path) -> None:
    make_database(path, TEXT)
    run(path, *(("INSERT INTO notes(body) VALUES (?)", (f"{n} {TEXT}",)) for n in range(200)))
    data = bytearray(path.read_bytes())
    data[4096 + 5 : 4096 + 40] = b"\xa5" * 35
    _ = path.write_bytes(data)


def _with_an_index_of_nothing(path: Path) -> None:
    make_database(path)
    run(
        path,
        "CREATE VIRTUAL TABLE found USING fts5(body, content='nowhere')",
        ("INSERT INTO found(rowid, body) VALUES (1, ?)", (TEXT,)),
    )


def _with_an_older_index_of_nothing(path: Path) -> None:
    make_database(path)
    run(
        path,
        "CREATE VIRTUAL TABLE found USING fts4(body, content='')",
        "INSERT INTO found(rowid, body) VALUES (1, 'words')",
    )


def _with_equal_rows(path: Path) -> None:
    run(
        path,
        "CREATE TABLE keys(id INTEGER PRIMARY KEY, body TEXT UNIQUE)",
        *(("INSERT INTO keys(body) VALUES (?)", (key,)) for key in ALIKE),
    )


def _with_a_row_that_is_hidden_already(path: Path) -> None:
    run(
        path,
        "CREATE TABLE keys(id INTEGER PRIMARY KEY, body TEXT UNIQUE)",
        *(("INSERT INTO keys(body) VALUES (?)", (key,)) for key in (hidden(ALIKE[0]), ALIKE[0])),
    )


def _with_a_long_archive(path: Path) -> None:
    make_database(path)
    run(path, ("INSERT INTO notes(body) VALUES (?)", (zstd.compress(b"and so on, " * 10_000),)))


@pytest.mark.parametrize(
    ("make", "reason"),
    [
        (_with_a_broken_schema, "SQLite refuses it"),
        (_with_a_broken_page, "SQLite refuses it"),
        (_with_an_index_of_nothing, "a change would lose something"),
        (_with_equal_rows, "a change would lose something"),
        (_with_an_older_index_of_nothing, "SQLite refuses it"),
        (_with_a_row_that_is_hidden_already, "a change would lose something"),
        (_with_a_long_archive, "a change would lose something"),
    ],
)
def test_a_database_that_would_lose_something_stays_as_it_is(
    root: Path, calls: IsolatedCalls, monkeypatch: pytest.MonkeyPatch, make: Callable[[Path], None], reason: str
) -> None:
    # Given a database that is damaged, or in which a change costs a row or the words of an index.
    monkeypatch.setattr(guest_secret_copies, "_LONGEST_TEXT", 50_000)
    make(root / "app.sqlite")
    make_plain(root / ".env")
    data = (root / "app.sqlite").read_bytes()
    # When the folder is cleaned.
    log = clean(root, calls, copies=SecretCopies([KEY, SHORT, *ALIKE]))
    # Then it has the same bytes, the log names it, and the other file is clean.
    assert (root / "app.sqlite").read_bytes() == data
    assert f"'app.sqlite' ({reason})" in log
    assert is_clean(root / ".env", "plain")


def test_a_key_in_the_schema_of_a_database_is_named(root: Path, calls: IsolatedCalls) -> None:
    # Given a database with a key as what a column has by itself, which only its schema says.
    database = root / "app.sqlite"
    run(database, f"CREATE TABLE notes(id INTEGER PRIMARY KEY, body TEXT DEFAULT '{KEY}')")
    run(database, "INSERT INTO notes(id) VALUES (1)")
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then the row is, and the log says that a copy is left.
    assert ask(database, "SELECT id, body FROM notes") == [(1, hidden(KEY))]
    assert "'app.sqlite' (a copy is left that SQLite does not find)" in log
    assert "in 1 files" not in log


@pytest.mark.parametrize("in_the_log", [True, False])
def test_a_database_with_a_compressed_text_but_no_copy_stays_as_it_is(
    root: Path, calls: IsolatedCalls, in_the_log: bool
) -> None:
    # Given a database with a text that only SQLite can tell to have no copy, in its file or in the one beside it.
    database = root / "app.sqlite"
    make = leave_in_the_log if in_the_log else run
    make(database, "CREATE TABLE notes(body)", ("INSERT INTO notes VALUES (?)", (zstd.compress(b"nothing " * 100),)))
    before = {path: look(path) for path in root.iterdir()}
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then its files are the same.
    assert {path: look(path) for path in root.iterdir()} == before
    assert log == ""


SHORT_ONE: Final = "Tr0ub4dor&3x"
LONGER_ONE: Final = make_key("telegram", 3)[:24]
_PAGE: Final = 512  # the smallest that SQLite has


def _with_scattered_free_pages(path: Path, *statements: Statement) -> None:
    """Run ``statements`` in a database in which the free pages are far from each other."""
    rows: list[Statement] = [("INSERT INTO old VALUES (?, zeroblob(900))", (number,)) for number in range(60)]
    run(
        path,
        f"PRAGMA page_size={_PAGE}",
        "CREATE TABLE old(id INTEGER PRIMARY KEY, body)",
        "CREATE TABLE notes(id INTEGER PRIMARY KEY, body TEXT)",
        *rows,
        "DELETE FROM old WHERE id % 9 = 0",
        *statements,
    )


@pytest.mark.parametrize("secret", [SHORT_ONE, LONGER_ONE], ids=["a password", "a key"])
def test_a_key_that_the_border_of_a_page_cuts_is_found(root: Path, calls: IsolatedCalls, secret: str) -> None:
    # Given a database for each place that a secret can have around the borders of the pages that a text is on.
    copies = SecretCopies([secret])
    texts = {f"{n}.db": f"{'.' * n} password: {secret}\n{'.' * (2 * _PAGE - n)}" for n in range(_PAGE)}
    for name, text in texts.items():
        _with_scattered_free_pages(root / name, ("INSERT INTO notes(body) VALUES (?)", (text,)))
    hidden_from_a_look = [name for name in texts if not copies.spelled.shown((root / name).read_bytes())]
    assert len(hidden_from_a_look) >= 5
    # When the folder is cleaned.
    log = clean(root, calls, copies=copies)
    # Then it is gone in each, and nothing else is another.
    assert f"in {len(texts)} files" in log
    assert "WARNING" not in log
    for name, text in texts.items():
        ((found,),) = ask(root / name, "SELECT body FROM notes")
        assert isinstance(found, str)
        before, after = text.split(secret)
        assert (found[: len(before)], found[-len(after) :], len(found)) == (before, after, len(text))
        assert not copies.spelled.shown(found.encode())
        assert ask(root / name, "PRAGMA integrity_check") == [("ok",)]


def _where_a_border_cuts(folder: Path, make: Callable[[Path, str], None], copies: SecretCopies) -> Path:
    """A database that ``make`` writes with a text in it, in which no look at the bytes finds the password."""
    folder.mkdir()
    for length in range(_PAGE):
        path = folder / f"{length}.db"
        make(path, f"{'.' * length} password: {SHORT_ONE}\n{'.' * (2 * _PAGE - length)}")
        if not copies.spelled.shown(path.read_bytes()):
            return path
    raise AssertionError


def test_a_copy_that_only_sqlite_shows_and_nobody_can_change_is_named(
    root: Path, calls: IsolatedCalls, tmp_path: Path
) -> None:
    # Given a database with a password in what a search index says of itself, and one with it in the schema.
    copies = SecretCopies([SHORT_ONE])

    def in_an_index(path: Path, text: str) -> None:
        index = "CREATE VIRTUAL TABLE found USING fts5(body)"
        _with_scattered_free_pages(path, index, ("INSERT INTO found_config VALUES ('note', ?)", (text,)))

    def in_the_schema(path: Path, text: str) -> None:
        _with_scattered_free_pages(path, f"CREATE VIEW seen AS SELECT '{text}'")

    for name, make in {"index.db": in_an_index, "schema.db": in_the_schema}.items():
        _ = shutil.copyfile(_where_a_border_cuts(tmp_path / name, make, copies), root / name)
    # When the folder is cleaned.
    log = clean(root, calls, copies=copies)
    # Then the log says that a copy is left.
    assert "'index.db' (a copy is left that SQLite does not find)" in log
    assert "'schema.db' (a copy is left that SQLite does not find)" in log


def test_a_database_that_sqlite_refuses_is_named_also_when_it_shows_no_copy(root: Path, calls: IsolatedCalls) -> None:
    # Given databases without a copy that anybody sees: one with a broken schema, and one with a broken page.
    make_database(root / "schema.db", "nothing")
    with closing(sqlite3.connect(root / "schema.db")) as db, db:
        write_schema(db, "notes", "CREATE TABLE notes(id INTEGER PRIMARY KEY, body TEXT")
    make_database(root / "page.db", "nothing " * 2_000)
    data = bytearray((root / "page.db").read_bytes())
    data[4096 : 4096 + 40] = b"\xa5" * 40
    _ = (root / "page.db").write_bytes(data)
    before = {path: look(path) for path in root.iterdir()}
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then they are the same, and the log names them, since a copy could be where nobody can look.
    assert {path: look(path) for path in root.iterdir()} == before
    assert "'schema.db' (SQLite refuses it)" in log
    assert "'page.db' (SQLite refuses it)" in log


@pytest.mark.parametrize("beside", [(), ("-wal", "-shm"), ("-wal",)], ids=["alone", "with a log", "without its index"])
@pytest.mark.parametrize("mode", ["DELETE", "WAL"])
def test_a_look_at_a_database_leaves_no_trace(
    root: Path, calls: IsolatedCalls, mode: str, beside: Sequence[str]
) -> None:
    # Given a database without a copy, as a program closes it or as a guest leaves it that is killed, with two names.
    database = root / "app.sqlite"
    run(database, "CREATE TABLE notes(body)", ("INSERT INTO notes VALUES (?)", ("nothing " * 1_000,)))
    with closing(sqlite3.connect(database)) as db:
        _ = db.execute(f"PRAGMA journal_mode={mode}").fetchall()
    if beside:
        leave_in_the_log(database, ("INSERT INTO notes VALUES (?)", ("nothing more",)))
        for suffix in {"-wal", "-shm"} - {*beside}:
            (root / f"app.sqlite{suffix}").unlink()
    (root / "second").hardlink_to(database)
    database.chmod(0o440)
    before = {path: look(path) for path in root.iterdir()}
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then no file is another, and none came up beside it.
    assert {path: look(path) for path in root.iterdir()} == before
    assert log == ""


def test_a_database_with_a_text_that_nobody_can_look_through_is_named(
    root: Path, calls: IsolatedCalls, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a database in which nothing shows a copy, with a packed text that goes on for too long to say so.
    monkeypatch.setattr(guest_secret_copies, "_LONGEST_TEXT", 50_000)
    database = root / "app.sqlite"
    run(database, "CREATE TABLE notes(body)", ("INSERT INTO notes VALUES (?)", (zstd.compress(b"." * 60_000),)))
    before = look(database)
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then it keeps the text, and the log names it.
    assert look(database) == before
    assert "'app.sqlite' (a change would lose something)" in log


def test_a_database_that_sqlite_opens_at_the_second_attempt_is_clean(
    root: Path, calls: IsolatedCalls, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a database with a journal that costs the first attempt, as one does that names another file.
    make_database(root / "app.sqlite")
    _ = (root / "app.sqlite-journal").write_bytes(b"x" * 600)
    connect = GuestDatabase.connect
    refused: list[str] = []

    @contextmanager
    def refuse_once(
        self: GuestDatabase, *, writable: bool = False, timeout: float = 1, tables: Collection[str] | None = ()
    ) -> Generator[sqlite3.Connection]:
        with connect(self, writable=writable, timeout=timeout, tables=tables) as db:
            if not refused:
                refused.append(self.path.name)
                _ = sqlite3.connect(self.path.parent / "no folder/no file")
            yield db

    monkeypatch.setattr(GuestDatabase, "connect", refuse_once)
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then the database is clean.
    assert refused == ["app.sqlite"]
    assert is_clean(root / "app.sqlite", "database")
    assert "WARNING" not in log


@pytest.mark.parametrize("magic", [0x377F0682, 0x377F0683])
@pytest.mark.parametrize("mode", ["DELETE", "WAL"])
@pytest.mark.parametrize("text", [TEXT, "nothing"])
def test_a_database_beside_the_log_of_another_version_is_clean(
    root: Path, calls: IsolatedCalls, text: str, mode: str, magic: int
) -> None:
    # Given a database with a file beside it that no SQLite can read, and that keeps every one from the database.
    database = root / "app.sqlite"
    make_database(database, text)
    with closing(sqlite3.connect(database)) as db:
        _ = db.execute(f"PRAGMA journal_mode={mode}").fetchall()
    before = database.read_bytes()
    _ = (root / "app.sqlite-wal").write_bytes(wal_header(magic, 3_007_001) + bytes(4_120))
    _ = shutil.copytree(root, root.parent / "same")
    with pytest.raises(sqlite3.OperationalError, match="unable to open"):
        _ = ask(root.parent / "same/app.sqlite", "SELECT * FROM notes")
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then that file is gone, and the database is clean like any other.
    assert [path.name for path in root.iterdir()] == ["app.sqlite"]
    assert is_clean(database, "database") if text == TEXT else database.read_bytes() == before
    assert "WARNING" not in log


# SQLite asks the other table for its columns when the index names none.
def _with_an_index_of_itself(path: Path) -> None:
    run(path, "CREATE VIRTUAL TABLE f USING fts4(body)")
    with closing(sqlite3.connect(path)) as db, db:
        write_schema(db, "f", 'CREATE VIRTUAL TABLE f USING fts4(content="f")')


def _with_two_indexes_of_each_other(path: Path) -> None:
    run(path, "CREATE VIRTUAL TABLE f USING fts4(body)", "CREATE VIRTUAL TABLE g USING fts4(body)")
    with closing(sqlite3.connect(path)) as db, db:
        write_schema(db, "f", 'CREATE VIRTUAL TABLE f USING fts4(content="g")')
        write_schema(db, "g", 'CREATE VIRTUAL TABLE g USING fts4(content="f")')


@pytest.mark.parametrize("text", [TEXT, "nothing"])
@pytest.mark.parametrize("make", [_with_an_index_of_itself, _with_two_indexes_of_each_other])
def test_a_search_index_that_leads_back_to_itself_stops_nothing(
    root: Path, calls: IsolatedCalls, make: Callable[[Path], None], text: str
) -> None:
    # Given a database in which SQLite calls a table locked at every attempt, since it needs that one to open it.
    make(root.parent / "one.db")
    with pytest.raises(sqlite3.OperationalError) as refused:
        _ = ask(root.parent / "one.db", "SELECT * FROM f")
    assert refused.value.sqlite_errorcode == sqlite3.SQLITE_LOCKED
    make_database(root / "a.db", text)
    make(root / "a.db")
    make_database(root / "z.db")
    before = look(root / "a.db")
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then it stays, the log names it when there is a copy in it, and the next one is clean.
    assert look(root / "a.db") == before
    assert ("'a.db' (SQLite refuses it)" in log) == (text == TEXT)
    assert is_clean(root / "z.db", "database")


@pytest.mark.parametrize("beside", [False, True], ids=["alone", "with a journal"])
def test_a_database_that_sqlite_never_opens_is_named(
    root: Path, calls: IsolatedCalls, monkeypatch: pytest.MonkeyPatch, beside: bool
) -> None:
    # Given a database that costs every attempt, whatever the guest has done to it.
    make_database(root / "a.db")
    make_database(root / "z.db")
    if beside:
        _ = (root / "a.db-journal").write_bytes(b"x" * 600)
    connect = GuestDatabase.connect

    @contextmanager
    def refuse(
        self: GuestDatabase, *, writable: bool = False, timeout: float = 1, tables: Collection[str] | None = ()
    ) -> Generator[sqlite3.Connection]:
        with connect(self, writable=writable, timeout=timeout, tables=tables) as db:
            if self.path.name == "a.db":
                _ = sqlite3.connect(self.path.parent / "no folder/no file")
            yield db

    monkeypatch.setattr(GuestDatabase, "connect", refuse)
    before = (root / "a.db").read_bytes()
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then it stays, the log names it, and the next one is clean.
    assert (root / "a.db").read_bytes() == before
    assert "'a.db' (SQLite refuses it)" in log
    assert is_clean(root / "z.db", "database")


def test_a_closed_database_in_wal_mode_gets_no_file_beside_it(root: Path, calls: IsolatedCalls) -> None:
    # Given two databases as a program closes them, with a copy in each, and in one a search index of nothing.
    for name in ("clean.db", "stays.db"):
        make_database(root / name)
    run(root / "stays.db", "CREATE VIRTUAL TABLE found USING fts5(body, content='nowhere')")
    for name in ("clean.db", "stays.db"):
        with closing(sqlite3.connect(root / name)) as db:
            _ = db.execute("PRAGMA journal_mode=WAL").fetchall()
    for path in {*root.iterdir()} - {root / "clean.db", root / "stays.db"}:
        path.unlink()
    before = look(root / "stays.db")
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then the second one has not changed, and there are the same files as before.
    assert {path.name for path in root.iterdir()} == {"clean.db", "stays.db"}
    assert is_clean(root / "clean.db", "database")
    assert look(root / "stays.db") == before
    assert "'stays.db' (a change would lose something)" in log


@pytest.mark.parametrize("text", [TEXT, "nothing " * 20])
def test_what_a_killed_guest_left_half_done_is_undone_and_then_looked_at(
    root: Path, calls: IsolatedCalls, text: str
) -> None:
    # Given a database in the middle of a change, a part of which is in its file already.
    database, live = root / "app.sqlite", root.parent / "live.sqlite"
    rows: list[Statement] = [("INSERT INTO notes(body) VALUES (?)", (f"{n} {text}",)) for n in range(3_000)]
    run(live, "CREATE TABLE notes(id INTEGER PRIMARY KEY, body TEXT)", *rows)
    with closing(sqlite3.connect(live, isolation_level=None)) as db:
        for statement in ("synchronous=OFF", "cache_size=2", "cache_spill=1"):
            _ = db.execute(f"PRAGMA {statement}").fetchall()
        _ = db.execute("BEGIN")
        _ = db.execute("UPDATE notes SET body = 'half done'")
        for suffix in ("", "-journal"):
            _ = shutil.copyfile(f"{live}{suffix}", f"{database}{suffix}")
    assert b"half done" in database.read_bytes()
    (root / "openclaw.json").hardlink_to(database)
    before = look(root / "openclaw.json")
    # When the folder is cleaned.
    log = clean(root, calls, "openclaw.json")
    # Then each row is as it was before the change, without the copies, and only under this name.
    assert look(root / "openclaw.json") == before
    assert ask(database, "SELECT body FROM notes ORDER BY id") == [
        (f"{n} {CLEAN if text == TEXT else text}",) for n in range(3_000)
    ]
    assert ask(database, "PRAGMA integrity_check") == [("ok",)]
    assert "WARNING" not in log


@pytest.mark.parametrize("kind", ["fts5(body, content='notes', content_rowid='id')", "fts4(body, content='notes')"])
def test_a_search_index_with_words_of_its_own_keeps_them(root: Path, calls: IsolatedCalls, kind: str) -> None:
    # Given a search index into which a program puts the words of a text in another spelling than the text has.
    database = root / "search.db"
    run(
        database,
        "CREATE TABLE notes(id INTEGER PRIMARY KEY, body TEXT)",
        ("INSERT INTO notes(body) VALUES (?), (?)", (TEXT, "tiếngViệt")),
        f"CREATE VIRTUAL TABLE found USING {kind}",
        "INSERT INTO found(rowid, body) VALUES (2, 'tiếng việt')",
    )
    before = look(database)
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then it is the same: an index that SQLite makes of the text would not have these words.
    assert look(database) == before
    assert ask(database, "SELECT rowid FROM found WHERE found MATCH 'việt'") == [(2,)]
    assert "'search.db' (" in log


def test_a_name_that_only_looks_like_one_beside_a_database_is_a_file(root: Path, calls: IsolatedCalls) -> None:
    # Given files that end like those of SQLite, beside a file and a folder that are no database, and beside nothing.
    make_plain(root / "notes")
    (root / "folder").mkdir()
    names = ["notes-wal", "folder-journal", "gone-shm", "-wal"]
    for name in names:
        make_plain(root / name)
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then they are clean like any other.
    assert all(is_clean(root / name, "plain") for name in names)
    assert "in 5 files" in log


def test_a_file_beside_a_database_that_stays_stays_too(root: Path, calls: IsolatedCalls) -> None:
    # Given a database that somebody else cleans, with a commit in the file beside it.
    leave_in_the_log(root / "app.sqlite", "CREATE TABLE notes(body)", ("INSERT INTO notes VALUES (?)", (TEXT,)))
    before = {path: look(path) for path in root.iterdir()}
    # When the folder is cleaned but for that one.
    _ = clean(root, calls, "app.sqlite")
    # Then neither has changed.
    assert {path: look(path) for path in root.iterdir()} == before


@pytest.mark.parametrize("costly", [0, 3, 7])
def test_a_file_that_costs_a_process_is_named_and_the_others_are_clean(
    root: Path, monkeypatch: pytest.MonkeyPatch, costly: int
) -> None:
    # Given a file with which every process dies, in the middle of its work on that file.
    names = [f"{number}.env" for number in range(8)]
    for name in names:
        make_plain(root / name)
    (root / names[costly]).chmod(0o400)
    lost: list[int] = []

    def call(
        _self: IsolatedCalls,
        _seconds: float,
        function: Callable[[Path, Sequence[str], SecretCopies], files.Cleaned],
        folder: Path,
        some: Sequence[str],
        copies: SecretCopies,
    ) -> files.Cleaned:
        if names[costly] in some:
            lost.append(len(some))
            (root / names[costly]).chmod(0o600)
            _ = (root / ".mirror-left").write_text(TEXT, encoding="utf-8")
            raise LostCallError("its process ended with -9")
        return function(folder, some, copies)

    monkeypatch.setattr(IsolatedCalls, "call", call)
    # When the folder is cleaned.
    log = clean(root, IsolatedCalls())
    # Then it took a few processes to find it, it is as it was, and nothing that they wrote is left.
    assert lost == [8, 4, 2, 1]
    assert shown_in(root) == [names[costly]]
    assert (root / names[costly]).read_text(encoding="utf-8") == TEXT
    assert stat.S_IMODE((root / names[costly]).stat().st_mode) == 0o400
    assert f"'{names[costly]}' (it cost a process)" in log
    assert "in 7 files" in log


def _of_its_own(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Have a real child process keep its reservations and its files where the test does."""
    monkeypatch.setenv("STORAGE_LOCAL_ROOT", str(private_ledger(monkeypatch)))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))


def test_a_folder_is_cleaned_in_another_process(root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Given a file of each kind, and one that is damaged.
    _of_its_own(monkeypatch, tmp_path)
    for kind, make in KINDS.items():
        make(root / kind)
    _cut(make_zip)(root / "damaged.zip")
    # When the folder is cleaned by a real one.
    with IsolatedCalls() as calls:
        log = clean(root, calls)
    # Then its answer has come back.
    assert all(is_clean(root / kind, kind) for kind in KINDS)
    assert "in 5 files" in log
    assert "'damaged.zip' (it is damaged)" in log


def test_the_next_process_goes_on_after_one_that_was_lost(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given two files, with one of which a real process ends.
    _of_its_own(monkeypatch, tmp_path)
    make_plain(root / "first.env")
    make_plain(root / "costly")
    real = IsolatedCalls.call

    def call(
        self: IsolatedCalls,
        seconds: float,
        function: Callable[[Path, Sequence[str], SecretCopies], files.Cleaned],
        folder: Path,
        some: Sequence[str],
        copies: SecretCopies,
    ) -> files.Cleaned:
        if "costly" in some:
            return real(self, seconds, os._exit, 3)
        return real(self, seconds, function, folder, some, copies)

    monkeypatch.setattr(IsolatedCalls, "call", call)
    # When the folder is cleaned.
    with IsolatedCalls() as calls:
        log = clean(root, calls)
    # Then the other one is clean.
    assert is_clean(root / "first.env", "plain")
    assert "'costly' (it cost a process)" in log


def test_an_error_of_the_process_itself_is_for_the_caller(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Given an engine that is about to stop, with all its processes.
    make_plain(root / ".env")

    def call(*_arguments: object) -> None:
        raise ChildProcessError("Somebody stopped the process of a call")

    monkeypatch.setattr(IsolatedCalls, "call", call)
    # When the folder is cleaned, then the caller hears of it.
    with pytest.raises(ChildProcessError):
        _ = clean(root, IsolatedCalls())


@pytest.mark.parametrize("kind", ["gzip", "zstd", "zip", "database"])
def test_a_full_disk_is_for_the_caller(
    root: Path, calls: IsolatedCalls, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    # Given an archive that has to be written anew, or a database that needs a journal, and no room for it.
    KINDS[kind](root / "archive")
    before = look(root / "archive")
    _ = full_disk(monkeypatch)
    # When the folder is cleaned, then the caller hears of it, since the next attempt may find room.
    with pytest.raises(OSError, match="headroom") as error:
        _ = clean(root, calls)
    # And the file is as it was.
    assert error.value.errno == errno.ENOSPC
    assert look(root / "archive") == before
    assert [*root.iterdir()] == [root / "archive"]


@pytest.mark.parametrize("code", [errno.ENOSPC, errno.EDQUOT, errno.EIO])
def test_a_disk_that_refuses_a_change_is_for_the_caller(
    root: Path, calls: IsolatedCalls, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    # Given a disk that takes no byte more.
    make_plain(root / ".env")
    (root / ".env").chmod(0o400)

    def pwrite(*_arguments: object) -> int:
        raise OSError(code, "The disk refuses")

    monkeypatch.setattr(os, "pwrite", pwrite)
    # When the folder is cleaned, then the caller hears of it, and the file has its mode.
    with pytest.raises(OSError, match="The disk refuses"):
        _ = clean(root, calls)
    assert stat.S_IMODE((root / ".env").stat().st_mode) == 0o400


@pytest.mark.parametrize("code", [sqlite3.SQLITE_BUSY, sqlite3.SQLITE_IOERR, sqlite3.SQLITE_PERM])
def test_what_may_pass_in_a_database_is_for_the_caller(
    root: Path, calls: IsolatedCalls, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    # Given a database that somebody else has locked, or a disk that does not give it.
    make_database(root / "app.sqlite")
    before = look(root / "app.sqlite")

    def refuse(*_arguments: object, **_options: object) -> None:
        error = sqlite3.OperationalError("not now")
        error.sqlite_errorcode = code
        raise error

    monkeypatch.setattr(GuestDatabase, "connect", refuse)
    # When the folder is cleaned, then the caller hears of it, and the file is as it was.
    with pytest.raises(sqlite3.OperationalError, match="not now"):
        _ = clean(root, calls)
    assert look(root / "app.sqlite") == before


def test_a_change_is_on_the_disk_before_the_answer(
    root: Path, calls: IsolatedCalls, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a file of each kind.
    for kind, make in KINDS.items():
        make(root / kind)
    flushed: set[int] = set()
    flush = os.fsync

    def fsync(fd: int) -> None:
        flushed.add(os.fstat(fd).st_ino)
        flush(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    # When the folder is cleaned.
    _ = clean(root, calls)
    # Then each was flushed: the next step removes the logins from which a second attempt would learn the secrets.
    assert {path.name for path in root.iterdir() if path.stat().st_ino not in flushed} == set()


@pytest.mark.parametrize("names", [1, 2])
def test_a_file_of_a_terabyte_with_holes_is_read_only_where_it_has_data(
    root: Path, calls: IsolatedCalls, names: int
) -> None:
    # Given a file that is a terabyte long and takes a few blocks, with a key in the middle and at its end.
    path = root / "disk.img"
    size, places = 1 << 40, (1 << 39, (1 << 40) - len(TEXT))
    with path.open("wb") as file:
        _ = file.truncate(size)
        for place in places:
            _ = os.pwrite(file.fileno(), TEXT.encode(), place)
    if names == 2:
        (root / "openclaw.json").hardlink_to(path)
    # When the folder is cleaned.
    log = clean(root, calls, "openclaw.json")
    # Then both are gone, and it still has its holes.
    info = path.stat()
    with path.open("rb") as file:
        assert [os.pread(file.fileno(), len(TEXT), place) for place in places] == [CLEAN.encode()] * 2
    assert info.st_size == size
    assert info.st_blocks * 512 < 64 * 1024 * 1024
    assert "in 1 files" in log


def test_what_somebody_else_cleans_stays_as_it_is(root: Path, calls: IsolatedCalls) -> None:
    # Given files that somebody else cleans, one of them in a folder, and one with the same name elsewhere.
    kept = [root / "openclaw.json", root / "state/openclaw.sqlite", root / "kept/a/.env"]
    for path in (*kept, root / "workspace/openclaw.json"):
        path.parent.mkdir(parents=True, exist_ok=True)
        make_plain(path)
    before = [look(path) for path in kept]
    # When the folder is cleaned but for those.
    log = clean(root, calls, "openclaw.json", "state/openclaw.sqlite", "kept")
    # Then only the other one is clean.
    assert [look(path) for path in kept] == before
    assert is_clean(root / "workspace/openclaw.json", "plain")
    assert "in 1 files" in log


def test_a_folder_without_a_copy_stays_as_it_is(root: Path, calls: IsolatedCalls) -> None:
    # Given a file of each kind without a copy, one that others may not read, and one that is empty.
    make_plain(root / "plain")
    _ = (root / "plain").write_text("nothing", encoding="utf-8")
    make_gzip(root / "gzip", b"nothing")
    make_zstd(root / "zstd", b"nothing")
    make_zip(root / "zip", b"nothing")
    make_database(root / "database", "nothing")
    (root / "empty").touch()
    (root / "plain").chmod(0o400)
    before = {path: look(path) for path in root.iterdir()}
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then every file is the same, and the log says nothing.
    assert {path: look(path) for path in root.iterdir()} == before
    assert log == ""


def test_a_second_run_changes_nothing(root: Path, calls: IsolatedCalls) -> None:
    # Given a folder that was cleaned.
    for kind, make in KINDS.items():
        make(root / kind)
    make_document(root / "report.docx", TEXT)
    assert "in 6 files" in clean(root, calls)
    before = {path: look(path) for path in root.iterdir()}
    # When it is cleaned once more, as after an attempt that failed later.
    log = clean(root, calls)
    # Then every file is the same.
    assert {path: look(path) for path in root.iterdir()} == before
    assert log == ""


def test_without_a_secret_nothing_is_read(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Given a company that has no key.
    make_plain(root / ".env")

    def call(*_arguments: object) -> None:
        raise AssertionError("a file was read")

    monkeypatch.setattr(IsolatedCalls, "call", call)
    # When the folder is cleaned, then nothing happens.
    assert clean(root, IsolatedCalls(), copies=NO_SECRETS) == ""


def test_a_large_folder_is_cleaned_in_many_calls(
    root: Path, calls: IsolatedCalls, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given more files than go into one call, by their number and by their bytes.
    monkeypatch.setattr(files, "_MOST_FILES", 4)
    monkeypatch.setattr(files, "_MOST_BYTES", 100_000)
    sizes = {f"{number}.txt": size for number, size in enumerate([40_000] * 5 + [300_000] + [10] * 11)}
    for name, size in sizes.items():
        _ = (root / name).write_bytes(b"." * size)
    asked: list[tuple[float, list[str]]] = []

    def call(
        _self: IsolatedCalls,
        seconds: float,
        function: Callable[[Path, Sequence[str], SecretCopies], files.Cleaned],
        folder: Path,
        some: Sequence[str],
        copies: SecretCopies,
    ) -> files.Cleaned:
        asked.append((seconds, [*some]))
        return function(folder, some, copies)

    monkeypatch.setattr(IsolatedCalls, "call", call)
    # When the folder is cleaned.
    _ = clean(root, calls)
    # Then each file is in one call, and only the one that is too large has a call with more bytes.
    assert sorted(name for _, some in asked for name in some) == sorted(sizes)
    assert all(len(some) <= 4 for _, some in asked)
    assert [some for _, some in asked if sum(map(sizes.__getitem__, some)) > 100_000] == [["5.txt"]]
    # And each has ten minutes, and as long as its bytes take.
    assert [seconds for seconds, _ in asked] == pytest.approx(
        [660 + sum(map(sizes.__getitem__, some)) / 2_000_000 for _, some in asked]
    )


@pytest.mark.parametrize("bytes_per_second", [2_000_000, 0.01])
def test_nothing_more_is_started_once_the_time_is_up(
    root: Path, calls: IsolatedCalls, monkeypatch: pytest.MonkeyPatch, bytes_per_second: float
) -> None:
    # Given files of which one takes half an hour, on a disk that is slow enough for this, or not.
    monkeypatch.setattr(files, "_MOST_FILES", 1)
    monkeypatch.setattr(files, "_BYTES_PER_SECOND", bytes_per_second)
    clock = count(0, 1_800)
    monkeypatch.setattr(files, "monotonic", lambda: float(next(clock)))
    for number in range(5):
        make_plain(root / f"{number}.env")
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then a guest cannot hold the engine for days, and a large folder is still done to its end.
    in_time = bytes_per_second == 0.01
    assert len(shown_in(root)) == (0 if in_time else 3)
    assert ("the time is up, and the rest was not looked at" in log) is not in_time


def test_a_file_with_many_names_is_cleaned_once_for_all_of_them(
    root: Path, calls: IsolatedCalls, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a file with forty names in several folders, more than go into one call.
    monkeypatch.setattr(files, "_MOST_FILES", 15)
    first = root / "first.bin"
    _ = first.write_bytes(TEXT.encode() + b"." * 200_000)
    names = [root / f"{number % 3}/{number}.bin" for number in range(39)]
    for name in names:
        name.parent.mkdir(exist_ok=True)
        name.hardlink_to(first)
    before = first.stat()
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then it is still one file, which takes no more room, and is clean under each name.
    after = first.stat()
    assert (after.st_ino, after.st_nlink, after.st_blocks) == (before.st_ino, 40, before.st_blocks)
    assert {name.stat().st_ino for name in names} == {before.st_ino}
    assert first.read_bytes() == CLEAN.encode() + b"." * 200_000
    assert "WARNING" not in log


@pytest.mark.parametrize("kept", ["openclaw.json", "credentials", "locked"])
def test_a_file_that_has_to_stay_under_one_name_is_clean_under_the_others(
    root: Path, calls: IsolatedCalls, monkeypatch: pytest.MonkeyPatch, kept: str
) -> None:
    # Given a file with a few names, of which one is for somebody else, or in a folder that nobody may look into.
    monkeypatch.setattr(files, "_MOST_FILES", 2)
    stays = root / kept if kept.endswith(".json") else root / kept / "a/deep.json"
    stays.parent.mkdir(parents=True, exist_ok=True)
    make_plain(stays)
    names = [root / f"{number}.env" for number in range(5)]
    for name in names:
        name.hardlink_to(stays)
    before = look(stays)
    change = os.chmod

    def chmod(path: str, mode: int, *, dir_fd: int | None = None) -> None:
        if path == "locked":
            raise PermissionError(errno.EPERM, "Operation not permitted")
        change(path, mode, dir_fd=dir_fd)

    if kept == "locked":
        (root / kept).chmod(0o500)
        monkeypatch.setattr(os, "chmod", chmod)
    # When the folder is cleaned but for that name.
    _ = clean(root, calls, "openclaw.json", "credentials")
    # Then only the others are clean.
    assert look(stays) == before
    assert all(is_clean(name, "plain") for name in names)


def test_a_name_that_goes_while_the_others_are_looked_for_changes_nothing(
    root: Path, calls: IsolatedCalls, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a file for somebody else that is also what stands beside a database, and has a third name further below.
    monkeypatch.setattr(files, "_MOST_FILES", 1)
    leave_in_the_log(root / "app.sqlite", "CREATE TABLE notes(body)", ("INSERT INTO notes VALUES (?)", (TEXT,)))
    (root / "openclaw.json").hardlink_to(root / "app.sqlite-wal")
    (root / "work/below").mkdir(parents=True)
    (root / "work/below/third").hardlink_to(root / "app.sqlite-wal")
    make_plain(root / "work/.env")
    before = look(root / "openclaw.json")
    # When the database is cleaned, and with it the file beside it, before the third name is found.
    _ = clean(root, calls, "openclaw.json")
    # Then the one for somebody else has not changed.
    assert ask(root / "app.sqlite", "SELECT body FROM notes") == [(CLEAN,)]
    assert look(root / "openclaw.json") == before


def _larger_when_it_is_packed_anew(path: Path) -> None:
    """A text that repeats itself at a distance over which only a program that is told to finds it."""
    block = random.Random("window").randbytes(3 * 1024 * 1024)
    options: dict[int, int] = {zstd.CompressionParameter.window_log: 27}
    _ = path.write_bytes(zstd.compress(TEXT.encode() + block * 3, options=options))


@pytest.mark.parametrize("names", [1, 3])
def test_a_small_archive_does_not_fill_the_disk(
    root: Path, calls: IsolatedCalls, monkeypatch: pytest.MonkeyPatch, names: int
) -> None:
    # Given an archive that is three times as long when it is packed anew, under one name or some.
    monkeypatch.setattr(files, "_MOST_ADDED", 1024 * 1024)
    monkeypatch.setattr(files, "_MOST_FILES", 2)
    path = root / "a.zst"
    _larger_when_it_is_packed_anew(path)
    for number in range(1, names):
        (root / f"{number}.zst").hardlink_to(path)
    make_plain(root / "z.env")
    make_gzip(root / "z.gz")
    before = look(path)
    assert len(before[0]) < 4 * 1024 * 1024
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then it stays, the log says why, nothing is left beside it, and the other files are clean.
    is_the_same = look(path) == before  # nobody waits for pytest to compare megabytes
    assert is_the_same
    assert log.count("(a clean one would take too much of the disk)") == names
    assert is_clean(root / "z.env", "plain")
    assert is_clean(root / "z.gz", "gzip")
    assert [*root.glob(".mirror-*")] == []


@pytest.mark.parametrize("says_no", [False, True])
def test_a_database_does_not_grow_beyond_the_room_that_there_is(
    root: Path, calls: IsolatedCalls, monkeypatch: pytest.MonkeyPatch, says_no: bool
) -> None:
    # Given a database with a packed text that is three times as long when it is packed anew, and one to clean behind it.
    # It can have tables called like the functions that tell its size, which say that it has none.
    monkeypatch.setattr(files, "_MOST_ADDED", 1024 * 1024)
    _larger_when_it_is_packed_anew(packed := root.parent / "packed.zst")
    database = root / "a.db"
    run(database, "CREATE TABLE notes(body)", ("INSERT INTO notes VALUES (?), (?)", (packed.read_bytes(), TEXT)))
    if says_no:
        run(database, "CREATE TABLE pragma_page_size(page_size)", "INSERT INTO pragma_page_size VALUES (1)")
        run(database, "CREATE TABLE pragma_page_count(page_count)", "INSERT INTO pragma_page_count VALUES (0)")
    make_database(root / "z.db")
    before = database.read_bytes()
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then the first one is the same, the log names it, and the other is clean.
    is_the_same = database.read_bytes() == before
    assert is_the_same
    assert "1 files of guest 7 may have a copy of a secret left: 'a.db' (SQLite refuses it)" in log
    assert is_clean(root / "z.db", "database")


def test_a_table_with_the_name_of_a_function_does_not_stop_the_cleaning(root: Path, calls: IsolatedCalls) -> None:
    # Given a database with a table called like the function that tells how large its pages are, and none in it.
    database = root / "app.sqlite"
    make_database(database)
    run(database, "CREATE TABLE pragma_page_size(page_size)", "INSERT INTO pragma_page_size VALUES (0)")
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then it is clean like any other.
    assert is_clean(database, "database")
    assert ask(database, "SELECT page_size FROM pragma_page_size") == [(0,)]
    assert "WARNING" not in log


def test_databases_of_one_call_share_the_room(
    root: Path, calls: IsolatedCalls, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given two such databases, and room for what one of them gets longer.
    _larger_when_it_is_packed_anew(packed := root.parent / "packed.zst")
    monkeypatch.setattr(files, "_MOST_ADDED", 3 * packed.stat().st_size)
    for name in ("a.db", "b.db"):
        rows = ("INSERT INTO notes VALUES (?), (?)", (packed.read_bytes(), TEXT))
        run(root / name, "CREATE TABLE notes(body)", rows)
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then one is clean, and the other is named.
    assert "in 1 files of guest 7" in log
    assert "1 files of guest 7 may have a copy" in log


@pytest.mark.parametrize("says_no", [False, True])
def test_a_database_whose_pages_are_not_on_the_disk_does_not_fill_it(
    root: Path, calls: IsolatedCalls, monkeypatch: pytest.MonkeyPatch, says_no: bool
) -> None:
    # Given a database with a long list of free pages, of which none is on the disk. It can have a table called like the
    # function that counts them, which says that there is none.
    monkeypatch.setattr(files, "_MOST_ADDED", 1024 * 1024)
    whole, database = root.parent / "whole.db", root / "a.db"
    run(whole, "PRAGMA page_size=65536", "CREATE TABLE notes(body)", ("INSERT INTO notes VALUES (?)", (TEXT,)))
    if says_no:
        run(whole, "CREATE TABLE pragma_page_count(page_count)", "INSERT INTO pragma_page_count VALUES (0)")
    run(whole, "INSERT INTO notes VALUES (zeroblob(40000000))", "DELETE FROM notes WHERE typeof(body) = 'blob'")
    with whole.open("rb") as old, database.open("wb") as new:
        first = old.read(65536)
        (trunk,) = struct.unpack_from(">I", first, 32)
        _ = old.seek((trunk - 1) * 65536)
        (_, count_of_free, *free) = struct.unpack(">16384I", old.read(65536))
        for number in {*range(1, whole.stat().st_size // 65536 + 1)}.difference(free[:count_of_free]):
            _ = old.seek((number - 1) * 65536), new.seek((number - 1) * 65536)
            _ = new.write(old.read(65536))
        _ = new.truncate(whole.stat().st_size)
    assert ask(database, "PRAGMA integrity_check") == [("ok",)]
    assert database.stat().st_blocks * 512 < 20_000_000
    before = look(database)
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then it stays, and the log says why.
    is_the_same = look(database) == before
    assert is_the_same
    assert "'a.db' (a clean one would take too much of the disk)" in log


def test_names_that_wait_for_others_do_not_take_all_memory(
    root: Path, calls: IsolatedCalls, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given many files in many folders, each with a second name that is for somebody else.
    monkeypatch.setattr(files, "_MOST_WAITING", 5)
    monkeypatch.setattr(files, "_MOST_FILES", 1)
    for name in ("openclaw", *map(str, range(24))):
        (root / name).mkdir()
    for number in range(24):
        make_plain(root / f"{number}/.env")
        (root / f"openclaw/{number}").hardlink_to(root / f"{number}/.env")
    found: list[str] = []
    found_before_a_call: list[int] = []
    walk, call = os.fwalk, IsolatedCalls.call

    def walk_and_count(top: Path, *, onerror: Callable[[OSError], object]) -> Iterator[tuple[object, ...]]:
        for path, *others in walk(top, onerror=onerror):
            found.append(path)
            yield path, *others

    def count_and_call(self: IsolatedCalls, seconds: float, function: Callable[..., files.Cleaned], *args: object):
        found_before_a_call.append(len(found))
        return call(self, seconds, function, *args)

    monkeypatch.setattr(os, "fwalk", walk_and_count)
    monkeypatch.setattr(IsolatedCalls, "call", count_and_call)
    # When the folder is cleaned but for that one.
    _ = clean(root, calls, "openclaw")
    # Then the first are clean long before the last are found.
    assert len(found_before_a_call) == 24
    assert found_before_a_call[0] < len(found) / 2
    assert all(is_clean(root / f"{number}/.env", "plain") for number in range(24))


def test_a_name_that_is_found_after_the_others_were_cleaned_is_clean_as_well(
    root: Path, calls: IsolatedCalls, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given many files with a second name, which is the one for somebody else or in a folder that comes at any time.
    monkeypatch.setattr(files, "_MOST_WAITING", 5)
    for folder in ("a", "openclaw", "z"):
        (root / folder).mkdir()
    for number in range(12):
        make_plain(root / f"a/{number}.env")
        (root / ("openclaw" if number % 2 else "z") / f"{number}.env").hardlink_to(root / f"a/{number}.env")
    stays = {path: look(path) for path in (root / "openclaw").iterdir()}
    # When the folder is cleaned but for one folder.
    log = clean(root, calls, "openclaw")
    # Then all others are clean, and those for somebody else are as they were.
    assert {path: look(path) for path in (root / "openclaw").iterdir()} == stays
    assert all(is_clean(path, "plain") for folder in ("a", "z") for path in (root / folder).iterdir())
    assert "WARNING" not in log


def _taken(root: Path) -> int:
    """What the files in a folder take on the disk, each once."""
    return sum({info.st_ino: info.st_blocks * 512 for info in map(Path.stat, root.iterdir())}.values())


@pytest.mark.filterwarnings("error")
@pytest.mark.parametrize("kind", ["gzip", "zstd", "zip", "database", "plain"])
def test_the_names_of_a_file_do_not_fill_the_disk(
    root: Path, calls: IsolatedCalls, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    # Given a file with many names, each of which gets a file of its own, and that is no longer when it is made anew.
    most = 400_000
    monkeypatch.setattr(files, "_MOST_ADDED", most)
    monkeypatch.setattr(files, "_MOST_FILES", 4)
    noise = random.Random("noise").randbytes(75_000).hex()
    make: dict[str, Callable[[Path], object]] = {
        "gzip": lambda path: make_gzip(path, f"{TEXT}{noise}".encode()),
        "zstd": lambda path: make_zstd(path, f"{TEXT}{noise}".encode()),
        "zip": lambda path: make_zip(path, f"{TEXT}{noise}".encode()),
        "database": lambda path: make_database(path, f"{TEXT}{noise}"),
        "plain": lambda path: path.write_text(f"{TEXT}{noise[:80_000]}", encoding="utf-8"),
    }
    _ = make[kind](root / "0")
    for number in range(1, 20):
        (root / f"{number}").hardlink_to(root / "0")
    size = _taken(root)
    # When the folder is cleaned, and one of the names is for somebody else.
    log = clean(root, calls, "0")
    # Then as many are clean as there is room for, and the log counts the others.
    cleaned = {path.name for path in root.iterdir() if path.stat().st_ino != (root / "0").stat().st_ino}
    assert _taken(root) - size <= most
    assert (len(cleaned) + 1) * size > most
    assert f"in {len(cleaned)} files of guest 7" in log
    assert f"{19 - len(cleaned)} files of guest 7 may have a copy" in log
    assert "(a clean one would take too much of the disk)" in log


def test_what_a_lost_process_has_added_counts(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Given room for a few names, and a process that dies after it gave the first of them a file of its own.
    _ = private_ledger(monkeypatch)
    monkeypatch.setattr(files, "_MOST_ADDED", 250_000)
    monkeypatch.setattr(files, "_MOST_FILES", 1)
    text = TEXT.encode() + b"." * 100_000
    _ = (root / "openclaw.json").write_bytes(text)
    for number in range(4):
        (root / f"{number}").hardlink_to(root / "openclaw.json")
    lost: list[str] = []

    def call(
        _self: IsolatedCalls,
        _seconds: float,
        function: Callable[[Path, Sequence[str], SecretCopies], files.Cleaned],
        folder: Path,
        some: Sequence[str],
        copies: SecretCopies,
    ) -> files.Cleaned:
        cleaned = function(folder, some, copies)
        if not lost:
            lost.extend(some)
            raise LostCallError("its process ended with -9")
        return cleaned

    monkeypatch.setattr(IsolatedCalls, "call", call)
    # When the folder is cleaned.
    log = clean(root, IsolatedCalls(), "openclaw.json")
    # Then there was room for one more.
    assert "in 1 files of guest 7" in log
    assert log.count("(it cost a process)") == 1
    assert log.count("(a clean one would take too much of the disk)") == 2


def test_a_change_that_adds_nothing_needs_no_room(
    root: Path, calls: IsolatedCalls, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a file of each kind, and no room for a new one.
    monkeypatch.setattr(files, "_MOST_ADDED", 0)
    for kind, make in KINDS.items():
        make(root / kind)
    (root / "second").hardlink_to(root / "plain")
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then all are clean.
    assert all(is_clean(root / kind, kind) for kind in KINDS)
    assert "WARNING" not in log


def test_an_archive_with_a_hole_of_terabytes_needs_the_room_that_it_takes(root: Path, calls: IsolatedCalls) -> None:
    # Given an archive whose list of members comes after a hole of eight terabytes.
    path = root / "hole.zip"
    with ZipFile(path, "w") as archive:
        archive.writestr(ZipInfo("notes.txt"), TEXT)
        archive.start_dir = 1 << 43
    assert path.stat().st_size > 1 << 43
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then it is clean, without the hole.
    with ZipFile(path) as archive:
        assert archive.read("notes.txt") == CLEAN.encode()
    assert path.stat().st_size < 1024
    assert "in 1 files" in log


@pytest.mark.parametrize("kind", ["plain", "gzip", "zstd", "zip"])
def test_a_file_is_not_looked_at_once_more_for_each_of_its_names(
    root: Path, calls: IsolatedCalls, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    # Given a file with many names and no copy in it, one of them for somebody else.
    make: dict[str, Callable[[Path], object]] = {
        "plain": lambda path: path.write_bytes(b"nothing " * 20_000),
        "gzip": lambda path: make_gzip(path, b"nothing " * 20_000),
        "zstd": lambda path: make_zstd(path, b"nothing " * 20_000),
        "zip": lambda path: make_zip(path, b"nothing " * 20_000),
    }
    _ = make[kind](root / "0")
    for number in range(1, 30):
        (root / f"{number}").hardlink_to(root / "0")
    before = look(root / "0")
    read: list[int] = []
    pread = os.pread

    def count_bytes(file: int, size: int, offset: int) -> bytes:
        data = pread(file, size, offset)
        read.append(len(data))
        return data

    monkeypatch.setattr(os, "pread", count_bytes)
    # When the folder is cleaned but for that one.
    log = clean(root, calls, "0")
    # Then its bytes were read once, beside the few that say what each name is.
    assert sum(read) < 2 * len(before[0]) + 30 * 100
    assert look(root / "0") == before
    assert log == ""


def test_the_time_for_a_file_with_many_names_is_that_of_one(
    root: Path, calls: IsolatedCalls, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a file of eight megabytes with fifty names.
    _ = (root / "0").write_bytes(b"." * 8_000_000)
    for number in range(1, 50):
        (root / f"{number}").hardlink_to(root / "0")
    asked: list[float] = []

    def call(
        _self: IsolatedCalls,
        seconds: float,
        function: Callable[[Path, Sequence[str], SecretCopies], files.Cleaned],
        folder: Path,
        some: Sequence[str],
        copies: SecretCopies,
    ) -> files.Cleaned:
        asked.append(seconds)
        return function(folder, some, copies)

    monkeypatch.setattr(IsolatedCalls, "call", call)
    clock = iter([0.0, 3_600 + 3.9, 3_600 + 4.1])
    monkeypatch.setattr(files, "monotonic", lambda: next(clock))
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then one call was enough, with the time that its bytes take once, and so has the whole of it.
    assert asked == pytest.approx([660 + 4], abs=0.1)
    assert "the time is up" not in log


def test_the_log_names_a_few_files_on_one_line_and_tells_no_secret(root: Path, calls: IsolatedCalls) -> None:
    # Given many files that cannot be read, with a line end or a key in their names.
    for number in range(30):
        _cut(make_gzip)(root / f"{number}\n[CompanyTransfer] {KEY}.gz")
    # When the folder is cleaned.
    log = clean(root, calls)
    # Then the log says how many there are, and names the first of them.
    assert log.count("\n") == 1
    assert "30 files of guest 7" in log
    assert log.count("(it is damaged)") == 20
    assert "\\n[CompanyTransfer]" in log
    assert not COPIES.spelled.shown(log.encode())


def test_a_file_that_is_gone_is_no_failure(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Given the name of a file that is not there any more.
    _ = private_ledger(monkeypatch)
    make_plain(root / ".env")
    # When it is cleaned with another one.
    cleaned = files.clean_files(root, ["gone", "nor/this", ".env"], COPIES)
    # Then only that one is in the answer.
    assert cleaned == files.Cleaned((".env",), ())


@pytest.mark.parametrize("kind", ["gzip", "zstd", "zip", "docx", "database", "database and log"])
def test_no_damage_stops_the_others(root: Path, monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    # Given many files, each with other bytes at random places or with its end cut off.
    _ = private_ledger(monkeypatch)
    source = random.Random(f"damage {kind}")
    make: dict[str, Callable[[Path], None]] = {
        **KINDS,
        "docx": lambda path: make_document(path, TEXT),
        "database and log": lambda path: leave_in_the_log(
            path, "CREATE TABLE notes(body)", ("INSERT INTO notes VALUES (?)", (TEXT,))
        ),
    }
    make[kind](whole := root / "whole")
    suffixes = [suffix for suffix in ("", "-wal") if Path(f"{whole}{suffix}").exists()]
    before: dict[str, list[bytes]] = {}
    for number in range(120):
        before[f"{number}"] = []
        for suffix in suffixes:
            data = bytearray(Path(f"{whole}{suffix}").read_bytes())
            for _ in range(source.choice((1, 1, 2, 8))):
                data[source.randrange(len(data))] = source.randrange(256)
            if source.random() < 0.3:
                del data[source.randrange(4, len(data)) :]
            _ = (root / f"{number}{suffix}").write_bytes(data)
            before[f"{number}"].append(bytes(data))
    # When they are cleaned in one call.
    cleaned = files.clean_files(root, [*before, "whole"], COPIES)
    # Then it answers, the whole one is clean, and each that it names has the bytes that it had.
    assert "whole" in cleaned.replaced
    assert cleaned.left
    for name, _reason in cleaned.left:
        if kind != "database and log":
            assert [(root / f"{name}{suffix}").read_bytes() for suffix in suffixes] == before[name]
    assert [*root.glob(".mirror-*")] == []
