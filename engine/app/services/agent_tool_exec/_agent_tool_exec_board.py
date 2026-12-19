from __future__ import annotations

import uuid

from app.core.domain.boards import BoardToolName

from . import board_tools
from .registry import ToolArguments, ToolOutputCallback, register


@register(BoardToolName.GET_TICKET.value)
async def board_get_ticket(
    *,
    arguments: ToolArguments,
    agent_id: uuid.UUID,
    user_id: uuid.UUID,
    session_id: str,
    on_output: ToolOutputCallback | None,
) -> str:
    del user_id, session_id, on_output
    return await board_tools.answer(board_tools.get_ticket(arguments, agent_id))


@register(BoardToolName.ADD_COMMENT.value)
async def board_add_comment(
    *,
    arguments: ToolArguments,
    agent_id: uuid.UUID,
    user_id: uuid.UUID,
    session_id: str,
    on_output: ToolOutputCallback | None,
) -> str:
    del user_id, session_id, on_output
    return await board_tools.answer(board_tools.add_comment(arguments, agent_id))


@register(BoardToolName.MOVE_TICKET.value)
async def board_move_ticket(
    *,
    arguments: ToolArguments,
    agent_id: uuid.UUID,
    user_id: uuid.UUID,
    session_id: str,
    on_output: ToolOutputCallback | None,
) -> str:
    del user_id, session_id, on_output
    return await board_tools.answer(board_tools.move_ticket(arguments, agent_id))


@register(BoardToolName.UPDATE_TICKET.value)
async def board_update_ticket(
    *,
    arguments: ToolArguments,
    agent_id: uuid.UUID,
    user_id: uuid.UUID,
    session_id: str,
    on_output: ToolOutputCallback | None,
) -> str:
    del user_id, session_id, on_output
    return await board_tools.answer(board_tools.update_ticket(arguments, agent_id))
