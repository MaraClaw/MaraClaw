import sqlite3
from pathlib import Path
from typing import Final

import anyio

from app.core.logging import logger
from app.dao.openclaw_turn_input_dao import TurnInput
from app.records.agent import AgentRecord
from app.records.gateway_message import GatewayMessageRecord
from app.services.agent_manager import agent_manager
from app.services.channels.channel_media import materialize_for_guest
from app.services.openclaw_transcript import open_transcript
from app.services.openclaw_turns import runtime_session_key

# The engine finds a generated file only by such a line. Since 2026.12.21 OpenClaw explains it only in a turn that has a
# chat channel, and an `agent` request names none.
_RETURN_FILES: Final = (
    "Return generated files using standalone lines of the exact form "
    "MEDIA:/home/node/custom-state/workspace/<path>, as plain text outside Markdown. "
    "Use real files within this workspace."
)


async def channel_input(agent: AgentRecord, message: GatewayMessageRecord, turn: TurnInput) -> tuple[str, str]:
    refs = tuple([await materialize_for_guest(agent, file) for file in turn.media])
    paths = "\n".join(f"/home/node/custom-state/{ref.path}" for ref in refs)
    content = (
        f"{message.content}\n\nAttached files available to ordinary file tools:\n{paths}" if refs else message.content
    )
    if not turn.zalo_reply:
        return content, _RETURN_FILES
    return content, (
        f"{_RETURN_FILES} The attached files are available to ordinary file tools; no automatic image analysis is implied."
    )


def _terminal_text(root: Path, message: GatewayMessageRecord) -> str:
    try:
        with open_transcript(root) as source:
            terminal = source.terminal(runtime_session_key(message), str(message.id))
    except FileNotFoundError:
        return ""
    except sqlite3.Error as error:
        # The turn is complete. A guest holds its database exclusively while it starts, stops or migrates; letting that
        # reach the dispatch catch-all would keep the claim and block the lane, so the reply goes out without the
        # transcript-only MEDIA lines.
        logger.warning(
            "[OpenClaw] terminal transcript unreadable message={} code=terminal_read_failed error={}",
            message.id,
            type(error).__name__,
        )
        return ""
    return terminal.text if terminal is not None else ""


async def native_completion_result(agent: AgentRecord, message: GatewayMessageRecord, text: str) -> str:
    if "MEDIA:" in text:
        return text
    terminal = await anyio.to_thread.run_sync(_terminal_text, agent_manager._agent_dir(agent.id), message)
    if "MEDIA:" in terminal:
        return terminal
    return text or "The agent completed the request without a text response."
