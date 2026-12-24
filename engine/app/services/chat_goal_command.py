"""Pure parser for the chat `/goal` command: start, status and pause a goal from a chat message."""

import re
from dataclasses import dataclass
from enum import StrEnum


class GoalCommandKind(StrEnum):
    START = "start"
    STATUS = "status"
    PAUSE = "pause"


@dataclass(frozen=True, slots=True)
class GoalCommand:
    kind: GoalCommandKind
    objective: str = ""


# One leading token per match, repeated by a loop in command_start rather than by a quantifier: a quantifier over
# alternatives that overlap (`\s+`, `@\S+`) backtracks exponentially on a long run of mentions or blanks.
_LEADING = re.compile(r"\s+|<at>[^<>]*</at>|<@!?[A-Za-z0-9]+>|@\S+")
_COMMAND = re.compile(r"/goal(?:@[^\s@]+)?(?:\s+(?P<rest>.*))?", re.IGNORECASE | re.DOTALL)
_START_WORDS = frozenset({"start"})


def command_start(text: str) -> int:
    """Where a command may start in a message: after its leading blanks and provider mentions of the bot."""
    position = 0
    while token := _LEADING.match(text, position):
        position = token.end()
    return position


def parse_goal_command(text: str) -> GoalCommand | None:
    """Read `/goal` from the start of a message, after blanks and provider mentions of the bot.

    `/goal` and `/goal status` show status; `/goal pause` pauses; `/goal start <objective>` and `/goal <objective>`
    start a goal. A status or pause word followed by more text is part of the objective, and so is any first word
    other than `start` (`/goal Create a report` starts "Create a report"); an objective that itself begins with
    `start` needs `/goal start start ...`.
    """
    command = _COMMAND.fullmatch(text, command_start(text))
    if command is None:
        return None
    rest = (command["rest"] or "").strip()
    if not rest:
        return GoalCommand(GoalCommandKind.STATUS)
    word, *tail = rest.split(maxsplit=1)
    objective = tail[0] if tail else ""
    word = word.lower()
    if word in _START_WORDS:
        return GoalCommand(GoalCommandKind.START, objective)
    if not objective and word == "status":
        return GoalCommand(GoalCommandKind.STATUS)
    if not objective and word == "pause":
        return GoalCommand(GoalCommandKind.PAUSE)
    return GoalCommand(GoalCommandKind.START, rest)
