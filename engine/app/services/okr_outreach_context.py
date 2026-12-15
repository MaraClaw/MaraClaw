"""A claimed batch's context: who is still to be contacted and how, read in a fixed number of queries per batch."""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Final
from uuid import UUID

from app.dao.agent_agent_relationship_dao import agent_agent_relationship_dao
from app.dao.okr_dao import okr_objective_dao
from app.dao.okr_outreach_context_dao import okr_outreach_context_dao
from app.dao.user_dao import user_dao
from app.records.agent import AgentRecord
from app.records.okr import OKRObjectiveRecord
from app.records.okr_outreach import EffectStep, OutreachKind, OutreachTargetRecord
from app.records.okr_outreach_context import Channel, CompanyObjective, OkrPeriod, OutreachMember
from app.services.okr_audience import UNTRACKED_AGENT_STATUSES
from app.services.okr_outreach_effects import NAME_CHARS, TargetRun

SKIPPED_UNTRACKED: Final = "No longer tracked by the OKR agent"
SKIPPED_COVERED: Final = "Objective already set"


@dataclass(frozen=True, slots=True)
class Skipped:
    claim: OutreachTargetRecord
    reason: str


@dataclass(frozen=True, slots=True)
class LoadedBatch:
    """What a batch needs: the targets still to contact as runs, the ones that no longer need it, and the company's
    objectives to share."""

    period: OkrPeriod
    objectives: tuple[CompanyObjective, ...]
    runs: tuple[TargetRun, ...]
    skipped: tuple[Skipped, ...]


@dataclass(frozen=True, slots=True)
class _Person:
    claim: OutreachTargetRecord
    member: OutreachMember
    platform_user: UUID | None

    @property
    def channel(self) -> Channel:
        if self.member.open_id not in (None, "") or self.member.external_id not in (None, ""):
            return Channel.EXTERNAL
        return Channel.PLATFORM if self.platform_user is not None else Channel.NONE


def external_session_patterns(member: OutreachMember) -> list[str]:
    """The external-session ids a person's chat with the OKR agent may be stored under."""
    patterns: list[str] = []
    if member.open_id not in (None, ""):
        patterns.append(f"feishu_p2p_{member.open_id}")
    if member.external_id not in (None, ""):
        patterns += [f"feishu_p2p_{member.external_id}", f"dingtalk_p2p_{member.external_id}"]
    return patterns


async def _platform_users(agent_id: UUID, members: Iterable[OutreachMember]) -> dict[UUID, UUID]:
    """Each person's platform user: their own account, else the one behind their external chat session."""
    resolved: dict[UUID, UUID] = {}
    unlinked: dict[UUID, list[str]] = {}
    for member in members:
        if member.user_id is not None:
            resolved[member.id] = member.user_id
        else:
            unlinked[member.id] = external_session_patterns(member)
    patterns = [pattern for wanted in unlinked.values() for pattern in wanted]
    if patterns:
        by_pattern = await okr_outreach_context_dao.session_users(agent_id, patterns)
        for member_id, wanted in unlinked.items():
            user_id = next((by_pattern[pattern] for pattern in wanted if pattern in by_pattern), None)
            if user_id is not None:
                resolved[member_id] = user_id
    return resolved


async def _tracked_agents(agent_id: UUID, claims: Sequence[OutreachTargetRecord]) -> dict[UUID, AgentRecord]:
    if not claims:
        return {}
    found = await agent_agent_relationship_dao.list_target_agents(
        agent_id, exclude_statuses=UNTRACKED_AGENT_STATUSES, agent_ids=[claim.subject_id for claim in claims]
    )
    return {agent.id: agent for agent in found}


def _own_objective(claim: OutreachTargetRecord, obj: OKRObjectiveRecord) -> bool:
    return (
        obj.tenant_id == claim.tenant_id
        and obj.owner_type == "agent"
        and obj.owner_id == claim.subject_id
        and obj.status != "archived"
        and (obj.period_start, obj.period_end) == (claim.period_start, claim.period_end)
    )


async def recheck_target(run: TargetRun) -> str | None:
    """The prompt may be minutes old. Recheck eligibility without fetching history again."""
    claim = run.claim
    owners = [claim.subject_id]
    if claim.kind is OutreachKind.MEMBER:
        members = await okr_outreach_context_dao.members(claim.agent_id, owners)
        if not members:
            return SKIPPED_UNTRACKED
        users = await _platform_users(claim.agent_id, members)
        if users.get(claim.subject_id) != run.platform_user:
            return "The member's linked account changed"
        owners.extend(users.values())
    elif not await _tracked_agents(claim.agent_id, [claim]):
        return SKIPPED_UNTRACKED
    if run.effects.objective_id is not None:
        obj = await okr_objective_dao.get(run.effects.objective_id)
        if obj is None or not _own_objective(claim, obj):
            return "The employee objective changed or disappeared"
    elif await okr_objective_dao.list_owner_ids_for_period(
        claim.tenant_id, period_start=claim.period_start, period_end=claim.period_end, owner_ids=owners
    ):
        return SKIPPED_COVERED
    return None


async def load_batch(claims: Sequence[OutreachTargetRecord]) -> LoadedBatch:
    """Recheck each claimed target against the database now and read what the model needs for those that remain.

    The statements run depend on the batch alone: they take the batch's ids, never the roster.
    """
    head = claims[0]
    period = OkrPeriod(head.period_start, head.period_end)
    member_claims = [claim for claim in claims if claim.kind is OutreachKind.MEMBER]
    agent_claims = [claim for claim in claims if claim.kind is OutreachKind.AGENT]
    members = {
        member.id: member
        for member in await okr_outreach_context_dao.members(
            head.agent_id, [claim.subject_id for claim in member_claims]
        )
    }
    agents = await _tracked_agents(head.agent_id, agent_claims)
    platform_users = await _platform_users(head.agent_id, members.values())
    covered = await okr_objective_dao.list_owner_ids_for_period(
        head.tenant_id,
        period_start=head.period_start,
        period_end=head.period_end,
        owner_ids=[*members, *platform_users.values(), *agents],
    )
    # A partially recorded employee is already counted as covered. Only resume the
    # exact objective this run wrote, never another one the employee has since set.
    recording = {
        claim.subject_id: effect.ref
        for claim in agent_claims
        if (effect := claim.effects.inflight) is not None and effect.step is EffectStep.OBJECTIVE
    }
    recovered = (
        await okr_outreach_context_dao.agent_objectives(head.tenant_id, list(recording), period, titles=recording)
        if recording
        else {}
    )
    existing = {
        row.id: row
        for row in await okr_objective_dao.get_many(
            [claim.effects.objective_id for claim in agent_claims if claim.effects.objective_id is not None]
        )
    }
    people: dict[UUID, _Person] = {}
    named_agents: dict[UUID, AgentRecord] = {}
    skipped: list[Skipped] = []
    for claim in claims:
        member = members.get(claim.subject_id) if claim.kind is OutreachKind.MEMBER else None
        agent = agents.get(claim.subject_id) if claim.kind is OutreachKind.AGENT else None
        platform_user = None if member is None else platform_users.get(member.id)
        if member is None and agent is None:
            skipped.append(Skipped(claim, SKIPPED_UNTRACKED))
        elif agent is not None and claim.effects.objective_id is not None:
            obj = existing.get(claim.effects.objective_id)
            if obj is not None and _own_objective(claim, obj):
                named_agents[claim.id] = agent
            else:
                skipped.append(Skipped(claim, "The employee objective changed or disappeared"))
        elif agent is not None and agent.id in recovered:
            named_agents[claim.id] = agent
        elif claim.subject_id in covered or platform_user in covered:
            skipped.append(Skipped(claim, SKIPPED_COVERED))
        elif member is not None:
            people[claim.id] = _Person(claim, member, platform_user)
        elif agent is not None:
            named_agents[claim.id] = agent
    users = list({person.platform_user for person in people.values() if person.platform_user is not None})
    messages = await okr_outreach_context_dao.recent_messages(head.agent_id, users) if users else {}
    platform_names = {user: await user_dao.display_name_for_id(user) for user in set(users)}
    runs: list[TargetRun] = []
    for claim in claims:
        if (person := people.get(claim.id)) is not None:
            on_platform = person.channel is Channel.PLATFORM and person.platform_user is not None
            platform_name = platform_names.get(person.platform_user) if on_platform and person.platform_user else None
            history = tuple(messages.get(person.platform_user, ())) if person.platform_user is not None else ()
            runs.append(
                TargetRun(
                    claim,
                    claim.effects,
                    person.member.name[:NAME_CHARS],
                    person.channel,
                    platform_name,
                    history,
                    person.platform_user,
                )
            )
        elif (agent := named_agents.get(claim.id)) is not None:
            runs.append(
                TargetRun(claim, claim.effects, agent.name[:NAME_CHARS], recovered_objective=recovered.get(agent.id))
            )
    objectives = await okr_outreach_context_dao.company_objectives(head.tenant_id, period)
    return LoadedBatch(period, tuple(objectives), tuple(runs), tuple(skipped))
