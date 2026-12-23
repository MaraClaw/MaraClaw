"""Kanban board HTTP boundaries: the name a board is created or renamed with, a board and the status read."""

from datetime import datetime
from typing import ClassVar
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.core.domain.boards import MAX_BOARD_NAME_LENGTH, BoardAccess


class BoardCreate(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=MAX_BOARD_NAME_LENGTH)

    @field_validator("name", mode="before")
    @classmethod
    def trim_name(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value


class BoardRename(BoardCreate):
    """The whole body of a rename is the new name, trimmed like a create's."""


class BoardOut(BaseModel):
    """One board and what the caller may do on it. ``key`` and a ticket's number make the ticket's name, ROAD-12."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)

    id: UUID
    name: str
    key: str
    version: int
    created_at: datetime
    role: BoardAccess


class BoardsStatusOut(BaseModel):
    """The organization's board numbers beside the boards the caller reaches; ``enabled`` is the platform admin's switch."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)

    enabled: bool
    limit: int = Field(description="Boards the organization's tier allows.")
    used: int = Field(description="Boards the organization holds, whether or not the caller reaches them.")
    items: list[BoardOut]
