"""Accepting a manual OKR nudge: the audience still without objectives, queued durably before anyone is told so."""

from app.dao.okr_dao import okr_objective_dao
from app.dao.okr_outreach_dao import okr_outreach_dao
from app.records.okr_outreach import NewOutreachRun, OutreachKind, OutreachSubject
from app.services.okr_audience import is_covered, tracked_agents, tracked_people


async def accept_outreach(run: NewOutreachRun) -> int:
    """Queue every person and agent the OKR agent tracks that has no objective in the period; how many that is.

    Subjects an earlier request already queued count too, so a second click is told the same audience while nothing
    competes for it. Nothing is queued, and 0 returned, when nobody is left. No prompt is built here: the worker
    prepares each batch's context when it takes the batch.
    """
    covered = await okr_objective_dao.list_owner_ids_for_period(
        run.tenant_id, period_start=run.period_start, period_end=run.period_end
    )
    subjects = [
        OutreachSubject(OutreachKind.MEMBER, person.id)
        for person in await tracked_people(run.agent_id, run.tenant_id)
        if not is_covered(person, covered)
    ]
    subjects += [
        OutreachSubject(OutreachKind.AGENT, agent.id)
        for agent in await tracked_agents(run.agent_id, run.tenant_id)
        if agent.id not in covered
    ]
    if subjects:
        _ = await okr_outreach_dao.accept(run, subjects)
    return len(subjects)
