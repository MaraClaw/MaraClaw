"""Stream a company's invitation history as CSV, read in short seek batches."""

import csv
import io
from collections.abc import AsyncGenerator, Iterable, Sequence
from uuid import UUID

from app.dao.invitation_code_dao import InvitationPagePosition, invitation_code_dao
from app.records.invitation import InvitationCodeRecord

EXPORT_BATCH_SIZE = 500

_HEADER = ["Code", "Max Uses", "Used Count", "Active", "Created At"]


def _row(code: InvitationCodeRecord) -> list[object]:
    return [
        code.code,
        code.max_uses,
        code.used_count,
        "Yes" if code.is_active else "No",
        code.created_at.strftime("%Y-%m-%d %H:%M:%S") if code.created_at else "",
    ]


def _csv_text(rows: Iterable[Sequence[object]]) -> str:
    output = io.StringIO()
    csv.writer(output).writerows(rows)
    return output.getvalue()


async def invitation_csv_chunks(tenant_id: UUID, through: InvitationPagePosition | None) -> AsyncGenerator[str]:
    """Yield the header with the first batch of rows, then one chunk per batch, oldest first.

    ``through`` is the newest position when the export began (None for a company without codes): later rows are not
    part of it. Every batch is one DAO read on its own short checkout, released before its chunk is yielded, so a
    slow or vanished client never holds a pool connection or a transaction, and a disconnect stops the reads.
    """
    if through is None:
        yield _csv_text([_HEADER])
        return
    rows: list[Sequence[object]] = [_HEADER]
    after: InvitationPagePosition | None = None
    while True:
        page = await invitation_code_dao.list_export_batch(
            tenant_id, through=through, after=after, limit=EXPORT_BATCH_SIZE
        )
        rows.extend(_row(code) for code in page.items)
        yield _csv_text(rows)
        if page.next_position is None:
            return
        after = page.next_position
        rows = []
