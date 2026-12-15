from datetime import UTC, date, datetime
from uuid import uuid4

import pytest

from app.records.okr_outreach import OutreachEffects, RecordedKeyResult
from app.records.okr_outreach_context import (
    Channel,
    CompanyKeyResult,
    CompanyObjective,
    OkrPeriod,
    RecentMessage,
)
from app.services.okr_outreach_plan import MAX_KEY_RESULTS
from app.services.okr_outreach_prompt import MAX_PROMPT_CHARS, ask_message, build_prompt, round_budget
from okr_outreach_builders import agent_run, person_run

PERIOD = OkrPeriod(date(2026, 10, 1), date(2026, 12, 31))
NOON = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def objectives(size: int = 20) -> tuple[CompanyObjective, ...]:
    key_results = tuple(CompanyKeyResult(f"KR{n} " + "k" * size, 9.0, "pts") for n in range(4))
    return tuple(CompanyObjective(f"Objective{n} " + "o" * size, "d" * size, key_results) for n in range(5))


def test_the_prompt_stays_bounded_whatever_the_names_history_and_objectives_are():
    # Given a full batch of targets with enormous names, histories and company objectives.
    huge = "x" * 5000
    history = tuple(RecentMessage("user", huge, NOON) for _ in range(3))
    runs = [person_run(huge, Channel.EXTERNAL, messages=history) for _ in range(3)]
    runs += [agent_run(huge, effects=OutreachEffects(messaged=True, reply=huge)) for _ in range(2)]

    # When the prompt is built.
    prompt = build_prompt(runs, PERIOD, objectives(5000))

    # Then it fits the limit.
    assert len(prompt) <= MAX_PROMPT_CHARS


@pytest.mark.parametrize(("people", "agents", "rounds"), [(0, 1, 9), (2, 0, 7), (3, 2, 21), (5, 0, 13), (0, 5, 33)])
def test_the_round_budget_depends_on_the_batch_alone(people: int, agents: int, rounds: int):
    # Given a batch of that many people and digital employees.
    runs = [person_run(f"P{n}") for n in range(people)] + [agent_run(f"A{n}") for n in range(agents)]

    # When its budget is computed.
    # Then a person costs two rounds, an agent six, and three more cover the finish.
    assert round_budget(runs) == rounds


def test_each_person_is_addressed_through_the_tool_and_recipient_their_channel_takes():
    # Given a person on an external channel and one known on the platform.
    external, platform = person_run("Bob"), person_run("Ben", Channel.PLATFORM, platform_name="Benny")

    # When the prompt is built.
    prompt = build_prompt([external, platform], PERIOD, ())

    # Then each block carries the exact call the observer will accept.
    assert 'send_channel_message(member_name="Bob"' in prompt
    assert 'send_platform_message(username="Benny"' in prompt


def test_recent_history_shows_who_spoke_with_the_time():
    # Given a person's last messages.
    history = (RecentMessage("assistant", "please set OKRs", NOON), RecentMessage("user", "ok, tomorrow", NOON))

    # When the prompt is built.
    prompt = build_prompt([person_run("Bob", messages=history)], PERIOD, ())

    # Then both lines are there, stamped with the time.
    assert "[12-01 12:00] You: please set OKRs" in prompt
    assert "[12-01 12:00] Bob: ok, tomorrow" in prompt


def test_a_fresh_agent_is_asked_and_told_the_owner_and_period_to_record_against():
    # Given a digital employee that has not been asked.
    helper = agent_run("Helper")

    # When the prompt is built.
    prompt = build_prompt([helper], PERIOD, ())

    # Then it carries the ask, the owner id and the period dates verbatim.
    assert ask_message(PERIOD) in prompt
    assert str(helper.claim.subject_id) in prompt
    assert "2026-10-01" in prompt
    assert "2026-12-31" in prompt


def test_a_recovered_agent_is_not_asked_again_and_is_given_what_was_recorded():
    # Given a digital employee whose ask, objective and one key result were recorded before a restart.
    objective_id = uuid4()
    recorded = OutreachEffects(
        messaged=True,
        reply="KR: ship the beta; KR: hire two",
        objective_id=objective_id,
        key_results=(RecordedKeyResult(uuid4(), "Ship the beta"),),
    )

    # When the prompt is built.
    prompt = build_prompt([agent_run("Helper", effects=recorded)], PERIOD, ())

    # Then the ask is gone, and the reply, the objective and the recorded key result are named.
    assert ask_message(PERIOD) not in prompt
    assert "KR: ship the beta; KR: hire two" in prompt
    assert str(objective_id) in prompt
    assert "Ship the beta" in prompt


def test_a_recovered_agent_is_given_one_call_for_each_promised_key_result_still_missing():
    # Given an employee whose reply promised two key results and whose objective already holds the first.
    objective_id = uuid4()
    recorded = OutreachEffects(
        messaged=True,
        reply="Grow; KRs: ship the beta and hire two",
        objective_id=objective_id,
        key_results=(RecordedKeyResult(uuid4(), "Ship the beta"),),
        expected_key_results=("ship the beta", "hire two"),
    )

    # When the prompt is built.
    prompt = build_prompt([agent_run("Helper", effects=recorded)], PERIOD, ())

    # Then the call for the missing one is spelled out with its title, and there is none for the recorded one.
    assert f'create_key_result(objective_id="{objective_id}", title="hire two"' in prompt
    assert 'title="ship the beta"' not in prompt


def test_an_objective_still_to_record_comes_with_the_titles_its_key_results_must_carry():
    # Given an employee whose reply promised two key results and whose objective is not recorded yet.
    promised = OutreachEffects(messaged=True, reply="Grow; KRs: ship and hire", expected_key_results=("ship", "hire"))

    # When the prompt is built.
    prompt = build_prompt([agent_run("Helper", effects=promised)], PERIOD, ())

    # Then each promised title has its call.
    assert all(f'create_key_result(objective_id="<id>", title="{title}"' in prompt for title in ("ship", "hire"))


def test_a_promise_of_many_long_key_results_cannot_grow_the_prompt():
    # Given a full batch of employees, each with a promise of fifty key results of five hundred characters.
    promised = OutreachEffects(
        messaged=True,
        reply="x" * 5000,
        objective_id=uuid4(),
        expected_key_results=tuple(f"{number} " + "k" * 500 for number in range(50)),
    )
    runs = [agent_run(f"A{number}", effects=promised) for number in range(5)]

    # When the prompt is built.
    prompt = build_prompt(runs, PERIOD, objectives(5000))

    # Then it fits the limit, with no more than the allowed key results asked for each employee.
    assert len(prompt) <= MAX_PROMPT_CHARS
    assert prompt.count('create_key_result(objective_id="') <= len(runs) * MAX_KEY_RESULTS


def test_the_company_objectives_come_with_their_key_results():
    # Given company objectives.
    # When the prompt is built.
    prompt = build_prompt([person_run("Bob")], PERIOD, objectives(3))

    # Then every objective and key result title is there.
    assert all(f"Objective{n} " in prompt for n in range(5))
    assert all(f"KR{n} " in prompt for n in range(4))
