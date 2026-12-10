"""The convergence copies OpenClaw leaves in a guest's state directory are removed, and nothing else is."""

import errno
import os
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import pytest

from app.services import openclaw_convergence as convergence
from app.services.openclaw_convergence import remove_convergence_copies

TAIL = "pre-2026.12.6-release-d2bdde99bd3e-2026-12-08T20-56-39.852Z.convergence"
CONFIG_COPY = f"openclaw.json.{TAIL}"
STATE_COPY = f"state/openclaw.sqlite.{TAIL}"
AGENT_COPY = f"agents/main/agent/openclaw-agent.sqlite.{TAIL}"


def plant(root: Path, relative: str, size: int = 1) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_bytes(b"x" * size)
    return path


def plant_copies(root: Path) -> list[Path]:
    """The three copies OpenClaw 2026.12.6 wrote on its first start, of 10, 200 and 3000 bytes."""
    return [plant(root, CONFIG_COPY, 10), plant(root, STATE_COPY, 200), plant(root, AGENT_COPY, 3000)]


@pytest.fixture
def log(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[str]]:
    lines: dict[str, list[str]] = {"info": [], "warning": []}

    def recorder(level: str):
        def write(message: str, *args: object) -> None:
            lines[level].append(message.format(*args))

        return write

    monkeypatch.setattr(convergence, "logger", SimpleNamespace(info=recorder("info"), warning=recorder("warning")))
    return lines


def test_the_three_kinds_of_copies_are_removed_and_everything_else_stays(tmp_path: Path, log: dict[str, list[str]]):
    guest = tmp_path / "agent-1"
    guest.mkdir()
    copies = plant_copies(guest)
    kept = [
        plant(guest, name)
        for name in (
            "openclaw.json",
            "openclaw.json.bak",
            "openclaw.json.last-good",
            "state/openclaw.sqlite",
            "state/openclaw.sqlite.seal",
            "state/openclaw.sqlite.pre-startup-migration-1.bak",
            f"state/other.sqlite.{TAIL}",
            f"state/openclaw.sqlite.{TAIL}.keep",
            "agents/main/agent/openclaw-agent.sqlite",
            "agents/main/agent/openclaw-agent.sqlite.seal",
            f"workspace/openclaw.json.{TAIL}",
            f"workspace/state/openclaw.sqlite.{TAIL}",
        )
    ]

    remove_convergence_copies(guest)

    assert [copy for copy in copies if copy.exists()] == []
    assert [path for path in kept if not path.exists()] == []


def test_a_directory_and_a_symlink_that_match_a_pattern_are_left_alone(tmp_path: Path, log: dict[str, list[str]]):
    guest = tmp_path / "agent-1"
    guest.mkdir()
    outside = tmp_path / "outside.txt"
    _ = outside.write_text("outside")
    directory = guest / "state/openclaw.sqlite.pre-directory.convergence"
    directory.mkdir(parents=True)
    _ = (directory / "inner.txt").write_text("inner")
    link = guest / "agents/main/agent/openclaw-agent.sqlite.pre-link.convergence"
    link.parent.mkdir(parents=True)
    link.symlink_to(outside)
    dangling = guest / "openclaw.json.pre-dangling.convergence"
    dangling.symlink_to(tmp_path / "missing")
    copy = plant(guest, STATE_COPY)

    remove_convergence_copies(guest)

    assert not copy.exists()
    assert (directory / "inner.txt").read_text() == "inner"
    assert link.is_symlink()
    assert dangling.is_symlink()
    assert outside.read_text() == "outside"


@pytest.mark.parametrize("link", ["state", "agents", "agents/main/agent"])
def test_a_symlinked_directory_is_not_followed(tmp_path: Path, log: dict[str, list[str]], link: str):
    # Given a guest that replaced one of the directories OpenClaw writes into by a link to a directory holding copies.
    elsewhere = tmp_path / "elsewhere"
    outside = plant_copies(elsewhere)
    guest = tmp_path / "agent-1"
    (guest / PurePosixPath(link).parent).mkdir(parents=True)
    (guest / link).symlink_to(elsewhere / link, target_is_directory=True)
    own = plant(guest, CONFIG_COPY)

    remove_convergence_copies(guest)

    assert not own.exists()
    assert [copy for copy in outside if not copy.exists()] == []
    assert len(log["warning"]) == 1


def test_a_fresh_agent_without_state_or_agents_directories_is_left_alone(tmp_path: Path, log: dict[str, list[str]]):
    guest = tmp_path / "agent-1"
    guest.mkdir()
    config = plant(guest, "openclaw.json")

    remove_convergence_copies(guest)
    remove_convergence_copies(tmp_path / "gone")

    assert config.exists()
    assert log == {"info": [], "warning": []}


def test_a_copy_that_cannot_be_removed_does_not_stop_the_other_patterns(
    tmp_path: Path, log: dict[str, list[str]], monkeypatch: pytest.MonkeyPatch
):
    # Given a state database copy the unlink of which is refused, between the config copy and the agent database copy.
    guest = tmp_path / "agent-1"
    guest.mkdir()
    config, state, agent = plant_copies(guest)
    unlink = os.unlink

    def refuse(path: str, *, dir_fd: int | None = None) -> None:
        if path.startswith("openclaw.sqlite.pre-"):
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES))
        unlink(path, dir_fd=dir_fd)

    monkeypatch.setattr(os, "unlink", refuse)

    remove_convergence_copies(guest)

    assert (config.exists(), state.exists(), agent.exists()) == (False, True, False)
    assert [line for line in log["warning"] if "PermissionError" in line] == log["warning"]
    assert len(log["warning"]) == 1


def test_the_one_info_line_carries_the_file_count_and_the_byte_total(tmp_path: Path, log: dict[str, list[str]]):
    guest = tmp_path / "agent-1"
    guest.mkdir()
    _ = plant_copies(guest)

    remove_convergence_copies(guest)

    assert len(log["info"]) == 1
    words = log["info"][0].replace("(", " ").replace(")", " ").split()
    assert {"3", "3210", guest.name} <= set(words)
