from uuid import uuid4

import pytest

from app.records.okr_outreach import EffectStep, InflightEffect, OutreachEffects
from app.records.okr_outreach_context import Channel
from app.services.llm.types import ToolPayload
from app.services.okr_outreach_effects import BatchObserver, ResultKind, classify_result
from app.services.oneshot_contract import ToolVerdict
from okr_outreach_builders import MemoryStore, agent_run, ledger, person_run

QUEUED = "✅ Message sent to Helper (OpenClaw agent, currently online). The message has been queued for delivery."
CREATED_ID = "7d9b1f0e-5a53-4c1e-9d0e-3f2a6b8c1d42"


@pytest.mark.parametrize(
    ("tool", "result", "kind"),
    [
        ("send_channel_message", "✅ Message sent to Bob via Slack", ResultKind.CONFIRMED),
        ("send_channel_message", "✅ Successfully sent message to Bob", ResultKind.CONFIRMED),
        ("send_platform_message", "❌ User not found", ResultKind.FAILED),
        ("send_platform_message", "⚠️ Autonomy check failed (x). Operation blocked for safety.", ResultKind.FAILED),
        ("send_platform_message", "⏳ This action requires approval. (Approval ID: 4)", ResultKind.UNCERTAIN),
        (
            "send_message_to_agent",
            "Tool execution error (send_message_to_agent): RuntimeError: boom",
            ResultKind.UNCERTAIN,
        ),
        ("send_message_to_agent", "something nobody documented", ResultKind.UNCERTAIN),
        ("send_message_to_agent", "✅ Message sent", ResultKind.UNCERTAIN),
        ("send_channel_message", "⚠️ Message delivery was not confirmed", ResultKind.UNCERTAIN),
        (
            "create_objective",
            f"Successfully created Objective 'Grow' (ID: {CREATED_ID}, owner=agent)",
            ResultKind.CONFIRMED,
        ),
        ("create_objective", "Failed to create objective: connection lost", ResultKind.UNCERTAIN),
        ("create_objective", "owner_id is required for agent objectives", ResultKind.FAILED),
        ("create_key_result", f"Successfully created Key Result 'Ship' (ID: {CREATED_ID})", ResultKind.CONFIRMED),
        ("create_key_result", "Failed to create key result: timeout", ResultKind.UNCERTAIN),
        ("create_key_result", "target_value must be a number", ResultKind.FAILED),
        ("create_key_result", "Tool execution error (create_key_result): ValueError: x", ResultKind.UNCERTAIN),
    ],
)
def test_tool_results_are_classified_by_what_they_prove(tool: str, result: str, kind: ResultKind):
    # Given a tool and the text it answered with.
    # When the answer is classified.
    judged = classify_result(tool, result)

    # Then only a clear success confirms, a clear refusal fails, and anything an effect may have survived is unknown.
    assert judged.kind is kind


def test_the_id_of_a_created_objective_or_key_result_is_read_from_the_answer():
    created = classify_result("create_objective", f"Successfully created Objective 'Grow' (ID: {CREATED_ID}, owner=x)")
    assert str(created.created_id) == CREATED_ID
    assert classify_result("send_channel_message", "✅ Message sent").created_id is None


async def test_a_reminder_goes_through_the_persons_channel_once():
    # Given a person on an external channel.
    bob, store = person_run("Bob"), MemoryStore()
    observer = BatchObserver([bob], ledger(store))
    arguments: ToolPayload = {"member_name": "Bob", "message": "hi"}

    # When the model sends the reminder and it is confirmed.
    start = await observer.before_tool("send_channel_message", arguments)
    await observer.after_tool("send_channel_message", arguments, "✅ Message sent to Bob via Slack")

    # Then the start was written before the send, the confirmation after it, and a second send is refused.
    assert start.verdict is ToolVerdict.PROCEED
    assert store.begun == [OutreachEffects(inflight=InflightEffect(EffectStep.MESSAGE))]
    assert store.saved == [OutreachEffects(messaged=True)]
    again = await observer.before_tool("send_channel_message", arguments)
    assert (again.verdict, "already" in again.message) == (ToolVerdict.REFUSE, True)
    assert len(store.begun) == 1


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("send_platform_message", {"username": "Bob", "message": "hi"}),
        ("send_channel_message", {"member_name": "Nobody", "message": "hi"}),
        ("send_message_to_agent", {"agent_name": "Bob", "message": "hi"}),
        ("create_objective", {"owner_id": str(uuid4()), "owner_type": "agent"}),
    ],
)
async def test_a_call_that_names_no_target_of_that_tool_is_refused_without_writing_anything(
    tool: str, arguments: ToolPayload
):
    # Given a person on an external channel.
    store = MemoryStore()
    observer = BatchObserver([person_run("Bob")], ledger(store))

    # When the model uses another channel, another name or another kind of target.
    gate = await observer.before_tool(tool, arguments)

    # Then it is refused and nothing was recorded.
    assert gate.verdict is ToolVerdict.REFUSE
    assert store.begun == []


async def test_a_person_on_the_platform_is_reached_by_their_platform_name():
    # Given a person known on the platform only.
    store = MemoryStore()
    observer = BatchObserver([person_run("Bob", Channel.PLATFORM, platform_name="Bobby")], ledger(store))

    # When the model addresses them by their member name and by their platform name.
    by_member_name = await observer.before_tool("send_platform_message", {"username": "Bob", "message": "hi"})
    by_platform_name = await observer.before_tool("send_platform_message", {"username": "Bobby", "message": "hi"})

    # Then only the platform name is accepted.
    assert (by_member_name.verdict, by_platform_name.verdict) == (ToolVerdict.REFUSE, ToolVerdict.PROCEED)


async def test_a_failed_send_may_be_tried_again_but_an_unknown_outcome_may_not():
    # Given two people, the first send failing for sure and the second ending in an unknown outcome.
    ana, ben, store = person_run("Ana"), person_run("Ben"), MemoryStore()
    observer = BatchObserver([ana, ben], ledger(store))
    to_ana: ToolPayload = {"member_name": "Ana", "message": "hi"}
    to_ben: ToolPayload = {"member_name": "Ben", "message": "hi"}

    # When Ana's send fails, Ben's outcome is unknown, and both are tried again.
    _ = await observer.before_tool("send_channel_message", to_ana)
    await observer.after_tool("send_channel_message", to_ana, "❌ Failed to send: no token")
    retry_ana = await observer.before_tool("send_channel_message", to_ana)
    _ = await observer.before_tool("send_channel_message", to_ben)
    await observer.after_tool("send_channel_message", to_ben, "Tool execution error (send_channel_message): X: y")
    retry_ben = await observer.before_tool("send_channel_message", to_ben)

    # Then Ana may retry, her marker was cleared, and Ben's stays so the unknown send is not repeated.
    assert (retry_ana.verdict, retry_ben.verdict) == (ToolVerdict.PROCEED, ToolVerdict.REFUSE)
    assert "unknown" in retry_ben.message
    assert ben.effects.inflight == InflightEffect(EffectStep.MESSAGE)
    assert ana.effects.messaged is False


async def test_two_people_with_one_name_cannot_be_told_apart():
    # Given two people on the same channel with the same name.
    observer = BatchObserver([person_run("Bob"), person_run("Bob")], ledger(MemoryStore()))

    # When the model messages that name.
    gate = await observer.before_tool("send_channel_message", {"member_name": "Bob", "message": "hi"})

    # Then the call is refused as ambiguous.
    assert (gate.verdict, "ambiguous" in gate.message) == (ToolVerdict.REFUSE, True)


async def test_an_agents_objective_and_key_results_are_recorded_once_for_the_intended_owner_and_period():
    # Given a digital employee to ask.
    helper, store = agent_run("Helper"), MemoryStore()
    observer = BatchObserver([helper], ledger(store))
    owner = str(helper.claim.subject_id)
    ask: ToolPayload = {"agent_name": "Helper", "message": "describe your OKRs"}
    objective: ToolPayload = {
        "title": "Grow",
        "owner_type": "agent",
        "owner_id": owner,
        "period_start": "2026-10-01",
        "period_end": "2026-12-31",
    }
    before_ask = await observer.before_tool("create_objective", objective)

    # When it is asked, answers, and its objective and key results are recorded.
    _ = await observer.before_tool("send_message_to_agent", ask)
    await observer.after_tool("send_message_to_agent", ask, QUEUED)
    assert helper.effects.reply == ""
    assert (await observer.before_tool("create_objective", objective)).verdict is ToolVerdict.REFUSE
    # The correlated gateway report wakes a new batch, not this tool result.
    helper.effects = OutreachEffects(messaged=True, reply="Grow; KR: ship 3")
    observer = BatchObserver([helper], ledger(store))
    wrong = [
        replace_args(objective, owner_type="user"),
        replace_args(objective, owner_id=str(uuid4())),
        replace_args(objective, period_start="2026-07-01"),
        {key: value for key, value in objective.items() if key != "period_end"},
    ]
    refused = [(await observer.before_tool("create_objective", arguments)).verdict for arguments in wrong]
    _ = await observer.before_tool("create_objective", objective)
    await observer.after_tool(
        "create_objective", objective, f"Successfully created Objective 'Grow' (ID: {CREATED_ID}, owner=a)"
    )
    second_objective = await observer.before_tool("create_objective", objective)
    kr: ToolPayload = {"objective_id": CREATED_ID, "title": "Ship", "target_value": 3, "unit": "pts"}
    stranger = await observer.before_tool("create_key_result", {**kr, "objective_id": str(uuid4())})
    _ = await observer.before_tool("create_key_result", kr)
    await observer.after_tool(
        "create_key_result", kr, "Successfully created Key Result 'Ship' (ID: " + str(uuid4()) + ")"
    )
    duplicate = await observer.before_tool("create_key_result", {**kr, "title": " ship "})

    # Then the objective waited for the ask, only the intended owner and period were accepted, and nothing repeated.
    assert before_ask.verdict is ToolVerdict.REFUSE
    assert refused == [ToolVerdict.REFUSE] * 4
    assert (second_objective.verdict, stranger.verdict, duplicate.verdict) == (ToolVerdict.REFUSE,) * 3
    assert helper.effects.messaged is True
    assert helper.effects.reply == "Grow; KR: ship 3"
    assert str(helper.effects.objective_id) == CREATED_ID
    assert [item.title for item in helper.effects.key_results] == ["Ship"]


def replace_args(arguments: ToolPayload, **changes: str) -> ToolPayload:
    return {**arguments, **changes}


async def test_a_recovered_agent_continues_from_what_was_recorded():
    # Given an agent whose ask and objective were recorded before a restart.
    objective_id = uuid4()
    recorded = OutreachEffects(messaged=True, reply="KR: ship", objective_id=objective_id)
    helper = agent_run("Helper", effects=recorded)
    observer = BatchObserver([helper], ledger(MemoryStore()))

    # When the model tries to ask and to create the objective again, and then records a key result.
    ask = await observer.before_tool("send_message_to_agent", {"agent_name": "Helper", "message": "again"})
    objective = await observer.before_tool(
        "create_objective",
        {
            "title": "Again",
            "owner_type": "agent",
            "owner_id": str(helper.claim.subject_id),
            "period_start": "2026-10-01",
            "period_end": "2026-12-31",
        },
    )
    key_result = await observer.before_tool(
        "create_key_result", {"objective_id": str(objective_id), "title": "Ship", "target_value": 1}
    )

    # Then neither the ask nor the objective repeats, and the missing key result goes through.
    assert (ask.verdict, objective.verdict, key_result.verdict) == (
        ToolVerdict.REFUSE,
        ToolVerdict.REFUSE,
        ToolVerdict.PROCEED,
    )


async def test_an_arbitrary_long_tool_acknowledgement_is_not_an_employee_reply():
    # Given an ask answered with a very long text.
    helper, store = agent_run("Helper"), MemoryStore()
    observer = BatchObserver([helper], ledger(store))
    ask: ToolPayload = {"agent_name": "Helper", "message": "go"}

    # When it is confirmed.
    _ = await observer.before_tool("send_message_to_agent", ask)
    await observer.after_tool("send_message_to_agent", ask, "✅ " + "x" * 10_000)

    assert helper.effects.reply == ""
    assert store.saved == []


async def test_a_lost_claim_aborts_the_run_before_any_effect_starts():
    # Given a worker whose claim was taken over.
    store = MemoryStore()
    store.holds = False
    observer = BatchObserver([person_run("Bob")], ledger(store))

    # When the model tries to send.
    gate = await observer.before_tool("send_channel_message", {"member_name": "Bob", "message": "hi"})

    # Then the run is aborted and nothing was written.
    assert gate.verdict is ToolVerdict.ABORT
    assert (store.begun, store.saved) == ([], [])


async def test_an_effect_the_ledger_could_not_record_aborts_the_next_call():
    # Given a confirmed send whose confirmation cannot be saved because the claim was lost meanwhile.
    ana, ben, store = person_run("Ana"), person_run("Ben"), MemoryStore()
    observer = BatchObserver([ana, ben], ledger(store))
    to_ana: ToolPayload = {"member_name": "Ana", "message": "hi"}
    _ = await observer.before_tool("send_channel_message", to_ana)
    store.holds = False
    await observer.after_tool("send_channel_message", to_ana, "✅ Message sent to Ana via Slack")

    # When the model carries on with the next person.
    gate = await observer.before_tool("send_channel_message", {"member_name": "Ben", "message": "hi"})

    # Then the run is aborted rather than advancing a claim this worker no longer holds.
    assert gate.verdict is ToolVerdict.ABORT
