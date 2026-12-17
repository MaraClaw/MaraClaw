"""A deleted agent's frozen task history, read back as the bytes of `task_history.json`.

The history is stored as numbered pieces (`agent_deletion_history`). A writer or a checker holds one page of them at a
time: `frozen_history` pulls pages through a blocking `FetchPieces`, proves they are the history the job froze, and
yields each piece's bytes in order. Contract: docs/guest-containers.md (Durable Deletion Cleanup).
"""

from collections.abc import Callable, Iterator, Sequence
from typing import Final

from app.records.agent_deletion_cleanup import AgentDeletionCleanupRecord, HistoryPiece

# Pieces one read returns at most; with the bound on a piece (`PIECE_BYTES`) it bounds the bytes a page holds.
PAGE_PIECES: Final = 64

type FetchPieces = Callable[[int], Sequence[HistoryPiece]]
"""Up to `PAGE_PIECES` pieces numbered after the given `seq`, in order; none once the history has ended. Blocking."""


class HistoryIncompleteError(OSError):
    """The stored pieces are not the history the job froze: one is missing or repeated, or the totals differ."""


def frozen_history(
    job: AgentDeletionCleanupRecord, fetch: FetchPieces, on_page: Callable[[int], None] | None = None
) -> Iterator[bytes]:
    """The bytes of each piece of the job's history in order; raise `HistoryIncompleteError` unless it is whole.

    Pieces must run 1, 2, 3 and so on, and end at exactly the count and byte total the job froze, which is only
    known at the end: a reader that stops early has not proved anything. `on_page` is told how many bytes were
    yielded so far each time a page has been consumed, before the next one is fetched.
    """
    seq = size = 0
    while page := fetch(seq):
        for piece in page:
            seq += 1
            if piece.seq != seq or seq > job.history_pieces:
                raise HistoryIncompleteError(f"Frozen task history of {job.agent_id} breaks at piece {piece.seq}")
            size += len(piece.body)
            yield piece.body
        if on_page is not None:
            on_page(size)
    if (seq, size) != (job.history_pieces, job.history_bytes):
        raise HistoryIncompleteError(
            f"Frozen task history of {job.agent_id} holds {seq} pieces and {size} bytes, "
            f"not {job.history_pieces} and {job.history_bytes}"
        )
