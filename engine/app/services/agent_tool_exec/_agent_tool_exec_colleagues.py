from __future__ import annotations

import uuid

from . import colleagues
from .registry import ToolArguments, ToolOutputCallback, register


@register("find_colleagues")
async def find_colleagues(
    *,
    arguments: ToolArguments,
    agent_id: uuid.UUID,
    user_id: uuid.UUID,
    session_id: str,
    on_output: ToolOutputCallback | None,
) -> str:
    del user_id, session_id, on_output
    return await colleagues.find_colleagues(agent_id, arguments)
