"""Platform-admin responses for agent resource-pressure episodes (tier-upsell evidence)."""

from datetime import datetime
from typing import ClassVar, Final
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.core.json_types import JsonObject
from app.records.agent_resource_pressure_episode import PressureKind, PressureResource
from app.records.organization_plan import OrganizationPlanId

MAX_CURSOR_LENGTH: Final = 512
MAX_TICKET_LENGTH: Final = 128


class ResourcePressureEpisodeCounts(BaseModel):
    """Threshold episodes per resource; OOM kills are counted separately."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)

    memory: int
    cpu: int
    workspace_disk: int
    managed_storage: int


class ResourcePressureTenantSummary(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)

    tenant_id: UUID
    tenant_name: str
    current_tier: OrganizationPlanId
    episode_counts: ResourcePressureEpisodeCounts
    oom_count: int
    pressure_seconds: int = Field(description="Sum of each threshold episode's first-to-last sample span, in seconds.")
    max_peak_ratio: float
    agents_affected: int
    last_seen_at: datetime
    suggested_tier: OrganizationPlanId | None


class ResourcePressureEpisodeOut(BaseModel):
    """Units: bytes for memory, workspace_disk and managed_storage; millicpus for cpu."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)

    id: UUID
    tenant_id: UUID
    tenant_name: str
    agent_id: UUID | None
    agent_name: str
    agent_avatar_url: str | None = None
    tier: OrganizationPlanId
    resource: PressureResource
    kind: PressureKind
    limit_value: int
    peak_value: int
    peak_ratio: float
    threshold_ratio: float
    started_at: datetime
    last_seen_at: datetime
    ended_at: datetime | None
    sample_count: int
    detail: JsonObject


class ResourcePressureEpisodePage(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)

    items: tuple[ResourcePressureEpisodeOut, ...]
    next_cursor: str | None


class ResourcePressureSummaryPage(BaseModel):
    """Cards for one page of organizations, newest activity first, and totals over every organization the filters match."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)

    items: tuple[ResourcePressureTenantSummary, ...]
    next_cursor: str | None = Field(min_length=1, max_length=MAX_CURSOR_LENGTH)
    total_companies: int = Field(ge=0, description="Organizations with episodes under the filters, across all pages.")
    total_upgrades: int = Field(
        ge=0, description="Of those, the organizations whose suggested_tier is set, whichever page their card is on."
    )


class ResourcePressureExportOut(BaseModel):
    """A single-use download ticket for the CSV of the filters it was issued with."""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid", frozen=True)

    ticket: str = Field(min_length=1, max_length=MAX_TICKET_LENGTH)
    expires_in: int = Field(gt=0, description="Seconds the ticket stays redeemable.")
