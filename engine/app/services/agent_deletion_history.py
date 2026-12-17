"""A deleted agent's frozen task history, read back as the bytes of `task_history.json`.

The history is stored as numbered pieces (`agent_deletion_history`). A writer or a checker holds one page of them at a
time: `frozen_history` pulls pages through a blocking `FetchPieces`, proves they are the history the job froze, and
yields each piece's bytes in order. Contract: docs/guest-containers.md (Durable Deletion Cleanup).
"""

from collections.abc import Callable, Sequence
from typing import Final

from app.records.agent_deletion_cleanup import HistoryPiece

# Pieces one read returns at most; with the bound on a piece (`PIECE_BYTES`) it bounds the bytes a page holds.
PAGE_PIECES: Final = 64

type FetchPieces = Callable[[int], Sequence[HistoryPiece]]
"""Up to `PAGE_PIECES` pieces numbered after the given `seq`, in order; none once the history has ended. Blocking."""


class HistoryIncompleteError(OSError):
    """The stored pieces are not the history the job froze: one is missing or repeated, or the totals differ."""
