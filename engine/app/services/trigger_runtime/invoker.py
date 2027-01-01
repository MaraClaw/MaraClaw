"""Trigger invocation and delivery orchestration."""

from __future__ import annotations

import json as _json
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from typing import TypedDict

from app.config import get_settings
from app.core.domain.okr import MemberType
from app.core.json_types import json_as_str, json_as_str_or, json_object_from, mapping_from_row
from app.core.logging import logger
from app.dao.chat_dao import chat_message_dao, chat_session_dao
from app.dao.llm_dao import llm_model_dao
from app.dao.participant_dao import participant_dao
from app.db.session import connection_ctx
from app.records.agent import AgentRecord
from app.records.trigger import AgentTriggerRecord
from app.schemas.chat_wire import ChatEventType
from app.services.agent_work_eligibility import load_agent_for_new_work
from app.services.llm.base import ToolCallbackData
from app.services.llm.turn import TurnContext
from app.services.llm.types import OpenAIMessage
from app.services.okr_report_failure import ReportTooLongError
from app.services.trigger_runtime import (
    LEASE_LOST_ERROR,
    RUN_TIMEOUT_ERROR,
    ExecutionLeaseHold,
    ExecutionLeaseLostError,
    ExecutionRunTimeoutError,
    hold_trigger_execution_leases,
    mark_trigger_executions_completed,
    mark_trigger_executions_failed,
    mark_trigger_executions_retry,
    trigger_execution_leases,
)
from app.services.trigger_runtime.okr import CollectionUnresolvedError, is_okr_firing, run_okr_firing


class TriggerDeliveryTarget(TypedDict):
    kind: str
    session_id: str
    owner_user_id: str
    source_channel: str


async def resolve_trigger_delivery_target(
    agent: AgentRecord, triggers: list[AgentTriggerRecord], guard: Callable[[], None] | None = None
) -> TriggerDeliveryTarget | None:
    from app.services.chat_session_service import ensure_primary_platform_session

    for trigger in triggers:
        cfg = mapping_from_row(trigger.config)
        a2a_sid = json_as_str(cfg.get("_a2a_session_id"))
        if a2a_sid not in (None, ""):
            try:
                session = await chat_session_dao.get(uuid.UUID(a2a_sid))
                if not session:
                    return None
                return {
                    "kind": "session",
                    "session_id": str(session.id),
                    "owner_user_id": str(session.user_id),
                    "source_channel": session.source_channel,
                }
            except ExecutionLeaseLostError:
                raise
            except Exception:
                return None

    origin_cfg: Mapping[str, object] | None = None
    for trigger in triggers:
        cfg = mapping_from_row(trigger.config)
        if cfg.get("_origin_session_id") or cfg.get("_origin_user_id"):
            origin_cfg = cfg
            break
    if origin_cfg is None or not origin_cfg:
        return None

    origin_source_channel = json_as_str(origin_cfg.get("_origin_source_channel"))
    origin_session_id = json_as_str(origin_cfg.get("_origin_session_id"))
    origin_user_id = json_as_str(origin_cfg.get("_origin_user_id"))

    if origin_source_channel == "agent" and origin_session_id not in (None, ""):
        try:
            session = await chat_session_dao.get(uuid.UUID(origin_session_id))
            if not session:
                return None
            return {
                "kind": "session",
                "session_id": str(session.id),
                "owner_user_id": str(session.user_id),
                "source_channel": "agent",
            }
        except ExecutionLeaseLostError:
            raise
        except Exception:
            return None

    if origin_source_channel != "trigger" and origin_user_id not in (None, ""):
        try:
            primary = await ensure_primary_platform_session(agent.id, uuid.UUID(origin_user_id), guard=guard)
            return {
                "kind": "primary_user_session",
                "session_id": str(primary.id),
                "owner_user_id": str(primary.user_id),
                "source_channel": primary.source_channel,
            }
        except ExecutionLeaseLostError:
            raise
        except Exception:
            return None

    return None


async def invoke_agent_for_triggers(agent_id: uuid.UUID, triggers: list[AgentTriggerRecord]) -> None:
    """Run one invocation within its run budget; a spent budget fails the still-owned rows while they renew.

    The deterministic OKR firings run first and never reach the model. One that fails is queued again on the
    execution retry schedule, unless no retry can complete it, which fails it: a collection settled its recipients
    with failures that cannot be retried, or a report is too long for every model. The rest settles as before.
    """
    leases = trigger_execution_leases(triggers)
    okr_firings = [trigger for trigger in triggers if is_okr_firing(trigger)]
    model_triggers = [trigger for trigger in triggers if not is_okr_firing(trigger)]
    try:
        async with hold_trigger_execution_leases(leases) as hold:
            try:
                async with hold.within_budget(get_settings().TRIGGER_RUN_BUDGET_SECONDS):
                    okr_outcomes = await _run_okr_firings(okr_firings, hold)
                    error_text = (
                        await _run_trigger_invocation(agent_id, model_triggers, hold) if model_triggers else None
                    )
            except ExecutionRunTimeoutError as exc:
                logger.warning(f"Agent {agent_id} trigger invocation stopped: {exc.reason}")
                _ = await hold.settle(partial(mark_trigger_executions_failed, leases, RUN_TIMEOUT_ERROR))
                return
    except ExecutionLeaseLostError as exc:
        logger.warning(f"Agent {agent_id} stopped after execution lease loss: {exc.reason}")
        _ = await mark_trigger_executions_failed(leases, LEASE_LOST_ERROR)
        return
    for firing, okr_error in okr_outcomes.retry:
        _ = await mark_trigger_executions_retry(trigger_execution_leases([firing]), okr_error)
    for firing, okr_error in okr_outcomes.unresolved:
        _ = await mark_trigger_executions_failed(trigger_execution_leases([firing]), okr_error)
    if error_text is None:
        _ = await mark_trigger_executions_completed(
            trigger_execution_leases([*okr_outcomes.succeeded, *model_triggers])
        )
    else:
        _ = await mark_trigger_executions_completed(trigger_execution_leases(okr_outcomes.succeeded))
        _ = await mark_trigger_executions_failed(trigger_execution_leases(model_triggers), error_text)


@dataclass(frozen=True, slots=True)
class _OkrOutcomes:
    """How the OKR firings of one invocation settle: complete, queue again with the error, or fail with it."""

    succeeded: list[AgentTriggerRecord]
    retry: list[tuple[AgentTriggerRecord, str]]
    unresolved: list[tuple[AgentTriggerRecord, str]]


async def _run_okr_firings(firings: list[AgentTriggerRecord], hold: ExecutionLeaseHold) -> _OkrOutcomes:
    """Run each OKR firing under the lease and sort it by how its own outcome settles it."""
    outcomes = _OkrOutcomes([], [], [])
    for firing in firings:
        try:
            await hold.confirm()
            hold.ensure_held()
            await run_okr_firing(firing, guard=hold.ensure_held)
        except ExecutionLeaseLostError:
            raise
        except (CollectionUnresolvedError, ReportTooLongError) as exc:
            logger.error(f"OKR firing {firing.id} of agent {firing.agent_id} failed for good: {exc}")
            outcomes.unresolved.append((firing, str(exc)[:2000]))
        except Exception as exc:
            logger.error(f"OKR firing {firing.id} of agent {firing.agent_id} failed: {exc}")
            outcomes.retry.append((firing, str(exc)[:2000]))
        else:
            outcomes.succeeded.append(firing)
    return outcomes


async def _run_trigger_invocation(
    agent_id: uuid.UUID, triggers: list[AgentTriggerRecord], hold: ExecutionLeaseHold
) -> str | None:
    from app.services.audit_logger import write_audit_log
    from app.services.llm import call_llm

    try:
        agent = await load_agent_for_new_work(agent_id)

        if not agent.primary_model_id:
            logger.warning(f"Agent {agent_id} has no LLM model, skipping trigger invocation")
            return "Agent has no LLM model configured"
        model = await llm_model_dao.get(agent.primary_model_id)
        from app.services.enterprise_llm import model_usable_in_tenant

        if not model or not model_usable_in_tenant(model, getattr(agent, "tenant_id", None)):
            logger.warning(f"Agent {agent_id}'s model is unavailable, skipping trigger invocation")
            return "Agent primary model is unavailable or disabled"

        context_parts: list[str] = []
        trigger_names: list[str] = []
        for t in triggers:
            part = f"Trigger: {t.name} ({t.type})\nReason: {t.reason}"
            if t.name == "biweekly_okr_checkin":
                part += (
                    "\nExecution requirements: First call get_okr_settings to confirm whether OKRs are enabled. "
                    "If enabled, check the company and member OKRs for the current period and proactively remind members who have not set OKRs or whose progress is behind. "
                    "If they are disabled, state that no action is needed and stop."
                )
            if t.focus_ref not in (None, ""):
                part += f"\nRelated Focus: {t.focus_ref}"
            cfg = mapping_from_row(t.config)
            matched_message = json_as_str(cfg.get("_matched_message"))
            if t.type == "on_message" and matched_message not in (None, ""):
                part += f'\nMessage received from {cfg.get("_matched_from", "?")}:\n"{matched_message[:500]}"'
            if t.type == "on_message" and cfg.get("okr_member_id") and cfg.get("okr_report_date"):
                part += (
                    "\nExecution requirements: This event stores a daily-report reply."
                    "\n1. Organize the response into a final daily report of no more than 2,000 words."
                    f'\n2. Immediately call upsert_member_daily_report(report_date="{cfg["okr_report_date"]}", '
                    f'member_type="{cfg.get("okr_member_type", MemberType.USER)}", '
                    f'member_id="{cfg["okr_member_id"]}", content="<organized daily report>").'
                    "\n3. After the tool call succeeds, send a brief confirmation that clearly says the response was received and recorded."
                    "\n4. Do not only acknowledge receipt without calling the tool, and do not store the raw long conversation unchanged as the daily report."
                )
            webhook_payload = json_as_str(cfg.get("_webhook_payload"))
            if t.type == "webhook" and webhook_payload not in (None, ""):
                payload_str = webhook_payload
                if len(payload_str) > 2000:
                    payload_str = payload_str[:2000] + "... (truncated)"
                part += f"\nWebhook Payload:\n{payload_str}"
            context_parts.append(part)
            trigger_names.append(t.name)

        trigger_context = (
            "===== Current Wake Context =====\n"
            f"Wake source: trigger ({'multiple triggers fired simultaneously' if len(triggers) > 1 else 'trigger fired'})\n\n"
            + "\n---\n".join(context_parts)
            + "\n==========================="
        )

        title = f"🤖 Inner Monologue: {', '.join(trigger_names)}"
        agent_participant = await participant_dao.get_by_type_ref("agent", agent_id)
        agent_participant_id = agent_participant.id if agent_participant else None

        hold.ensure_held()
        session = await chat_session_dao.create(
            obj_in={
                "agent_id": agent_id,
                "user_id": agent.creator_id,
                "participant_id": agent_participant_id,
                "source_channel": "trigger",
                "title": title[:200],
            }
        )
        session_id = session.id
        trigger_message: OpenAIMessage = {"role": "user", "content": trigger_context}
        messages = [trigger_message]
        hold.ensure_held()
        _ = await chat_message_dao.insert_message(
            agent_id=agent_id,
            user_id=agent.creator_id,
            role="user",
            content=trigger_context,
            conversation_id=str(session_id),
            participant_id=agent_participant_id,
        )

        collected_content: list[str] = []
        delivered_platform_message_via_tool = False

        async def on_chunk(text: str) -> None:
            collected_content.append(text)

        async def on_tool_call(data: ToolCallbackData) -> None:
            nonlocal delivered_platform_message_via_tool
            try:
                tool_name = data.get("name")
                tool_status = data.get("status")
                if tool_status == "done" and tool_name == "send_platform_message":
                    result_text = str(data.get("result", ""))
                    if result_text.startswith("✅"):
                        delivered_platform_message_via_tool = True

                if tool_status == "running":
                    hold.ensure_held()
                    _ = await chat_message_dao.insert_message(
                        agent_id=agent_id,
                        user_id=agent.creator_id,
                        role="tool_call",
                        content=_json.dumps(
                            {"name": tool_name, "args": data.get("args")}, ensure_ascii=False, default=str
                        ),
                        conversation_id=str(session_id),
                        participant_id=agent_participant_id,
                    )
                elif tool_status == "done":
                    result_str = str(data.get("result", ""))[:2000]
                    hold.ensure_held()
                    _ = await chat_message_dao.insert_message(
                        agent_id=agent_id,
                        user_id=agent.creator_id,
                        role="tool_call",
                        content=_json.dumps({"name": tool_name, "result": result_str}, ensure_ascii=False, default=str),
                        conversation_id=str(session_id),
                        participant_id=agent_participant_id,
                    )
            except ExecutionLeaseLostError:
                raise
            except Exception as e:
                logger.warning(f"Failed to persist tool call for trigger session: {type(e).__name__}")

        from_agent_name: str | None = None
        for t in triggers:
            cfg = mapping_from_row(t.config)
            candidate_name = json_as_str(cfg.get("from_agent_name"))
            if isinstance(candidate_name, str) and candidate_name:
                from_agent_name = candidate_name
                break

        agent = await load_agent_for_new_work(agent_id)
        reply = await call_llm(
            model=model,
            messages=messages,
            agent_name=agent.name,
            role_description=agent.role_description or "",
            agent_id=agent_id,
            user_id=agent.creator_id,
            session_id=str(session_id),
            on_chunk=on_chunk,
            on_tool_call=on_tool_call,
            current_user_name_override=from_agent_name,
            turn=TurnContext(agent=agent, primary_model=model),
            side_effect_guard=hold.ensure_held,
        )

        await hold.confirm()
        hold.ensure_held()
        agent = await load_agent_for_new_work(agent_id)
        final_reply = reply or "".join(collected_content)
        is_a2a_internal = all(t.name == "a2a_wake" for t in triggers)
        notify_owner_user_id: str | None = None
        notify_session_id: str | None = None
        notification: str | None = None

        async with connection_ctx():
            agent_participant = await participant_dao.get_by_type_ref("agent", agent_id)
            hold.ensure_held()
            _ = await chat_message_dao.insert_message(
                agent_id=agent_id,
                user_id=agent.creator_id,
                role="assistant",
                content=final_reply,
                conversation_id=str(session_id),
                participant_id=agent_participant.id if agent_participant else None,
            )

        for t in triggers:
            a2a_sid = json_as_str((t.config or {}).get("_a2a_session_id"))
            if not (a2a_sid not in (None, "") and final_reply):
                continue
            try:
                async with connection_ctx():
                    participant = await participant_dao.get_by_type_ref("agent", agent_id)
                    hold.ensure_held()
                    _ = await chat_message_dao.insert_message(
                        agent_id=agent_id,
                        user_id=agent.creator_id,
                        role="assistant",
                        content=final_reply,
                        conversation_id=a2a_sid,
                        participant_id=participant.id if participant else None,
                    )
                    chat_session = await chat_session_dao.get(uuid.UUID(a2a_sid))
                    if chat_session:
                        hold.ensure_held()
                        _ = await chat_session_dao.update(
                            db_obj=chat_session,
                            obj_in={"last_message_at": datetime.now(UTC)},
                        )
            except ExecutionLeaseLostError:
                raise
            except Exception as e:
                logger.warning(f"[A2A] Failed to save reply to A2A session {a2a_sid}: {type(e).__name__}")
            break

        hold.ensure_held()
        delivery_target = (
            None if is_a2a_internal else await resolve_trigger_delivery_target(agent, triggers, guard=hold.ensure_held)
        )

        if final_reply and delivery_target and not delivered_platform_message_via_tool:
            try:
                trigger_reasons: list[str] = []
                for t in triggers:
                    summary_value = json_as_str_or(json_object_from(t.config).get("_notification_summary"))
                    ns = summary_value.strip()
                    if ns:
                        trigger_reasons.append(ns)
                    else:
                        r = (t.reason or "").strip()
                        if r and len(r) <= 80:
                            trigger_reasons.append(r)
                        elif r:
                            trigger_reasons.append(r[:77] + "...")
                summary = trigger_reasons[0] if trigger_reasons else "There is a new event to process"
                notification = f"⚡ {summary}\n\n{final_reply}"
                notify_session_id = delivery_target["session_id"]
                notify_owner_user_id = delivery_target.get("owner_user_id")

                async with connection_ctx():
                    hold.ensure_held()
                    _ = await chat_message_dao.insert_message(
                        agent_id=agent_id,
                        user_id=agent.creator_id,
                        role="assistant",
                        content=notification,
                        conversation_id=notify_session_id,
                    )
                    session_row = await chat_session_dao.get(uuid.UUID(notify_session_id))
                    if session_row:
                        hold.ensure_held()
                        _ = await chat_session_dao.update(
                            db_obj=session_row,
                            obj_in={"last_message_at": datetime.now(UTC)},
                        )
                    if notify_owner_user_id:
                        from app.api.websocket import maybe_mark_session_read_for_active_viewer

                        hold.ensure_held()
                        _ = await maybe_mark_session_read_for_active_viewer(
                            agent_id=agent_id,
                            session_id=notify_session_id,
                            user_id=uuid.UUID(notify_owner_user_id),
                            guard=hold.ensure_held,
                        )
            except ExecutionLeaseLostError:
                raise
            except Exception as e:
                logger.error(f"Failed to persist trigger delivery: {type(e).__name__}")
                notification = None
                notify_session_id = None
                notify_owner_user_id = None

        if (
            notification not in (None, "")
            and notify_session_id not in (None, "")
            and notify_owner_user_id not in (None, "")
        ):
            try:
                from app.api.websocket import manager as ws_manager

                hold.ensure_held()
                await ws_manager.send_to_user(
                    str(agent_id),
                    notify_owner_user_id,
                    {
                        "type": ChatEventType.TRIGGER_NOTIFICATION,
                        "content": notification,
                        "triggers": [t.name for t in triggers],
                        "session_id": notify_session_id,
                    },
                )
            except ExecutionLeaseLostError:
                raise
            except Exception as e:
                logger.error(f"Failed to push trigger result to WebSocket: {type(e).__name__}")

        hold.ensure_held()
        await write_audit_log(
            "trigger_fired",
            {"agent_name": agent.name, "triggers": [{"name": t.name, "type": t.type} for t in triggers]},
            agent_id=agent_id,
        )

        return None
    except ExecutionLeaseLostError:
        raise
    except Exception as e:
        logger.error(f"Failed to invoke agent {agent_id} for triggers: {e}")
        import traceback

        traceback.print_exc()
        return str(e)[:2000]
