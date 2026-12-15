"""A scripted model and a clock for driving whole OKR outreach batches against a real database."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from uuid import UUID

import pytest

from app.db.connection import DbConnection
from app.services.llm.types import ToolPayload
from app.services.okr_outreach import POLICY, OutreachDeps
from app.services.oneshot_contract import OneshotOutcome, OneshotStatus, OneshotTask, ToolVerdict
from broadcast_email_persistence_fixtures import PersistenceDB, member
from okr_outreach_fixtures import OkrWorld, tracked_member

LAPSE = timedelta(seconds=POLICY.lease_seconds + 1)
CONFIRMED = "✅ Message sent"


class CrashError(Exception):
    """The worker process dying: nothing after it runs."""


@dataclass(frozen=True, slots=True)
class Call:
    """One tool call the scripted model makes, the answer the tool gives, and whether the worker dies before it is heard."""

    tool: str
    arguments: ToolPayload
    result: str | Callable[[], Awaitable[str]] = CONFIRMED
    crash_before_answer: bool = False


@dataclass(slots=True)
class ScriptedModel:
    """Plays its calls through the task's observer as run_agent_oneshot does, and counts the effects that ran."""

    script: tuple[Call | CrashError, ...]
    executed: list[tuple[str, ToolPayload]] = field(default_factory=list)
    refusals: list[str] = field(default_factory=list)
    tasks: list[OneshotTask] = field(default_factory=list)
    status: OneshotStatus = OneshotStatus.FINISHED

    async def __call__(self, agent_id: UUID, task: OneshotTask) -> OneshotOutcome:
        self.tasks.append(task)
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
            result = step.result if isinstance(step.result, str) else await step.result()
            self.executed.append((step.tool, step.arguments))
            if step.crash_before_answer:
                raise CrashError
            await observer.after_tool(step.tool, step.arguments, result)
        return OneshotOutcome(self.status, reply="all done" if self.status is OneshotStatus.FINISHED else "")

    def deps(self, now: datetime) -> OutreachDeps:
        return OutreachDeps(self, lambda: now)

    def sent_to(self, name: str) -> int:
        return sum(1 for _, arguments in self.executed if name in arguments.values())


def remind(name: str) -> Call:
    return Call("send_channel_message", {"member_name": name, "message": "Please set your OKRs"})


async def external_person(db: PersistenceDB, world: OkrWorld, name: str) -> UUID:
    return await tracked_member(db, world, name, open_id=f"ou_{name}")


async def platform_person(db: PersistenceDB, world: OkrWorld, name: str) -> UUID:
    """A person known on the platform only, whose platform name is their name."""
    user = await member(db, world.tenant_id)
    await db.admin.execute("UPDATE users SET display_name = %(name)s WHERE id = %(id)s", {"name": name, "id": user.id})
    return await tracked_member(db, world, name, user_id=user.id)


def count_statements(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every statement run through a DbConnection from now on, in order."""
    seen: list[str] = []
    for method in ("execute", "executemany", "fetchone", "fetchall", "fetchval"):
        original = getattr(DbConnection, method)

        def counting(self: DbConnection, query: str, *args: object, _original=original, **kwargs: object):
            seen.append(query)
            return _original(self, query, *args, **kwargs)

        monkeypatch.setattr(DbConnection, method, counting)
    return seen
