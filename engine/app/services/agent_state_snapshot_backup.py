"""One state backup: the scratch directory it writes into, the bytes it may write and the one-off container that takes it.

The scratch path is chosen before the directory exists (`agent_state_snapshot.scratch_dir`), so the pass that owns it can
register its removal first and a pass cancelled while the directory is created still removes it.

What the container writes cannot be sized beforehand, so it is capped: the container gets a `fsize` limit (the most any
one file of it may hold), and the room held on the host disk for the backup is the same number. The archive is the one
file it creates on the guest data volume; its progress output goes to the container's own `/tmp`, where the limit bounds it
too, and never to the volume the room is held on. The limit also covers the one file the container writes in place: the
state mount is read-write, and a backup of a stopped guest records itself in `state/openclaw.sqlite`. A write that ends
past the limit fails even where it only overwrites, so that database sets a floor under the limit.
"""

from dataclasses import dataclass
from pathlib import Path
from shutil import rmtree
from typing import Final

from pywhales import DockerClient

from app.config import get_settings
from app.records.agent import AgentRecord
from app.services.agent_state_snapshot import (
    ARCHIVE_NAME,
    CONTAINER_TMP,
    GUEST_STATE_DIR,
    STATE_DB,
    archived_files,
    create_scratch,
    run_one_off,
)

CREATE_ROLE: Final = "create"
# Beyond the files' own bytes: the tar headers the file count does not cover, files the guest writes while the backup
# runs, and the manifest; beyond the bookkeeping database's, the row it receives and the journal that row needs. A
# backup that outgrows its cap fails and is retried with a cap measured again.
BACKUP_SLACK_BYTES: Final = 16 * 1024**2
_BACKUP_SCRIPT: Final = (
    "exec timeout -s KILL 120 openclaw backup create --no-include-workspace --verify --json "
    f"--output /out/{ARCHIVE_NAME} 2>{CONTAINER_TMP}/backup.log"
)
_GUEST_ENVS: Final = {
    "HOME": "/home/node",
    "OPENCLAW_HOME": "/home/node",
    "OPENCLAW_STATE_DIR": GUEST_STATE_DIR,
    "OPENCLAW_CONFIG_PATH": f"{GUEST_STATE_DIR}/openclaw.json",
    "TMPDIR": CONTAINER_TMP,
}


@dataclass(frozen=True, slots=True)
class BackupBudget:
    """The most one file of a backup may hold, in bytes: the container's file size limit and the room held for it."""

    file_bytes: int

    @property
    def ulimit(self) -> str:
        """The Docker `--ulimit` that stops the container writing a larger file (soft and hard limit alike)."""
        return f"fsize={self.file_bytes}:{self.file_bytes}"


def backup_budget(agent_dir: Path) -> BackupBudget | None:
    """The cap of a backup of `agent_dir`, measured from the files the archive can pack; None with the headroom check off.

    Blocking, and walked within the bound the digest shares (`WalkLimitError` past it). The archive the container creates
    gets the files' bytes, 1/32 for gzip that does not shrink them and tar headers, and `BACKUP_SLACK_BYTES`, never more than
    one byte over the archive size limit: an archive that big is still told apart from one at the limit. The container
    also writes into `state/openclaw.sqlite` in place, and a file limit under that database's size stops it even where it
    overwrites, so a live database (one of the walked files) sets a floor of its size and `BACKUP_SLACK_BYTES`. That floor
    can pass the archive limit; an archive past the limit is still rejected by the checks, not by this budget.
    """
    settings = get_settings()
    if not settings.HOST_DISK_HEADROOM_BYTES:
        return None
    files = archived_files(agent_dir)
    packed = sum(file.size for file in files)
    estimate = packed + packed // 32 + len(files) * 1024 + BACKUP_SLACK_BYTES
    file_bytes = min(estimate, settings.AGENT_STATE_SNAPSHOT_MAX_BYTES + 1)
    database = next((file.size for file in files if file.rel == STATE_DB), None)
    if database is not None:
        file_bytes = max(file_bytes, database + BACKUP_SLACK_BYTES)
    return BackupBudget(file_bytes)


def new_out_dir(work: Path) -> Path:
    """Create the private scratch directory `work` and its `out` directory, which receives the archive."""
    out = create_scratch(work) / "out"
    try:
        out.mkdir()
    except OSError:
        rmtree(work, ignore_errors=True)
        raise
    return out


def run_backup(
    client: DockerClient, agent: AgentRecord, agent_dir: Path, out: Path, budget: BackupBudget | None
) -> str:
    """The backup command's stdout; `agent_dir` is mounted read-write and `out` receives the archive, within `budget`."""
    return run_one_off(
        client,
        agent.openclaw_image_id or get_settings().MARACLAW_OPENCLAW_IMAGE,
        _BACKUP_SCRIPT,
        name=f"maraclaw-state-snapshot-{agent.id}",
        role=CREATE_ROLE,
        agent_id=agent.id,
        mounts={agent_dir: GUEST_STATE_DIR, out: "/out"},
        envs=_GUEST_ENVS,
        ulimits=[] if budget is None else [budget.ulimit],
    )
