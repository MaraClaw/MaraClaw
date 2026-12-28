"""What the engine takes out of the files that a guest left in its folder, and what it leaves as it was."""

from pathlib import Path
from typing import Final

import pytest

from app.services import guest_secret_files as files
from app.services.guest_secret_copies import SecretCopies
from host_disk_fakes import private_ledger
from secret_copy_fakes import make_key

KEY: Final = make_key()
SHORT: Final = "hunter2"
COPIES: Final = SecretCopies([KEY, SHORT])
TEXT: Final = f"PORT=1\nAPI_KEY={KEY}\nDB_PASSWORD={SHORT}\nNEXT=2\n"


@pytest.fixture
def root(tmp_path: Path) -> Path:
    folder = tmp_path / "guest"
    folder.mkdir()
    return folder


def make_plain(path: Path) -> None:
    _ = path.write_text(TEXT, encoding="utf-8")


def test_a_file_that_is_gone_is_no_failure(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Given the name of a file that is not there any more.
    _ = private_ledger(monkeypatch)
    make_plain(root / ".env")
    # When it is cleaned with another one.
    cleaned = files.clean_files(root, ["gone", "nor/this", ".env"], COPIES)
    # Then only that one is in the answer.
    assert cleaned == files.Cleaned((".env",), ())
