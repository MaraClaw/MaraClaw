"""A digital employee asked for its OKRs: the ask, its stored answer and the records the OKR tools write for it."""

from dataclasses import dataclass
from uuid import UUID

from app.dao.okr_outreach_dao import okr_outreach_dao as outreach
from app.records.okr_outreach import OutreachEffects
from app.services.llm.types import ToolPayload
from app.services.okr_outreach import POLICY
from broadcast_email_persistence_fixtures import PersistenceDB
from okr_outreach_fixtures import PERIOD_END, PERIOD_START, OkrWorld, database_now, key_result, objective
from okr_outreach_service_fixtures import Call

QUEUED = "✅ Message sent to Helper (OpenClaw agent, currently online). The message has been queued for delivery."


@dataclass(slots=True)
class Okr:
    """The OKR tools' real effect on the database, as the production tools would have it."""

    db: PersistenceDB
    world: OkrWorld
    owner: UUID
    objective_id: UUID | None = None

    async def create_objective(self) -> str:
        self.objective_id = await objective(self.db, self.world, self.owner, owner_type="agent", title="Grow")
        return f"Successfully created Objective 'Grow' (ID: {self.objective_id}, owner=agent)"

    def objective_call(self, *, crash_before_answer: bool = False) -> Call:
        arguments: ToolPayload = {
            "title": "Grow",
            "owner_type": "agent",
            "owner_id": str(self.owner),
            "period_start": PERIOD_START.isoformat(),
            "period_end": PERIOD_END.isoformat(),
        }
        return Call("create_objective", arguments, self.create_objective, crash_before_answer)

    def key_result_call(self, title: str) -> Call:
        async def create() -> str:
            assert self.objective_id is not None
            return (
                f"Successfully created Key Result '{title}' (ID: {await key_result(self.db, self.objective_id, title)})"
            )

        arguments: ToolPayload = {
            "objective_id": str(self.objective_id),
            "title": title,
            "target_value": 3,
            "unit": "pts",
        }
        return Call("create_key_result", arguments, create)


def ask() -> Call:
    return Call("send_message_to_agent", {"agent_name": "Helper", "message": "describe your OKRs"}, QUEUED)


async def seed_answer(db: PersistenceDB) -> None:
    now = await database_now(db)
    (claim,) = await outreach.claim(POLICY, now=now)
    answer = OutreachEffects(messaged=True, reply="Grow; KRs: ship and hire")
    assert await outreach.save_effects(claim, answer, now=now)
    await outreach.release([claim], now=now)
