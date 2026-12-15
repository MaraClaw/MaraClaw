"""What a caller hands a one-shot agent run and what it gets back: the task, the observer of its tool calls and the outcome."""

from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol
from uuid import UUID

from app.services.agent_tool_exec.delivery_target import DeliveryTarget
from app.services.llm.types import ToolPayload


class OneshotStatus(StrEnum):
    """How a one-shot run ended. ``FINISHED`` only means the model called ``finish``: whether any tool took effect is
    for the task's observer to know, never the reply."""

    FINISHED = "finished"
    ROUNDS_EXHAUSTED = "rounds_exhausted"
    REFUSED = "refused"
    QUOTA = "quota"
    FAILED = "failed"
    ABORTED = "aborted"


class ToolVerdict(StrEnum):
    PROCEED = "proceed"
    REFUSE = "refuse"
    ABORT = "abort"


@dataclass(frozen=True, slots=True)
class ToolGate:
    """The observer's answer to a tool call: run it, answer the model with ``message`` instead, or end the run."""

    verdict: ToolVerdict
    message: str = ""
    delivery: DeliveryTarget | None = None
    actor_id: UUID | None = None


class OneshotObserver(Protocol):
    async def before_tool(self, name: str, arguments: ToolPayload, /) -> ToolGate: ...

    async def after_tool(self, name: str, arguments: ToolPayload, result: str, /) -> None:
        """Called with the tool's own result once it has run; a run cancelled while it runs never reaches this."""
        ...


@dataclass(frozen=True, slots=True)
class OneshotTask:
    """What to run: the prompt, the round budget, the tools offered (None: all of the agent's) and who watches them."""

    prompt: str
    max_rounds: int = 40
    tool_names: frozenset[str] | None = None
    observer: OneshotObserver | None = None


@dataclass(frozen=True, slots=True)
class OneshotOutcome:
    status: OneshotStatus
    reply: str = ""
    error: str | None = None
    rounds: int = 0
    tokens: int = 0
