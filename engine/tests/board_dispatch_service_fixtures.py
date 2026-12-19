"""A scripted model and a clock for driving whole board dispatches against a real database."""

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from uuid import UUID

from app.dao.board_dispatch_dao import board_dispatch_dao
from app.db.connection import Row
from app.records.board_dispatch import BoardDispatchRecord
from app.services import agent_tools
from app.services.board_dispatch import DispatchDeps, process_dispatch
from app.services.board_dispatch_settlement import POLICY
from app.services.llm.types import ToolPayload
from app.services.oneshot_contract import OneshotOutcome, OneshotStatus, OneshotTask, ToolVerdict
from board_agent_pg_fixtures import handed
from board_dispatch_fixtures import database_now, dispatch_row
from board_tickets_pg_fixtures import Tickets

LAPSE = timedelta(seconds=POLICY.lease_seconds + 1)


class CrashError(Exception):
    """The worker process dying: nothing after it runs."""


@dataclass(frozen=True, slots=True)
class Call:
    """One tool call the scripted model makes. ``result`` is the tool's answer, None to run the real tool; with
    ``crash_before_answer`` the worker dies after the tool ran and before it is told."""

    tool: str
    arguments: ToolPayload
    result: str | None = None
    crash_before_answer: bool = False


@dataclass(slots=True)
class ScriptedAgent:
    """Plays its calls through the task's observer as ``run_agent_oneshot`` does and runs the real board tools for
    those the observer lets through, as the agent's creator would; counts what ran."""

    creator: UUID
    script: tuple[Call | CrashError, ...] = ()
    status: OneshotStatus = OneshotStatus.FINISHED
    raises: Exception | None = None
    executed: list[Call] = field(default_factory=list[Call])
    refusals: list[str] = field(default_factory=list[str])
    tasks: list[OneshotTask] = field(default_factory=list[OneshotTask])

    async def __call__(self, agent_id: UUID, task: OneshotTask) -> OneshotOutcome:
        self.tasks.append(task)
        if self.raises is not None:
            raise self.raises
        observer = task.observer
        assert observer is not None
        for step in self.script:
            if isinstance(step, CrashError):
                raise step
            gate = await observer.before_tool(step.tool, step.arguments)
            if gate.verdict is ToolVerdict.ABORT:
                return OneshotOutcome(OneshotStatus.ABORTED, error=gate.message)
            if gate.verdict is ToolVerdict.REFUSE:
                self.refusals.append(gate.message)
                continue
            result = step.result
            if result is None:
                result = await agent_tools.execute_tool(step.tool, step.arguments, agent_id, self.creator)
            self.executed.append(step)
            if step.crash_before_answer:
                raise CrashError
            await observer.after_tool(step.tool, step.arguments, result)
        finished = self.status is OneshotStatus.FINISHED
        return OneshotOutcome(
            self.status, reply="all done" if finished else "", error=None if finished else "it failed"
        )

    def deps(self, now: datetime) -> DispatchDeps:
        return DispatchDeps(self, lambda: now)


@dataclass(frozen=True, slots=True)
class Queued:
    """An agent of Acme, a ticket of Roadmap its mentioner handed it, and the dispatch that mention queued."""

    t: Tickets
    agent: UUID
    ticket: UUID
    dispatch: UUID
    mentioner: UUID

    def model(
        self,
        *script: Call | CrashError,
        status: OneshotStatus = OneshotStatus.FINISHED,
        raises: Exception | None = None,
    ) -> ScriptedAgent:
        """A scripted model for the agent: the agent's creator, the organization admin, is who the tools run for."""
        return ScriptedAgent(self.t.id("oa"), tuple(script), status, raises)


async def queued(t: Tickets, *, by: str = "oa") -> Queued:
    agent, ticket = await handed(t, by=by)
    dispatch = await dispatch_row(t, agent, ticket, by=t.id(by))
    return Queued(t, agent, ticket, dispatch, t.id(by))


async def soon(t: Tickets) -> datetime:
    """A moment just after the database's own now, so every row it stamped is already due."""
    return await database_now(t) + timedelta(seconds=1)


async def claim_at(now: datetime) -> BoardDispatchRecord:
    claim = await board_dispatch_dao.claim(POLICY, now=now)
    assert claim is not None
    return claim


async def work(model: ScriptedAgent, now: datetime) -> BoardDispatchRecord:
    """Claim the due dispatch at ``now`` and process it with ``model``, the clock held at ``now``."""
    claim = await claim_at(now)
    await process_dispatch(claim, model.deps(now))
    return claim


async def notices(t: Tickets, who: str) -> list[Row]:
    return await t.s.db.fetchall(
        "SELECT type, title, body, link, ref_id FROM notifications WHERE user_id = %(u)s ORDER BY created_at",
        {"u": t.id(who)},
    )
