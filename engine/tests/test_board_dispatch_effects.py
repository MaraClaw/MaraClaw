"""The observer of a board dispatch's run: which calls may run, what each write left on the row before and after it ran,
and when the run is cut off. No database: the row's store is a recorder."""

from dataclasses import dataclass, field
from datetime import datetime
from uuid import UUID, uuid4

import pytest

from app.core.domain.boards import BoardToolName
from app.records.board_dispatch import BoardDispatchRecord, DispatchEffects
from app.services.board_dispatch_effects import MAX_CALLS, DispatchObserver
from app.services.board_dispatch_prompt import build_prompt
from app.services.llm.types import ToolPayload
from app.services.oneshot_contract import ToolVerdict
from board_dispatch_builders import NOW, a_claim

GET, COMMENT, MOVE, EDIT = (
    BoardToolName.GET_TICKET,
    BoardToolName.ADD_COMMENT,
    BoardToolName.MOVE_TICKET,
    BoardToolName.UPDATE_TICKET,
)
WRITES = [COMMENT, MOVE, EDIT]


@dataclass(slots=True)
class Store:
    """Records the effects written to the row; ``live`` and ``held`` say whether the lease and the claim still stand."""

    begun: list[DispatchEffects] = field(default_factory=list[DispatchEffects])
    saved: list[DispatchEffects] = field(default_factory=list[DispatchEffects])
    live: bool = True
    held: bool = True

    async def begin_effect(self, claim: BoardDispatchRecord, effects: DispatchEffects, *, now: datetime) -> bool:
        if self.live and self.held:
            self.begun.append(effects)
        return self.live and self.held

    async def save_effects(self, claim: BoardDispatchRecord, effects: DispatchEffects, *, now: datetime) -> bool:
        if self.held:
            self.saved.append(effects)
        return self.held


def observing(ticket: UUID | None = None, store: Store | None = None) -> tuple[DispatchObserver, Store, UUID]:
    pinned = ticket or uuid4()
    store = store or Store()
    return DispatchObserver(a_claim(ticket_id=pinned), store, lambda: NOW), store, pinned


def success(tool: BoardToolName, ticket: UUID) -> str:
    """What the real tool answers when its write took hold; the service tests run the real tools against the same text."""
    match tool:
        case BoardToolName.ADD_COMMENT:
            return f"Comment added to ticket {ticket}."
        case BoardToolName.MOVE_TICKET:
            return f"Ticket {ticket} is now in column {uuid4()}."
        case BoardToolName.UPDATE_TICKET:
            return f"Updated ticket {ticket}."
        case BoardToolName.GET_TICKET:
            return "<board-data></board-data>"


def call(ticket: UUID | str | None) -> ToolPayload:
    return {} if ticket is None else {"ticket_id": str(ticket), "body": "x"}


async def test_a_read_of_the_pinned_ticket_runs_and_leaves_nothing_on_the_row():
    observer, store, ticket = observing()

    gate = await observer.before_tool(GET.value, call(ticket))
    await observer.after_tool(GET.value, call(ticket), "data")

    assert gate.verdict is ToolVerdict.PROCEED
    assert (store.begun, store.saved, observer.effects) == ([], [], DispatchEffects())


@pytest.mark.parametrize("tool", WRITES)
async def test_a_write_is_written_down_before_it_runs_and_confirmed_after_it(tool: BoardToolName):
    observer, store, ticket = observing()

    gate = await observer.before_tool(tool.value, call(ticket))

    # Before the tool runs the row already says a write started, and nothing says it took hold.
    assert gate.verdict is ToolVerdict.PROCEED
    assert (store.begun, store.saved) == ([DispatchEffects(inflight=tool)], [])

    await observer.after_tool(tool.value, call(ticket), success(tool, ticket))

    assert store.saved == [DispatchEffects(confirmed=(tool,))]
    assert observer.effects == DispatchEffects(confirmed=(tool,))


@pytest.mark.parametrize("tool", list(BoardToolName))
async def test_a_call_naming_another_ticket_or_none_is_refused_and_leaves_nothing(tool: BoardToolName):
    observer, store, _ = observing()

    wrong: tuple[ToolPayload, ...] = (call(uuid4()), call(None), {"ticket_id": 7}, {"ticket_id": "not-a-uuid"})
    for arguments in wrong:
        gate = await observer.before_tool(tool.value, arguments)
        assert gate.verdict is ToolVerdict.REFUSE
        assert tool.value in gate.message

    assert (store.begun, store.saved) == ([], [])


async def test_a_tool_outside_the_four_is_refused_even_on_the_pinned_ticket():
    observer, store, ticket = observing()

    for name in ("send_channel_message", "execute_code", "finish", ""):
        gate = await observer.before_tool(name, call(ticket))
        assert gate.verdict is ToolVerdict.REFUSE

    assert (store.begun, store.saved) == ([], [])


async def test_the_pinned_ticket_is_matched_as_the_tool_reads_it_not_as_text():
    observer, _, ticket = observing()

    gate = await observer.before_tool(GET.value, {"ticket_id": str(ticket).upper()})

    assert gate.verdict is ToolVerdict.PROCEED


async def test_the_thirteenth_call_ends_the_run_whatever_it_is():
    observer, store, ticket = observing()

    for _ in range(MAX_CALLS):
        assert (await observer.before_tool(GET.value, call(ticket))).verdict is ToolVerdict.PROCEED
    gate = await observer.before_tool(GET.value, call(ticket))

    assert gate.verdict is ToolVerdict.ABORT
    assert store.begun == []


async def test_refused_calls_count_toward_the_cap():
    observer, _, ticket = observing()

    for _ in range(MAX_CALLS // 2):
        assert (await observer.before_tool("execute_code", call(ticket))).verdict is ToolVerdict.REFUSE
        assert (await observer.before_tool(GET.value, call(ticket))).verdict is ToolVerdict.PROCEED

    assert (await observer.before_tool(GET.value, call(ticket))).verdict is ToolVerdict.ABORT


@pytest.mark.parametrize("answer", ["Error: to_column_id is not a column.", "Permission denied: nobody mentioned you."])
async def test_a_write_the_tool_clearly_refused_leaves_nothing_confirmed_and_does_not_block_the_next(answer: str):
    observer, store, ticket = observing()
    assert (await observer.before_tool(MOVE.value, call(ticket))).verdict is ToolVerdict.PROCEED

    await observer.after_tool(MOVE.value, call(ticket), answer)

    assert store.saved == [DispatchEffects()]
    assert (await observer.before_tool(COMMENT.value, call(ticket))).verdict is ToolVerdict.PROCEED


async def test_a_write_of_unknown_outcome_stays_on_the_row_and_blocks_further_writes_but_not_reads():
    observer, store, ticket = observing()
    assert (await observer.before_tool(COMMENT.value, call(ticket))).verdict is ToolVerdict.PROCEED

    await observer.after_tool(COMMENT.value, call(ticket), "Tool execution error (board_add_comment): OSError: gone")

    assert store.saved == []
    assert observer.effects == DispatchEffects(inflight=COMMENT)
    assert (await observer.before_tool(EDIT.value, call(ticket))).verdict is ToolVerdict.REFUSE
    assert (await observer.before_tool(GET.value, call(ticket))).verdict is ToolVerdict.PROCEED
    assert len(store.begun) == 1


async def test_a_write_whose_text_does_not_confirm_it_is_not_counted_as_done():
    observer, store, ticket = observing()
    assert (await observer.before_tool(COMMENT.value, call(ticket))).verdict is ToolVerdict.PROCEED

    # The comment tool's own sentence, but for some other ticket, confirms nothing here.
    await observer.after_tool(COMMENT.value, call(ticket), success(COMMENT, uuid4()))

    assert store.saved == []
    assert observer.effects.inflight is COMMENT


async def test_a_lapsed_lease_or_a_lost_claim_ends_the_run_before_the_write():
    for store in (Store(live=False), Store(held=False)):
        observer, _, ticket = observing(store=store)

        gate = await observer.before_tool(COMMENT.value, call(ticket))

        assert gate.verdict is ToolVerdict.ABORT
        assert store.begun == []
        assert (await observer.before_tool(GET.value, call(ticket))).verdict is ToolVerdict.ABORT


async def test_a_claim_lost_while_the_write_ran_ends_the_run_at_the_next_call():
    observer, store, ticket = observing()
    assert (await observer.before_tool(COMMENT.value, call(ticket))).verdict is ToolVerdict.PROCEED
    store.held = False

    await observer.after_tool(COMMENT.value, call(ticket), success(COMMENT, ticket))

    assert (await observer.before_tool(GET.value, call(ticket))).verdict is ToolVerdict.ABORT


def test_the_prompt_is_one_fixed_instruction_plus_the_ticket_id():
    first, second = uuid4(), uuid4()

    assert str(first) in build_prompt(first)
    assert build_prompt(first).replace(str(first), "T") == build_prompt(second).replace(str(second), "T")
