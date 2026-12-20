"""What a board dispatch's run did: which tool calls may run, what each write left on the row before and after it ran,
and when the run is cut off."""

from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from enum import StrEnum
from typing import Final, Protocol
from uuid import UUID

from app.core.domain.boards import BoardToolName
from app.records.board_dispatch import BoardDispatchRecord, DispatchEffects
from app.services.llm.types import ToolPayload
from app.services.oneshot_contract import ToolGate, ToolVerdict

MAX_CALLS: Final = 12
BOARD_TOOLS: Final = frozenset(tool.value for tool in BoardToolName)
_WRITES: Final = frozenset({BoardToolName.ADD_COMMENT, BoardToolName.MOVE_TICKET, BoardToolName.UPDATE_TICKET})
_REFUSED_ANSWERS: Final = ("Error:", "Permission denied:")


class EffectStore(Protocol):
    async def begin_effect(self, claim: BoardDispatchRecord, effects: DispatchEffects, *, now: datetime) -> bool: ...

    async def save_effects(self, claim: BoardDispatchRecord, effects: DispatchEffects, *, now: datetime) -> bool: ...


class _Answer(StrEnum):
    CONFIRMED = "confirmed"
    REFUSED = "refused"
    UNKNOWN = "unknown"


def _answer(tool: BoardToolName, ticket: UUID, result: str) -> _Answer:
    """What a write tool's own answer proves: its success sentence for this ticket confirms, a clear refusal means
    nothing was written, and any other answer (an error raised after the work, a pending approval) leaves it unknown."""
    text = result.lstrip()
    if text.startswith(_REFUSED_ANSWERS):
        return _Answer.REFUSED
    sentence = {
        BoardToolName.ADD_COMMENT: f"Comment added to ticket {ticket}.",
        BoardToolName.MOVE_TICKET: f"Ticket {ticket} is now in column ",
        BoardToolName.UPDATE_TICKET: f"Updated ticket {ticket}.",
    }.get(tool)
    return _Answer.CONFIRMED if sentence is not None and text.startswith(sentence) else _Answer.UNKNOWN


def _board_tool(name: str) -> BoardToolName | None:
    try:
        return BoardToolName(name)
    except ValueError:
        return None


class DispatchObserver:
    """Gates and records the tool calls of one claimed dispatch's model run.

    Only the four board tools run, only on the dispatch's ticket and at most ``MAX_CALLS`` times in all. A write is
    written down on the row while the lease still stands before it runs, and again once the tool's own answer has
    confirmed or refused it; one whose outcome is unknown stays on the row and blocks every later write, so the
    dispatch is never run again past it.
    """

    def __init__(self, claim: BoardDispatchRecord, store: EffectStore, clock: Callable[[], datetime]) -> None:
        self._claim: BoardDispatchRecord = claim
        self._store: EffectStore = store
        self._clock: Callable[[], datetime] = clock
        self._effects: DispatchEffects = claim.effects
        self._pending: BoardToolName | None = None
        self._calls: int = 0
        self._ended: bool = False

    @property
    def effects(self) -> DispatchEffects:
        """What the run has written so far, as the row holds it."""
        return self._effects

    async def before_tool(self, name: str, arguments: ToolPayload, /) -> ToolGate:
        if self._ended:
            return ToolGate(ToolVerdict.ABORT, "The claim on this task was lost.")
        self._calls += 1
        if self._calls > MAX_CALLS:
            return ToolGate(ToolVerdict.ABORT, f"A task may make at most {MAX_CALLS} tool calls.")
        tool = _board_tool(name)
        if tool is None or not self._names_the_ticket(arguments):
            return ToolGate(ToolVerdict.REFUSE, f"Tool `{name}` is not part of this task.")
        if tool not in _WRITES:
            return ToolGate(ToolVerdict.PROCEED)
        if self._effects.inflight is not None:
            return ToolGate(
                ToolVerdict.REFUSE, "An earlier change in this task has an unknown outcome; change nothing more."
            )
        started = replace(self._effects, inflight=tool)
        if not await self._store.begin_effect(self._claim, started, now=self._clock()):
            self._ended = True
            return ToolGate(ToolVerdict.ABORT, "The claim on this task was lost.")
        self._effects, self._pending = started, tool
        return ToolGate(ToolVerdict.PROCEED)

    async def after_tool(self, _name: str, _arguments: ToolPayload, result: str, /) -> None:
        tool, self._pending = self._pending, None
        if tool is None:
            return
        match _answer(tool, self._claim.ticket_id, result):
            case _Answer.UNKNOWN:
                return
            case _Answer.REFUSED:
                settled = replace(self._effects, inflight=None)
            case _Answer.CONFIRMED:
                settled = replace(self._effects, inflight=None, confirmed=(*self._effects.confirmed, tool))
        if await self._store.save_effects(self._claim, settled, now=self._clock()):
            self._effects = settled
        else:
            self._ended = True

    def _names_the_ticket(self, arguments: ToolPayload) -> bool:
        asked = arguments.get("ticket_id")
        if not isinstance(asked, str):
            return False
        try:
            return UUID(asked) == self._claim.ticket_id
        except ValueError:
            return False
