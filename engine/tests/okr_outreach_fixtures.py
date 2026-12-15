"""A tenant with an OKR agent, its tracked people and agents, and their objectives, for the PostgreSQL outreach tests."""

from dataclasses import dataclass
from datetime import date, datetime
from uuid import UUID, uuid4

from app.records.okr_outreach import NewOutreachRun, OutreachKind, OutreachSubject
from app.records.user import UserRecord
from broadcast_email_persistence_fixtures import PersistenceDB, member, tenant
from broadcast_job_fixtures import agent

PERIOD_START = date(2026, 10, 1)
PERIOD_END = date(2026, 12, 31)


@dataclass(frozen=True, slots=True)
class OkrWorld:
    tenant_id: UUID
    initiator: UserRecord
    agent_id: UUID


async def okr_world(db: PersistenceDB) -> OkrWorld:
    """A tenant, the administrator who clicks and the OKR agent (created by somebody else)."""
    tenant_id = await tenant(db)
    creator = await member(db, tenant_id)
    return OkrWorld(tenant_id, await member(db, tenant_id), await agent(db, creator))


def run_for(world: OkrWorld) -> NewOutreachRun:
    return NewOutreachRun(world.tenant_id, world.agent_id, world.initiator.id, PERIOD_START, PERIOD_END)


COUNTS = {
    "okr_outreach_runs": "SELECT count(*) FROM okr_outreach_runs",
    "okr_outreach_targets": "SELECT count(*) FROM okr_outreach_targets",
    "okr_objectives": "SELECT count(*) FROM okr_objectives",
    "okr_key_results": "SELECT count(*) FROM okr_key_results",
}


async def count(db: PersistenceDB, table: str) -> int:
    value = await db.admin.fetchval(COUNTS[table])
    assert isinstance(value, int)
    return value


async def database_now(db: PersistenceDB) -> datetime:
    value = await db.admin.fetchval("SELECT clock_timestamp()")
    assert isinstance(value, datetime)
    return value


async def targets(db: PersistenceDB) -> list[dict[str, object]]:
    return await db.admin.fetchall("SELECT state, attempts, effects, detail FROM okr_outreach_targets ORDER BY id")


async def tracked_member(
    db: PersistenceDB,
    world: OkrWorld,
    name: str = "Bob",
    *,
    user_id: UUID | None = None,
    open_id: str | None = None,
    external_id: str | None = None,
    status: str = "active",
    tracked: bool = True,
) -> UUID:
    member_id = uuid4()
    await db.admin.execute(
        "INSERT INTO org_members (id, tenant_id, name, title, status, user_id, open_id, external_id) "
        "VALUES (%(id)s, %(tenant)s, %(name)s, '', %(status)s, %(user)s, %(open_id)s, %(external_id)s)",
        {
            "id": member_id,
            "tenant": world.tenant_id,
            "name": name,
            "status": status,
            "user": user_id,
            "open_id": open_id,
            "external_id": external_id,
        },
    )
    if tracked:
        await db.admin.execute(
            "INSERT INTO agent_relationships (id, agent_id, member_id, relation, description) "
            "VALUES (%(id)s, %(agent)s, %(member)s, 'colleague', '')",
            {"id": uuid4(), "agent": world.agent_id, "member": member_id},
        )
    return member_id


async def tracked_agent(db: PersistenceDB, world: OkrWorld, name: str = "Helper", *, status: str = "running") -> UUID:
    agent_id = uuid4()
    await db.admin.execute(
        """INSERT INTO agents
           (id, name, role_description, creator_id, tenant_id, max_triggers, min_poll_interval_min,
            webhook_rate_limit, access_mode, company_access_level, heartbeat_interval_minutes, status)
           VALUES (%(id)s, %(name)s, '', %(creator)s, %(tenant)s, 1, 1, 1, 'private', 'use', 30, %(status)s)""",
        {"id": agent_id, "name": name, "creator": world.initiator.id, "tenant": world.tenant_id, "status": status},
    )
    await db.admin.execute(
        "INSERT INTO agent_agent_relationships (id, agent_id, target_agent_id, relation, description) "
        "VALUES (%(id)s, %(agent)s, %(target)s, 'colleague', '')",
        {"id": uuid4(), "agent": world.agent_id, "target": agent_id},
    )
    return agent_id


async def objective(
    db: PersistenceDB,
    world: OkrWorld,
    owner_id: UUID | None,
    *,
    owner_type: str = "user",
    title: str = "Objective",
    period: tuple[date, date] = (PERIOD_START, PERIOD_END),
    status: str = "active",
) -> UUID:
    objective_id = uuid4()
    await db.admin.execute(
        "INSERT INTO okr_objectives (id, tenant_id, title, owner_type, owner_id, period_start, period_end, status) "
        "VALUES (%(id)s, %(tenant)s, %(title)s, %(owner_type)s, %(owner)s, %(start)s, %(end)s, %(status)s)",
        {
            "id": objective_id,
            "tenant": world.tenant_id,
            "title": title,
            "owner_type": owner_type,
            "owner": owner_id,
            "start": period[0],
            "end": period[1],
            "status": status,
        },
    )
    return objective_id


async def key_result(db: PersistenceDB, objective_id: UUID, title: str = "KR", target: float = 10.0) -> UUID:
    key_result_id = uuid4()
    await db.admin.execute(
        "INSERT INTO okr_key_results (id, objective_id, title, target_value, current_value, unit, status) "
        "VALUES (%(id)s, %(objective)s, %(title)s, %(target)s, 0, 'pts', 'on_track')",
        {"id": key_result_id, "objective": objective_id, "title": title, "target": target},
    )
    return key_result_id


def member_subjects(*member_ids: UUID) -> list[OutreachSubject]:
    return [OutreachSubject(OutreachKind.MEMBER, member_id) for member_id in member_ids]


def agent_subjects(*agent_ids: UUID) -> list[OutreachSubject]:
    return [OutreachSubject(OutreachKind.AGENT, agent_id) for agent_id in agent_ids]


async def chat_session(db: PersistenceDB, world: OkrWorld, user_id: UUID, external_conv_id: str) -> None:
    await db.admin.execute(
        "INSERT INTO chat_sessions (id, agent_id, user_id, title, source_channel, external_conv_id) "
        "VALUES (%(id)s, %(agent)s, %(user)s, 'Chat', 'feishu', %(external)s)",
        {"id": uuid4(), "agent": world.agent_id, "user": user_id, "external": external_conv_id},
    )


async def chat_message(
    db: PersistenceDB, world: OkrWorld, user_id: UUID, content: str, at: datetime, *, role: str = "assistant"
) -> None:
    await db.admin.execute(
        "INSERT INTO chat_messages (id, agent_id, user_id, role, content, conversation_id, created_at) "
        "VALUES (%(id)s, %(agent)s, %(user)s, %(role)s, %(content)s, %(conversation)s, %(at)s)",
        {
            "id": uuid4(),
            "agent": world.agent_id,
            "user": user_id,
            "role": role,
            "content": content,
            "conversation": f"web_{user_id}",
            "at": at,
        },
    )
