"""`find_colleagues` over a replaced relationship loader; the search itself runs in test_relationships_postgres.py."""

import json
import uuid
from unittest.mock import AsyncMock

import pytest

from app.records.agent import AgentRecord
from app.records.agent_agent_relationship import AgentAgentRelationshipRecord
from app.records.agent_relationship import AgentRelationshipRecord
from app.records.org import OrgMemberRecord
from app.services.agent_tool_exec import colleagues
from app.services.agent_tool_exec.registry import ToolArguments
from app.services.agent_tool_exec.tool_categories import FAILURE_PREFIXES

AGENT_ID = uuid.uuid4()


def _person(
    name: str, *, title: str = "", description: str = "", provider: tuple[str | None, str | None] = (None, None)
) -> AgentRelationshipRecord:
    member = OrgMemberRecord(uuid.uuid4(), name, title=title)
    return AgentRelationshipRecord(
        uuid.uuid4(),
        AGENT_ID,
        member.id,
        description=description,
        member=member,
        provider_name=provider[0],
        provider_type=provider[1],
    )


def _employee(name: str, *, role: str = "", description: str = "") -> AgentAgentRelationshipRecord:
    target = AgentRecord(uuid.uuid4(), name, uuid.uuid4(), role_description=role)
    return AgentAgentRelationshipRecord(uuid.uuid4(), AGENT_ID, target.id, description=description, target_agent=target)


@pytest.fixture
def loader(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    load = AsyncMock(return_value=([], []))
    monkeypatch.setattr(colleagues, "load_active_relationships", load)
    return load


@pytest.mark.parametrize(
    "arguments", [{}, {"name": ""}, {"name": " \n"}, {"name": None}, {"name": 7}, {"name": ["An"]}]
)
async def test_a_missing_name_is_refused_before_any_read(loader: AsyncMock, arguments: ToolArguments) -> None:
    assert await colleagues.find_colleagues(AGENT_ID, arguments) == "Error: name is required"
    loader.assert_not_awaited()


async def test_an_answer_holds_every_key_and_the_stored_values(loader: AsyncMock) -> None:
    loader.return_value = (
        [
            _person("Nguy\u1ec5n An", title="Sales lead", description="Follows up", provider=("Slack", "slack")),
            _person("Lan", provider=("Company web", "web")),
            _person("Dan"),
        ],
        [_employee("Analyst", role="Reports", description="Weekly"), _employee("Planner")],
    )

    answer = await colleagues.find_colleagues(AGENT_ID, {"name": "  aN "})

    loader.assert_awaited_once_with(AGENT_ID, name_part="aN")
    assert "Nguy\u1ec5n An" in answer
    assert json.loads(answer) == {
        "people": [
            {"name": "Nguy\u1ec5n An", "title": "Sales lead", "source": "Slack", "description": "Follows up"},
            {"name": "Lan", "title": "", "source": "Platform", "description": ""},
            {"name": "Dan", "title": "", "source": "", "description": ""},
        ],
        "more_people": 0,
        "digital_employees": [
            {"name": "Analyst", "role": "Reports", "description": "Weekly"},
            {"name": "Planner", "role": "", "description": ""},
        ],
        "more_digital_employees": 0,
    }


async def test_role_and_description_are_cut(loader: AsyncMock) -> None:
    loader.return_value = (
        [_person("An", description="d" * 201)],
        [_employee("Analyst", role="r" * 201, description="d" * 201)],
    )

    found = json.loads(await colleagues.find_colleagues(AGENT_ID, {"name": "an"}))

    assert found["people"][0]["description"] == "d" * 200
    assert found["digital_employees"] == [{"name": "Analyst", "role": "r" * 200, "description": "d" * 200}]


async def test_a_row_without_its_person_or_employee_is_neither_shown_nor_counted(loader: AsyncMock) -> None:
    people = [_person(f"An {index}") for index in range(21)]
    employees = [_employee(f"Analyst {index}") for index in range(21)]
    people[0].member = None
    employees[0].target_agent = None
    loader.return_value = (people, employees)

    found = json.loads(await colleagues.find_colleagues(AGENT_ID, {"name": "an"}))

    assert (len(found["people"]), found["more_people"]) == (20, 0)
    assert (len(found["digital_employees"]), found["more_digital_employees"]) == (20, 0)


async def test_no_match_is_answered_in_words_and_is_no_failure(loader: AsyncMock) -> None:
    answer = await colleagues.find_colleagues(AGENT_ID, {"name": "Zoe"})

    loader.assert_awaited_once_with(AGENT_ID, name_part="Zoe")
    with pytest.raises(json.JSONDecodeError):
        json.loads(answer)
    assert not answer.startswith(FAILURE_PREFIXES)
