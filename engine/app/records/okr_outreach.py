"""Manual OKR outreach: the accepted run, its typed targets and the effects a worker has already confirmed."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum
from typing import cast
from uuid import UUID

from pydantic import TypeAdapter


class OutreachKind(StrEnum):
    MEMBER = "member"
    AGENT = "agent"


class OutreachState(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    SKIPPED = "skipped"
    FAILED = "failed"
    UNRESOLVED = "unresolved"


class EffectStep(StrEnum):
    """The tool effects of a target: the message (a reminder to a person, the ask to an agent), then for an agent the
    objective and each key result recorded from its reply."""

    MESSAGE = "message"
    OBJECTIVE = "objective"
    KEY_RESULT = "key_result"


@dataclass(frozen=True, slots=True)
class RecordedKeyResult:
    id: UUID
    title: str


@dataclass(frozen=True, slots=True)
class InflightEffect:
    """An effect started and not yet answered. A worker that dies here leaves what happened unknown; ``ref`` names the
    key result being recorded."""

    step: EffectStep
    ref: str = ""


def title_key(title: str) -> str:
    """What makes two key result titles the same: their words, whatever the case or the spacing."""
    return " ".join(title.split()).casefold()


@dataclass(frozen=True, slots=True)
class OutreachEffects:
    """What a target has confirmed so far, so a recovering worker does only what is missing. For an agent, ``reply`` is
    what its confirmed ask answered, kept so a recovering worker can record the objective and key results from it, and
    ``expected_key_results`` are the titles that reply promised, read once and kept: None until read, empty when the
    reply listed none."""

    messaged: bool = False
    reply: str = ""
    objective_id: UUID | None = None
    key_results: tuple[RecordedKeyResult, ...] = ()
    inflight: InflightEffect | None = None
    expected_key_results: tuple[str, ...] | None = None

    def missing_key_results(self) -> tuple[str, ...]:
        """The promised key results no recorded one carries yet, in the order the reply listed them."""
        recorded = {title_key(item.title) for item in self.key_results}
        return tuple(title for title in self.expected_key_results or () if title_key(title) not in recorded)

    def to_json(self) -> dict[str, object]:
        """The stored form; a promise not read yet is left out, so effects written without one keep their shape."""
        exclude = {"expected_key_results"} if self.expected_key_results is None else None
        return cast("dict[str, object]", _EFFECTS_ADAPTER.dump_python(self, mode="json", exclude=exclude))


@dataclass(frozen=True, slots=True)
class OutreachSubject:
    kind: OutreachKind
    subject_id: UUID


@dataclass(frozen=True, slots=True)
class NewOutreachRun:
    tenant_id: UUID
    agent_id: UUID
    initiated_by: UUID
    period_start: date
    period_end: date


@dataclass(frozen=True, slots=True)
class ClaimPolicy:
    lease_seconds: int
    batch_size: int
    max_attempts: int


@dataclass(frozen=True, slots=True)
class Settlement:
    """How a claimed target ends: a terminal state, or ``PENDING`` with the time it may be claimed again."""

    state: OutreachState
    detail: str = ""
    available_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class OutreachTargetRecord:
    id: UUID
    run_id: UUID
    tenant_id: UUID
    agent_id: UUID
    initiated_by: UUID
    period_start: date
    period_end: date
    kind: OutreachKind
    member_id: UUID | None
    subject_agent_id: UUID | None
    subject_id: UUID
    state: OutreachState
    attempts: int
    available_at: datetime
    claim_token: UUID | None
    lease_expires_at: datetime | None
    effects: OutreachEffects
    detail: str
    created_at: datetime
    updated_at: datetime
    finished_at: datetime | None

    @classmethod
    def from_row(cls, row: Mapping[str, object]) -> OutreachTargetRecord:
        return _TARGET_ADAPTER.validate_python(dict(row))


@dataclass(frozen=True, slots=True)
class OutreachFailure:
    """A target that ended failed or unresolved and has neither been reached since nor been covered."""

    subject_name: str
    state: OutreachState
    detail: str

    @classmethod
    def from_row(cls, row: Mapping[str, object]) -> OutreachFailure:
        return _FAILURE_ADAPTER.validate_python(dict(row))


_EFFECTS_ADAPTER = TypeAdapter(OutreachEffects)
_TARGET_ADAPTER = TypeAdapter(OutreachTargetRecord)
_FAILURE_ADAPTER = TypeAdapter(OutreachFailure)
