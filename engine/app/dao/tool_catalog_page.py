"""A keyset position in the platform tool catalog, and one page read from it."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import ClassVar
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from app.records.tool import ToolRecord


class ToolCatalogPosition(BaseModel):
    """The ``(category, name, id)`` of the last tool a client saw; ``id`` makes the catalog order total."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, extra="forbid")

    category: str
    name: str
    id: UUID


@dataclass(frozen=True, slots=True)
class ToolCatalogPage:
    """At most ``limit`` tools; ``next_position`` is the last kept tool's position when more follow, else None."""

    items: Sequence[ToolRecord]
    next_position: ToolCatalogPosition | None
