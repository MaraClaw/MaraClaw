"""A real gateway handoff must resume manual outreach, not launch another autonomous agent turn."""

from datetime import timedelta
from uuid import UUID

import pytest

from app.dao.agent_dao import agent_dao
from app.dao.chat_dao import chat_session_dao
from app.dao.okr_outreach_dao import okr_outreach_dao as outreach
from app.records.agent import AgentRecord
from app.records.openclaw_dispatch import PreparedOpenClawMessage
from app.services import openclaw_gateway_delivery as delivery, openclaw_routing as routing
from app.services.agent_tool_exec.a2a_context import A2AContext
from app.services.agent_tool_exec.a2a_handlers import _a2a_handle_openclaw
from app.services.agent_tool_exec.delivery_target import delivery_target
from app.services.llm.types import ToolPayload
from app.services.okr_outreach import POLICY, process_batch
from app.services.okr_outreach_effects import BatchObserver, EffectLedger, TargetRun
from app.services.okr_outreach_settlement import decide
from app.services.oneshot_contract import OneshotOutcome, OneshotStatus, ToolVerdict
from broadcast_email_persistence_fixtures import PersistenceDB, broadcast_db
from okr_outreach_builders import NOW, MemoryStore, agent_run, ledger
from okr_outreach_fixtures import agent_subjects, database_now, okr_world, run_for, tracked_agent
from okr_outreach_service_fixtures import ScriptedModel

__all__ = ["broadcast_db"]
ASK: ToolPayload = {"agent_name": "Helper", "message": "Share your 2026 Q4 objectives and key results."}
ANSWER = "Grow our community. KR: ship 3 events."


async def test_queued_is_neither_an_answer_nor_proof_of_completion():
    run = agent_run()
    observer = BatchObserver([run], ledger(MemoryStore()))
    _ = await observer.before_tool("send_message_to_agent", ASK)
    await observer.after_tool(
        "send_message_to_agent", ASK, "✅ Message sent. The message has been queued for delivery."
    )
    attempted = await observer.before_tool(
        "create_objective",
        {
            "title": "Made up",
            "owner_type": "agent",
            "owner_id": str(run.claim.subject_id),
            "period_start": "2026-10-01",
            "period_end": "2026-12-31",
        },
    )
    assert attempted.verdict is ToolVerdict.REFUSE
    assert run.effects.reply == ""
    assert decide(run, OneshotOutcome(OneshotStatus.FINISHED), NOW).state != "done"


@pytest.mark.parametrize("answer", [ANSWER, ANSWER + "x" * 10_000, "", None])
async def test_only_a_bound_employee_answer_wakes_the_batch_after_restart(
    broadcast_db: PersistenceDB, monkeypatch: pytest.MonkeyPatch, answer: str | None
):
    db = broadcast_db
    world = await okr_world(db)
    helper = await tracked_agent(db, world)
    source, target = await agent_dao.get(world.agent_id), await agent_dao.get(helper)
    assert source is not None
    assert target is not None
    assert await outreach.accept(run_for(world), agent_subjects(helper)) == 1
    now = await database_now(db) + timedelta(seconds=1)
    (claim,) = await outreach.claim(POLICY, now=now)
    run = TargetRun(claim, claim.effects, target.name)
    observer = BatchObserver([run], EffectLedger(outreach, lambda: now))
    gate = await observer.before_tool("send_message_to_agent", ASK)

    async def prepare(*, agent: AgentRecord, content: str) -> PreparedOpenClawMessage:
        return PreparedOpenClawMessage(agent, content, "primary", "test-model", "test")

    monkeypatch.setattr(routing, "prepare_openclaw_message", prepare)
    monkeypatch.setattr(routing, "_schedule_inbox_wake", lambda *_: None)
    session = await chat_session_dao.create(
        obj_in={
            "agent_id": source.id,
            "peer_agent_id": target.id,
            "source_channel": "agent",
            "user_id": world.initiator.id,
        }
    )
    ctx = A2AContext(
        source,
        target,
        session,
        source.id,
        world.initiator.id,
        None,
        None,
        "notify",
        str(ASK["message"]),
        "web",
        None,
    )
    with delivery_target.set(gate.delivery):
        ack = await _a2a_handle_openclaw(ctx)
    assert "queued" in ack
    # Process dies here, before after_tool. No polling retry may send another ask.
    await db.restart()
    assert await outreach.claim(POLICY, now=now + timedelta(seconds=5)) == []
    message = await db.admin.fetchval("SELECT id FROM gateway_messages")
    assert isinstance(message, UUID)
    if answer is not None:
        assert await delivery.record_report(target, message, answer) is not None
        assert await delivery.record_report(target, message, "different") is None
    later = now + timedelta(hours=2)
    (recovered,) = await outreach.claim(POLICY, now=later)
    assert recovered.effects.messaged
    assert recovered.effects.reply == (answer or "")[:2000]
    assert recovered.attempts == 1
    model = ScriptedModel(())
    await process_batch([recovered], model.deps(later))
    state = await db.admin.fetchval("SELECT state FROM okr_outreach_targets")
    if answer not in (None, ""):
        assert ANSWER in model.tasks[0].prompt
        assert state == "pending"  # Model finish without objective/KRs is not success.
    else:
        assert model.tasks == []
        assert state == "unresolved"
    if answer is None:
        assert await delivery.record_report(target, message, "too late") is not None
    assert await db.admin.fetchval("SELECT count(*) FROM gateway_messages") == 1
    assert await db.admin.fetchval("SELECT count(*) FROM gateway_report_deliveries") == 0
