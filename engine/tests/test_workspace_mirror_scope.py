import os
import stat
from pathlib import Path

import pytest

from app.services.workspace_mirror_scope import (
    MAX_ENTRIES,
    GuestPathError,
    LocalScan,
    ScanReplacedError,
    WalkLimitError,
    case_collisions,
    in_scope,
    is_root_file,
    is_shareable,
    normalize_guest_path,
    scope_storage_prefixes,
    walk_local,
)

ALLOWED = [
    "workspace/a.txt",
    "workspace/r.docx",
    "workspace/sub/dir/notes.md",
    "workspace/Báo cáo tháng 11.docx",
    "memory/MEMORY.md",
    "daily_reports/2026-11-19.md",
    "skills/x/SKILL.md",
    "media/outbound/a.png",
    "media/outbound/nested/b.png",
    "AGENTS.md",
    "HEARTBEAT.md",
    "soul.md",
    "state.json",
]

DENIED = [
    "",
    "openclaw.json",
    ".maraclaw-gateway-key",
    ".maraclaw-mirror-generation",
    "agents/main/agent/x.sqlite",
    "workspace",
    "workspace/",
    "memory",
    "media/outbound",
    "media/outbound/",
    "media/inbound/a.png",
    "media/a.png",
    "SOUL.md",
    "soul.md/x",
    "workspace/a.sqlite",
    "workspace/a.sqlite3",
    "workspace/a.db",
    "workspace/A.DB",
    "workspace/a.sqlite-wal",
    "workspace/a.db-shm",
    "workspace/a-journal",
    "workspace/a.tmp",
    "workspace/a~",
    "workspace/a.swp",
    "workspace/a.part",
    "workspace/.env",
    "workspace/x/.git/config",
    "workspace/.hidden/a.txt",
    "workspace/dir/.DS_Store",
    "workspace/node_modules/a.js",
    "workspace/p/__pycache__/m.pyc",
    "workspace/venv/bin/python",
    "workspace/p/site-packages/m.py",
    "workspace/a\\b",
    "workspace//a",
    "workspace/./a",
    "workspace/../memory/a",
    "/workspace/a",
    " workspace/a",
    "workspace/a ",
    "workspace/a\x00b",
    "workspace/a\nb",
    "workspace/a\x7fb",
    "workspace/a\udcffb",
]


@pytest.mark.parametrize("rel", ALLOWED)
def test_in_scope_allows(rel: str):
    assert in_scope(rel)


@pytest.mark.parametrize("rel", DENIED)
def test_in_scope_denies(rel: str):
    assert not in_scope(rel)


@pytest.mark.parametrize(
    ("rel", "expected"),
    [
        ("workspace/a.docx", True),
        ("workspace/sub/b.md", True),
        ("media/outbound/a.png", True),
        ("memory/MEMORY.md", False),
        ("daily_reports/d.md", False),
        ("skills/x/SKILL.md", False),
        ("soul.md", False),
        ("workspace/.env", False),
        ("workspace/a.sqlite", False),
        ("media/inbound/a.png", False),
        ("openclaw.json", False),
    ],
)
def test_is_shareable(rel: str, expected: bool):
    assert is_shareable(rel) is expected


@pytest.mark.parametrize(
    ("rel", "expected"),
    [
        ("AGENTS.md", True),
        ("soul.md", True),
        ("state.json", True),
        ("workspace/AGENTS.md", False),
        ("openclaw.json", False),
    ],
)
def test_is_root_file(rel: str, expected: bool):
    assert is_root_file(rel) is expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("/home/node/custom-state/workspace/Tavily_Skill_Test_Report.docx", "workspace/Tavily_Skill_Test_Report.docx"),
        ("/home/node/custom-state/.openclaw/workspace/a.txt", "workspace/a.txt"),
        (".openclaw/workspace/a.txt", "workspace/a.txt"),
        ("workspace/a.txt", "workspace/a.txt"),
        ("  workspace/a.txt\n", "workspace/a.txt"),
        ("./workspace/a.txt", "workspace/a.txt"),
        ("/home/node/custom-state/memory/MEMORY.md", "memory/MEMORY.md"),
        ("/home/node/custom-state/soul.md", "soul.md"),
    ],
)
def test_normalize_guest_path_maps_guest_names_to_relative_paths(raw: str, expected: str):
    assert normalize_guest_path(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "/etc/passwd",
        "/home/node/other/workspace/a.txt",
        "/home/node/custom-state",
        "/home/node/custom-state/",
        "/home/node/custom-state//etc/passwd",
        "/home/node/custom-state/../etc/passwd",
        "../x",
        "workspace/../../x",
        "",
        "   ",
        "workspace/a\x00b",
    ],
)
def test_normalize_guest_path_rejects_paths_outside_the_agent_directory(raw: str):
    with pytest.raises(GuestPathError):
        _ = normalize_guest_path(raw)


def test_normalize_guest_path_leaves_scope_to_the_caller():
    assert normalize_guest_path("/home/node/custom-state/openclaw.json") == "openclaw.json"
    assert not in_scope("openclaw.json")


def test_scope_storage_prefixes_are_the_in_scope_trees():
    prefixes = scope_storage_prefixes()

    assert prefixes == ("workspace/", "memory/", "daily_reports/", "skills/", "media/outbound/")
    assert all(in_scope(f"{prefix}a.txt") for prefix in prefixes)


def test_case_collisions_report_every_path_in_a_clash():
    paths = ["workspace/A.txt", "workspace/a.txt", "workspace/b.txt", "workspace/Straße.txt", "workspace/STRASSE.txt"]

    assert case_collisions(paths) == {
        "workspace/A.txt",
        "workspace/a.txt",
        "workspace/Straße.txt",
        "workspace/STRASSE.txt",
    }
    assert case_collisions(["workspace/a.txt", "workspace/a.txt"]) == set()
    assert case_collisions([]) == set()


IN_SCOPE_FILES = [
    "workspace/a.txt",
    "workspace/sub/b.docx",
    "workspace/h1.txt",
    "memory/MEMORY.md",
    "skills/s/SKILL.md",
    "media/outbound/o.png",
    "AGENTS.md",
    "soul.md",
    "state.json",
]
OUT_OF_SCOPE_FILES = [
    "workspace/.env",
    "workspace/node_modules/x.js",
    "workspace/x.sqlite",
    "workspace/sub/.git/config",
    "workspace/.cache/c",
    "media/inbound/i.png",
    "openclaw.json",
    ".maraclaw-gateway-key",
    "agents/main/agent/x.sqlite",
    "memory/.hidden",
]


def _build_agent(tmp_path: Path) -> Path:
    agent = tmp_path / "agent"
    outside = tmp_path / "outside"
    outside.mkdir()
    _ = (outside / "secret.txt").write_text("secret")
    for rel in [*IN_SCOPE_FILES, *OUT_OF_SCOPE_FILES]:
        path = agent / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_text(rel)
    workspace = agent / "workspace"
    (workspace / "dirlink").symlink_to(outside, target_is_directory=True)
    (workspace / "filelink.txt").symlink_to(outside / "secret.txt")
    os.mkfifo(workspace / "pipe")
    os.link(workspace / "h1.txt", workspace / "h2.txt")
    (agent / "daily_reports").symlink_to(outside, target_is_directory=True)
    return agent


def test_walk_local_yields_only_in_scope_regular_files(tmp_path: Path):
    agent = _build_agent(tmp_path)

    found = walk_local(agent, deadline_seconds=30)

    assert [file.rel for file in found] == sorted([*IN_SCOPE_FILES, "workspace/h2.txt"])


def test_walk_local_reports_the_stat_of_each_file(tmp_path: Path):
    agent = _build_agent(tmp_path)

    by_rel = {file.rel: file for file in walk_local(agent, deadline_seconds=30)}

    info = (agent / "workspace" / "a.txt").stat()
    plain = by_rel["workspace/a.txt"]
    assert (plain.ino, plain.size, plain.mtime_ns, plain.ctime_ns, plain.nlink) == (
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
        1,
    )
    first, second = by_rel["workspace/h1.txt"], by_rel["workspace/h2.txt"]
    assert (first.nlink, second.nlink) == (2, 2)
    assert first.ino == second.ino


def test_walk_local_agrees_with_the_scope_predicate(tmp_path: Path):
    agent = _build_agent(tmp_path)
    expected: set[str] = set()
    for directory, _dirs, names in os.walk(agent, followlinks=False):
        for name in names:
            path = Path(directory) / name
            rel = path.relative_to(agent).as_posix()
            if stat.S_ISREG(path.lstat().st_mode) and in_scope(rel):
                expected.add(rel)

    assert {file.rel for file in walk_local(agent, deadline_seconds=30)} == expected


def test_walk_local_raises_for_a_missing_agent_directory(tmp_path: Path):
    with pytest.raises(FileNotFoundError):
        _ = walk_local(tmp_path / "missing", deadline_seconds=30)


def test_walk_local_refuses_a_symlinked_agent_directory(tmp_path: Path):
    agent = _build_agent(tmp_path)
    link = tmp_path / "link"
    link.symlink_to(agent, target_is_directory=True)

    with pytest.raises(OSError):
        _ = walk_local(link, deadline_seconds=30)


def _small_agent(tmp_path: Path) -> Path:
    agent = tmp_path / "agent"
    (agent / "workspace").mkdir(parents=True)
    _ = (agent / "workspace" / "a.txt").write_text("a")
    _ = (agent / "workspace" / "b.txt").write_text("b")
    return agent


def test_walk_local_counts_every_entry_it_examines(tmp_path: Path):
    agent = _small_agent(tmp_path)

    assert [file.rel for file in walk_local(agent, deadline_seconds=30, max_entries=3)] == [
        "workspace/a.txt",
        "workspace/b.txt",
    ]
    with pytest.raises(WalkLimitError):
        _ = walk_local(agent, deadline_seconds=30, max_entries=2)


def test_walk_local_bounds_entries_that_are_not_mirrored(tmp_path: Path):
    agent = tmp_path / "agent"
    (agent / "workspace").mkdir(parents=True)
    for index in range(30):
        _ = (agent / "workspace" / f".junk{index}").write_text("x")

    with pytest.raises(WalkLimitError):
        _ = walk_local(agent, deadline_seconds=30, max_entries=10)


def test_walk_local_stops_when_the_deadline_has_passed(tmp_path: Path):
    agent = _small_agent(tmp_path)

    with pytest.raises(WalkLimitError):
        _ = walk_local(agent, deadline_seconds=0)


def test_walk_local_refuses_trees_nested_beyond_its_depth_bound(tmp_path: Path):
    shallow = tmp_path / "shallow"
    (shallow / "workspace" / "/".join(["d"] * 10)).mkdir(parents=True)
    deep = tmp_path / "deep"
    (deep / "workspace" / "/".join(["d"] * 70)).mkdir(parents=True)

    assert walk_local(shallow, deadline_seconds=30) == []
    with pytest.raises(WalkLimitError):
        _ = walk_local(deep, deadline_seconds=30)


def _open_fds() -> int:
    """The file descriptors this process holds, the listing's own included: only differences mean anything."""
    return len(list(Path("/dev/fd").iterdir()))


def _flat_agent(tmp_path: Path, count: int) -> Path:
    agent = tmp_path / "agent"
    (agent / "workspace").mkdir(parents=True)
    for number in range(count):
        _ = (agent / "workspace" / f"f{number:05d}.txt").write_bytes(b"x")
    return agent


def _pauses(scan: LocalScan, *, max_entries: int) -> list[int]:
    """How many files the scan holds at each pause, until it reaches the end of the tree."""
    found: list[int] = []
    for _ in range(100):
        if scan.advance(deadline_seconds=30, max_entries=max_entries):
            return found
        found.append(len(scan.result()))
    raise AssertionError("the scan never reached the end of the tree")


def test_a_scan_goes_on_inside_one_oversized_directory(tmp_path: Path):
    scan = LocalScan(_flat_agent(tmp_path, 25))

    # The agent directory's own entry counts too, so the pauses hold nine files, then nineteen.
    assert _pauses(scan, max_entries=10) == [9, 19]
    assert [file.rel for file in scan.result()] == [f"workspace/f{number:05d}.txt" for number in range(25)]
    assert (scan.passes, scan.open_directories) == (3, 0)


def test_a_flat_tree_over_the_pass_bound_is_listed_in_two_passes_without_lifting_the_bound(tmp_path: Path):
    agent = _flat_agent(tmp_path, MAX_ENTRIES + 500)
    scan = LocalScan(agent)

    assert not scan.advance(deadline_seconds=60)
    # The agent directory's own entry counts too.
    assert len(scan.result()) == MAX_ENTRIES - 1
    assert scan.advance(deadline_seconds=60)
    assert len(scan.result()) == MAX_ENTRIES + 500
    with pytest.raises(WalkLimitError):
        _ = walk_local(agent, deadline_seconds=60)


def test_a_spent_deadline_still_moves_the_scan_on(tmp_path: Path):
    scan = LocalScan(_flat_agent(tmp_path, 6))

    for _ in range(20):
        if scan.advance(deadline_seconds=0):
            break

    assert (len(scan.result()), scan.open_directories) == (6, 0)
    assert 1 < scan.passes <= 10


@pytest.mark.parametrize("replacement", ["a new directory", "a symlink", "nothing"])
def test_a_scan_does_not_go_on_in_a_directory_that_was_replaced_or_removed(tmp_path: Path, replacement: str):
    agent = _flat_agent(tmp_path, 30)
    outside = tmp_path / "outside"
    outside.mkdir()
    _ = (outside / "secret.txt").write_text("secret")
    before = _open_fds()
    scan = LocalScan(agent)
    assert not scan.advance(deadline_seconds=30, max_entries=10)
    assert scan.open_directories == 2
    (agent / "workspace").rename(agent / "workspace.old")
    if replacement == "a symlink":
        (agent / "workspace").symlink_to(outside, target_is_directory=True)
    elif replacement == "a new directory":
        (agent / "workspace").mkdir()

    with pytest.raises(ScanReplacedError):
        _ = scan.advance(deadline_seconds=30, max_entries=10)

    assert (scan.open_directories, _open_fds()) == (0, before)


def test_a_tree_nested_beyond_the_depth_bound_is_unsafe_and_not_resumable(tmp_path: Path):
    deep = tmp_path / "deep"
    (deep / "workspace" / "/".join(["d"] * 70)).mkdir(parents=True)
    before = _open_fds()
    scan = LocalScan(deep)

    with pytest.raises(WalkLimitError):
        _ = scan.advance(deadline_seconds=30)

    assert (scan.open_directories, _open_fds()) == (0, before)


def test_closing_a_paused_scan_releases_every_directory_and_may_be_repeated(tmp_path: Path):
    agent = _flat_agent(tmp_path, 25)
    before = _open_fds()
    scan = LocalScan(agent)
    assert not scan.advance(deadline_seconds=30, max_entries=10)
    assert _open_fds() > before

    scan.close()
    scan.close()

    assert (scan.open_directories, _open_fds()) == (0, before)


def _directories_agent(tmp_path: Path, *, directories: int = 3, files: int = 8) -> Path:
    """An agent whose `workspace/` holds `directories` directories of `files` plain files each."""
    agent = tmp_path / "agent"
    for number in range(directories):
        (agent / "workspace" / f"d{number}").mkdir(parents=True)
        for index in range(files):
            _ = (agent / "workspace" / f"d{number}" / f"f{index}").write_bytes(b"x")
    return agent


def _read_directory(scan: LocalScan, agent: Path, *, files: int) -> Path:
    """The one directory below `workspace/` whose files a paused scan holds in full."""
    held = [file.rel for file in scan.result()]
    whole = [
        directory
        for directory in sorted((agent / "workspace").iterdir())
        if sum(rel.startswith(f"workspace/{directory.name}/") for rel in held) == files
    ]
    assert len(whole) == 1
    return whole[0]


@pytest.mark.parametrize("replacement", ["a new directory", "a symlink", "nothing"])
def test_a_scan_does_not_complete_over_a_directory_it_read_that_was_replaced_meanwhile(
    tmp_path: Path, replacement: str
):
    agent = _directories_agent(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    _ = (outside / "secret.txt").write_text("secret")
    before = _open_fds()
    scan = LocalScan(agent)
    assert not scan.advance(deadline_seconds=30, max_entries=15)
    read = _read_directory(scan, agent, files=8)
    read.rename(agent / "away")
    if replacement == "a symlink":
        read.symlink_to(outside, target_is_directory=True)
    elif replacement == "a new directory":
        read.mkdir()
        _ = (read / "NEW.txt").write_text("new")

    with pytest.raises(ScanReplacedError):
        _ = scan.advance(deadline_seconds=30, max_entries=100)

    assert (scan.open_directories, _open_fds()) == (0, before)


@pytest.mark.parametrize("replaced", ["a read directory with one below it", "the one below it"])
def test_a_scan_does_not_complete_over_a_replaced_directory_of_a_nested_tree(tmp_path: Path, replaced: str):
    agent = tmp_path / "agent"
    for number in range(3):
        base = agent / "workspace" / f"d{number}"
        (base / "inner").mkdir(parents=True)
        for index in range(4):
            _ = (base / f"f{index}").write_bytes(b"x")
            _ = (base / "inner" / f"g{index}").write_bytes(b"x")
    before = _open_fds()
    scan = LocalScan(agent)
    assert not scan.advance(deadline_seconds=30, max_entries=15)
    read = _read_directory(scan, agent, files=8)
    target = read if replaced == "a read directory with one below it" else read / "inner"
    target.rename(agent / "away")
    target.mkdir()

    with pytest.raises(ScanReplacedError):
        _ = scan.advance(deadline_seconds=30, max_entries=100)

    assert (scan.open_directories, _open_fds()) == (0, before)


def test_a_scan_goes_on_when_only_the_files_of_a_directory_it_read_changed(tmp_path: Path):
    agent = _directories_agent(tmp_path)
    scan = LocalScan(agent)
    assert not scan.advance(deadline_seconds=30, max_entries=15)
    read = _read_directory(scan, agent, files=8)
    (read / "f0").unlink()
    _ = (read / "added").write_bytes(b"x")

    assert scan.advance(deadline_seconds=30, max_entries=100)

    held = {file.rel for file in scan.result()}
    assert scan.open_directories == 0
    for other in (directory for directory in (agent / "workspace").iterdir() if directory != read):
        assert {f"workspace/{other.name}/f{index}" for index in range(8)} <= held


def _counting_opens(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Count every `os.open` from now on, passing each to the real call; the list holds the one number."""
    real, calls = os.open, [0]

    def counting(path: str | Path, flags: int, mode: int = 0o777, *, dir_fd: int | None = None) -> int:
        calls[0] += 1
        return real(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", counting)
    return calls


@pytest.mark.parametrize(
    ("deadline_seconds", "max_entries", "allowed"), [(30, 10, 10), (0, 1000, 1)], ids=["entry bound", "spent deadline"]
)
def test_opening_empty_directories_counts_toward_what_one_pass_may_do(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deadline_seconds: float, max_entries: int, allowed: int
):
    agent = tmp_path / "agent"
    for number in range(40):
        (agent / "workspace" / f"e{number:02d}").mkdir(parents=True)
    opens = _counting_opens(monkeypatch)
    scan = LocalScan(agent)

    for _ in range(500):
        before = opens[0]
        done = scan.advance(deadline_seconds=deadline_seconds, max_entries=max_entries)
        # Beside the directories a pass may open, it opens the agent directory itself once to check the others.
        assert opens[0] - before <= allowed + 1
        if done:
            break
    else:
        raise AssertionError("the scan never reached the end of the tree")

    assert scan.open_directories == 0


def test_a_stable_tree_past_a_hundred_thousand_entries_completes_in_bounded_passes_by_default(tmp_path: Path):
    files = 5 * MAX_ENTRIES + 500
    workspace = tmp_path / "agent" / "workspace"
    workspace.mkdir(parents=True)
    for number in range(files):
        os.close(os.open(workspace / f"f{number:06d}.txt", os.O_CREAT | os.O_WRONLY))
    scan = LocalScan(tmp_path / "agent")

    held: list[int] = []
    while not scan.advance(deadline_seconds=120):
        held.append(len(scan.result()))

    # Every pass takes its bound's worth of entries, the agent directory's own among them, and no more.
    assert held == [MAX_ENTRIES * passes - 1 for passes in range(1, 6)]
    assert (len(scan.result()), scan.passes, scan.open_directories) == (files, 6, 0)


def test_a_scan_paused_while_it_verifies_does_not_complete_over_a_directory_replaced_meanwhile(tmp_path: Path):
    agent = _directories_agent(tmp_path)
    before = _open_fds()
    scan = LocalScan(agent)
    assert not scan.advance(deadline_seconds=30, max_entries=15)
    # The tree has 28 entries: this pass lists the other 13, and its last unit opens `workspace` to verify below it.
    assert not scan.advance(deadline_seconds=30, max_entries=14)
    assert scan.open_directories == 2
    (agent / "workspace").rename(agent / "away")
    (agent / "workspace").mkdir()

    with pytest.raises(ScanReplacedError):
        _ = scan.advance(deadline_seconds=30, max_entries=100)

    assert (scan.open_directories, _open_fds()) == (0, before)


@pytest.mark.parametrize("replacement", ["a new directory", "nothing"])
def test_a_scan_does_not_complete_over_an_agent_directory_replaced_while_it_read_the_last_of_the_tree(
    tmp_path: Path, replacement: str
):
    agent = _directories_agent(tmp_path, directories=1)
    met: list[str] = []

    def include(rel: str) -> bool:
        met.append(rel)
        if len(met) == 8:
            agent.rename(tmp_path / "away")
            if replacement == "a new directory":
                # The tree below is the very one that was read; only the agent directory itself is another.
                agent.mkdir()
                (tmp_path / "away" / "workspace").rename(agent / "workspace")
        return in_scope(rel)

    before = _open_fds()
    scan = LocalScan(agent, include=include)
    assert not scan.advance(deadline_seconds=30, max_entries=5)

    with pytest.raises(ScanReplacedError):
        _ = scan.advance(deadline_seconds=30, max_entries=100)

    assert (len(met), scan.open_directories, _open_fds()) == (8, 0, before)
