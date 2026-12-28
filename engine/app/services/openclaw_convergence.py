"""OpenClaw's convergence copies, which the engine removes once a guest has passed readiness."""

from pathlib import Path
from typing import Final

from app.core.logging import logger
from app.services.storage_runtime.channel_files import delete_matching_guest_files

# OpenClaw 2026.12.6, 2026.12.7 and 2026.12.8 copy each database they have to converge (2026.12.6 also openclaw.json) to
# `<path>.pre-<build id>.convergence` on a start that converges it: a build's first start on a state, and for 2026.12.6
# also a restart on a state it wrote itself. The copies are the restore preimage of that startup attempt only, and they
# still hold everything their database held, auth profiles included.
# 2026.12.7 and 2026.12.8 copy `openclaw.json` too, but only when a startup config migration is planned (read from
# their packages, not run), so the `openclaw.json` pattern below stays.
CONVERGENCE_COPIES_OF_DATABASES: Final = (
    "state/openclaw.sqlite.pre-*.convergence",
    "agents/main/agent/openclaw-agent.sqlite.pre-*.convergence",
)
CONVERGENCE_COPIES: Final = ("openclaw.json.pre-*.convergence", *CONVERGENCE_COPIES_OF_DATABASES)


def remove_convergence_copies(agent_dir: Path) -> None:
    """Delete the convergence copies from a running guest's state directory; blocking, best effort.

    Every entry is removed through directory descriptors that never follow a symlink, and only when it is a regular
    file. A failed cleanup is logged and never raised, so it cannot fail a start that succeeded.
    """
    count = 0
    size = 0
    for pattern in CONVERGENCE_COPIES:
        directory, _, name = pattern.rpartition("/")
        try:
            removed = delete_matching_guest_files(agent_dir, directory, name)
        except FileNotFoundError:
            continue
        except OSError as exc:
            logger.warning("OpenClaw convergence cleanup failed for agent {}: {}", agent_dir.name, type(exc).__name__)
            continue
        count += len(removed)
        size += sum(file_size for _, file_size in removed)
    if count:
        logger.info("Removed {} OpenClaw convergence copies ({} bytes) from agent {}", count, size, agent_dir.name)
