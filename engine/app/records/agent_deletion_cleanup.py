from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from app.core.json_types import int_from_row, str_from_row, uuid_from_row, uuid_from_row_opt
from app.records.agent import AgentRecord


@dataclass(frozen=True, slots=True)
class HistoryPiece:
    """One bounded piece of a frozen task history: the file is the pieces' bodies joined in `seq` order."""

    seq: int
    body: bytes

    @classmethod
    def from_row(cls, row: Mapping[str, object]) -> HistoryPiece:
        body = row["body"]
        if isinstance(body, memoryview):
            body = body.tobytes()
        elif isinstance(body, bytearray):
            body = bytes(body)
        if not isinstance(body, bytes):
            raise TypeError(f"A history piece is bytes, not {type(body).__name__}")
        return cls(seq=int_from_row(row["seq"]), body=body)


@dataclass(frozen=True, slots=True)
class AgentDeletionCleanupRecord:
    """A deletion's cleanup job: where its workspace goes and how big its frozen history is, never the history."""

    agent_id: UUID
    name: str
    creator_id: UUID
    tenant_id: UUID | None
    container_id: str | None
    workspace_path: Path
    archive_path: Path
    history_pieces: int
    history_bytes: int

    def runtime_agent(self) -> AgentRecord:
        return AgentRecord(
            id=self.agent_id,
            name=self.name,
            creator_id=self.creator_id,
            tenant_id=self.tenant_id,
            container_id=self.container_id,
        )

    @classmethod
    def from_row(cls, row: Mapping[str, object]) -> AgentDeletionCleanupRecord:
        return cls(
            agent_id=uuid_from_row(row["agent_id"]),
            name=str_from_row(row["name"]),
            creator_id=uuid_from_row(row["creator_id"]),
            tenant_id=uuid_from_row_opt(row["tenant_id"]),
            container_id=str_from_row(row.get("container_id")) or None,
            workspace_path=Path(str_from_row(row["workspace_path"])),
            archive_path=Path(str_from_row(row["archive_path"])),
            history_pieces=int_from_row(row["history_pieces"]),
            history_bytes=int_from_row(row["history_bytes"]),
        )
