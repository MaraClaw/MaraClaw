"""Pure parser for the chat side question commands: `/btw <question>` and its alias `/side <question>`."""

import re

from app.services.chat_goal_command import command_start

# The word may be followed by the bot's name (`/btw@MyBot`), then by a blank or a colon.
_COMMAND = re.compile(r"/(?:btw|side)(?:@[^\s@:]+)?(?:[\s:](?P<question>.*))?", re.IGNORECASE | re.DOTALL)


def parse_side_question(text: str) -> str | None:
    """The question of a message that starts with `/btw` or `/side`, after blanks and provider mentions of the bot.

    ``""`` is a command without a question; ``None`` is any other message.
    """
    command = _COMMAND.fullmatch(text, command_start(text))
    return str(command["question"] or "").strip() if command is not None else None
