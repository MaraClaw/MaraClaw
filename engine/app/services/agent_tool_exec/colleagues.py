from __future__ import annotations

import json
import uuid
from typing import Final

from app.services.agent_context import display_provider_name, load_active_relationships

from .registry import ToolArguments, tool_arg_str_or

MATCHES_SHOWN: Final = 20
_TEXT_CHARS: Final = 200


async def find_colleagues(agent_id: uuid.UUID, arguments: ToolArguments) -> str:
    """People and digital employees of the agent whose name holds the given part, a full match first."""
    name = tool_arg_str_or(arguments.get("name")).strip()
    if not name:
        return "Error: name is required"

    human_rels, agent_rels = await load_active_relationships(agent_id, name_part=name)
    people = [(rel, rel.member) for rel in human_rels if rel.member is not None]
    employees = [(rel, rel.target_agent) for rel in agent_rels if rel.target_agent is not None]
    if not people and not employees:
        return "No colleague matches this name: search again with a shorter part of it, or spell it with its accents."

    wanted = name.casefold()
    people.sort(key=lambda row: row[1].name.casefold() != wanted)
    employees.sort(key=lambda row: row[1].name.casefold() != wanted)
    return json.dumps(
        {
            "people": [
                {
                    "name": member.name,
                    "title": member.title,
                    "source": display_provider_name(rel.provider_name, rel.provider_type) or "",
                    "description": rel.description[:_TEXT_CHARS],
                }
                for rel, member in people[:MATCHES_SHOWN]
            ],
            "more_people": max(len(people) - MATCHES_SHOWN, 0),
            "digital_employees": [
                {
                    "name": target.name,
                    "role": target.role_description[:_TEXT_CHARS],
                    "description": rel.description[:_TEXT_CHARS],
                }
                for rel, target in employees[:MATCHES_SHOWN]
            ],
            "more_digital_employees": max(len(employees) - MATCHES_SHOWN, 0),
        },
        ensure_ascii=False,
    )
