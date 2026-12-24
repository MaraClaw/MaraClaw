"""Key-result progress classification."""

from enum import StrEnum


class PeriodFrequency(StrEnum):
    MONTHLY = "monthly"
    QUARTERLY = "quarterly"
    CUSTOM = "custom"


class KeyResultStatus(StrEnum):
    ON_TRACK = "on_track"
    AT_RISK = "at_risk"
    BEHIND = "behind"
    COMPLETED = "completed"


class MemberType(StrEnum):
    """Whose daily report it is (``member_daily_reports.member_type``): a person or a digital employee."""

    USER = "user"
    AGENT = "agent"


class CollectionTargetKind(StrEnum):
    """Who a scheduled daily collection reminds; people and digital employees are tracked and settled apart."""

    MEMBER = "member"
    AGENT = "agent"


class CollectionDeliveryStatus(StrEnum):
    """Where one recipient of a scheduled daily collection stands (``okr_collection_deliveries.status``).

    ``PENDING`` is unsent or refused and safe to try again, ``SENDING`` began with no outcome recorded,
    ``INELIGIBLE`` has nothing to send to, ``FAILED`` was refused on every attempt, and ``UNCERTAIN`` began a send
    whose outcome is unknown, which is never repeated automatically.
    """

    PENDING = "pending"
    SENDING = "sending"
    SENT = "sent"
    INELIGIBLE = "ineligible"
    FAILED = "failed"
    UNCERTAIN = "uncertain"
