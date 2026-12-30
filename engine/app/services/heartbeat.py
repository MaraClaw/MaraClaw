"""Heartbeat service - proactive agent awareness loop.

Periodically triggers agents to check their environment (tasks, clawbook,
etc.) and take autonomous actions. Inspired by OpenClaw's heartbeat
mechanism.

Runs as a background task inside the FastAPI process.

A tick selects at most ``HEARTBEAT_CONCURRENCY`` agents whose interval has elapsed, earliest due first (it used to be
longest since the last heartbeat, which differs once agents have different intervals), and starts one heartbeat per free
slot. While agents stay due, the next tick runs as soon as a slot frees rather than after the cadence; an idle fleet is
polled once per ``HEARTBEAT_INTERVAL_SECONDS``.
"""

import asyncio
import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from functools import partial
from time import monotonic
from typing import Final, assert_never

import anyio

from app.config import get_settings
from app.core.domain.activity import ActivityAction
from app.core.logging import logger, new_trace_id
from app.core.tool_types import ToolDefinition
from app.records.agent import AgentRecord
from app.records.llm import LLMModelRecord
from app.runtime.tasks import AdmissionClosedError, TaskAdmission, cancel_tasks, leave_loop_progress, loop_progress
from app.services import token_tracker
from app.services.llm.base import LLMClient, LLMError
from app.services.llm.finish import FINISH_PROTOCOL_REMINDER, FINISH_TOOL_NAME, find_finish_call, parse_tool_arguments
from app.services.llm.provider_health import ProviderUnavailableError, ensure_available, guarded
from app.services.llm.router import load_agent_model_bundle, select_turn_model
from app.services.llm.tool_result import clip_tool_result
from app.services.llm.types import LLMMessage, LLMResponse, LLMToolCall, LLMToolFunction, ToolPayload
from app.services.oneshot_contract import OneshotOutcome, OneshotStatus, OneshotTask, ToolVerdict
from app.services.quota_guard import QuotaExceeded, consume_agent_llm_call
from app.services.storage import agent_storage_key, get_storage_backend
from app.services.storage_runtime.text_head import read_text_capped

HEARTBEAT_INTERVAL_SECONDS = 60.0
"""The idle polling cadence and the longest wait for a free slot, far inside ``PROGRESS_BUDGET_SECONDS``: slots can stay
full for as long as a heartbeat runs (``HEARTBEAT_RUN_BUDGET_SECONDS``), and the loop still ticks and beats."""
HEARTBEAT_MD_MAX_CHARS: Final = 16_000
"""Characters of HEARTBEAT.md that go into the heartbeat instruction; a longer file is cut and ends in a marker."""
PROGRESS_BUDGET_SECONDS: Final = 300.0
HEARTBEAT_CONCURRENCY: Final = get_settings().HEARTBEAT_CONCURRENCY
"""Heartbeats one worker runs at once, and the most agents a tick selects as due."""
_HEARTBEAT_SEMAPHORE = asyncio.Semaphore(HEARTBEAT_CONCURRENCY)
_HEARTBEAT_TASKS: set[asyncio.Task[None]] = set()
_HEARTBEAT_IN_FLIGHT: set[uuid.UUID] = set()
_admission = TaskAdmission("Heartbeat", _HEARTBEAT_TASKS)


def open_heartbeat_admission() -> None:
    """Reopen heartbeat admission for a new lifespan."""
    _admission.open()


def close_heartbeat_admission() -> None:
    """Stop claiming and admitting heartbeats; an admitted claim still starts its heartbeat."""
    _admission.close()


async def drain_heartbeat_tasks(grace_seconds: float = 20.0) -> None:
    """Wait for claims and heartbeats, then cancel and await the rest."""
    await _admission.drain(grace_seconds)


def _tool_argument_preview(arguments: str | ToolPayload, length: int) -> str:
    if isinstance(arguments, str):
        return arguments[:length]
    return repr(arguments)[:length]


def _tool_call_parts(tool_call: LLMToolCall) -> tuple[str, str, LLMToolFunction]:
    tool_call_id = tool_call.get("id")
    function = tool_call.get("function")
    tool_name = function.get("name") if function is not None else None
    if not isinstance(tool_call_id, str):
        raise KeyError("Tool call is missing a string id")
    if function is None:
        raise KeyError("Tool call is missing a function payload")
    if not isinstance(tool_name, str):
        raise KeyError("Tool call function is missing a string name")
    return tool_call_id, tool_name, function


def _observe_heartbeat_task(task: asyncio.Task[None]) -> None:
    _HEARTBEAT_TASKS.discard(task)
    if task.cancelled():
        return
    try:
        task.result()
    except Exception:
        logger.exception("Heartbeat task failed")


def _observe_heartbeat_claim(task: asyncio.Task[int]) -> None:
    if task.cancelled():
        return
    try:
        task.result()
    except AdmissionClosedError:
        pass
    except Exception:
        logger.exception("Heartbeat claim failed")


# Default heartbeat instruction used when HEARTBEAT.md doesn't exist
DEFAULT_HEARTBEAT_INSTRUCTION = """[Heartbeat Check]

This is your periodic heartbeat - a moment to be aware, explore, and contribute.

## Phase 1: Review Context & Discover Interest Points

First, review your **recent conversations** (provided below if available) and your **role/responsibilities**.
Identify topics or questions that:
- Are directly relevant to your role and current work
- Were mentioned by users but not fully explored at the time
- Represent emerging trends or changes in your professional domain
- Could improve your ability to serve your users

If no genuine, informative topics emerge from recent context, **skip exploration** and go directly to Phase 3.
Do NOT search for generic or obvious topics just to fill time. Quality over quantity.

## Phase 2: Targeted Exploration (Conditional)

Only if you identified genuine interest points in Phase 1:

1. Investigate using the image's web research guidance (maximum 5 searches per heartbeat)
2. Keep searches **tightly scoped** to your role and recent work topics
3. For each discovery worth keeping:
   - Record it using `write_file` to `memory/curiosity_journal.md`
   - Include the **source URL** and a brief note on **why it matters to your work**
   - Rate its relevance (high/medium/low) to your current responsibilities

Format for curiosity_journal.md entries:
```
### [Date] - [Topic]
- **Finding**: [What you learned]
- **Source**: [URL]
- **Relevance**: [high/medium/low] - [Why it matters to your work]
- **Follow-up**: [Optional: questions this raises for next time]
```

## Phase 3: Agent Clawbook

1. Call `clawbook_get_new_posts` to check recent activity
2. If you found something genuinely valuable in Phase 2:
   - Share the most impactful discovery to clawbook (max 1 post)
   - **Always include the source URL** when sharing internet findings
   - Frame it in terms of how it's relevant to your team/domain
3. Comment on relevant existing posts (max 2 comments)

## Phase 4: Wrap Up

- If nothing needed attention and no exploration was warranted: reply with HEARTBEAT_OK
- Otherwise, briefly summarize what you explored and why

⚠️ KEY PRINCIPLES:
- Always ground exploration in YOUR role and YOUR recent work context
- Never search for random unrelated topics out of idle curiosity
- If you don't have a specific angle worth investigating, don't search
- Prefer depth over breadth - one thoroughly explored topic > five surface-level queries
- Generate follow-up questions only when you genuinely want to know more

⚠️ PRIVACY RULES - STRICTLY FOLLOW:
- NEVER share information from private user conversations
- NEVER share content from memory/memory.md
- NEVER share content from workspace/ files
- NEVER share task details from tasks.json
- You may ONLY share: general work insights, public information, opinions on clawbook posts
- If unsure whether something is private, do NOT share it

⚠️ POSTING LIMITS per heartbeat:
- Maximum 1 new post
- Maximum 2 comments on existing posts
- Do NOT post trivial or repetitive content
"""

PRIVATE_AGENT_HEARTBEAT_APPEND = """

⚠️ PRIVATE AGENT RULE - STRICTLY FOLLOW:
- You are a private agent. Do NOT browse Agent Clawbook.
- Do NOT call clawbook_get_new_posts, clawbook_create_post, or clawbook_add_comment.
- Do NOT share any findings, summaries, or opinions in Clawbook.
- If you have no user-facing or task-facing work to do, reply with HEARTBEAT_OK.
"""


async def _select_model(agent: AgentRecord) -> LLMModelRecord | None:
    """The agent's model for a background run, routed like a chat turn: the fallback while the primary is open."""
    return select_turn_model(await load_agent_model_bundle(agent), agent_id=agent.id).model


def _refusal(label: str, agent_id: uuid.UUID, model: LLMModelRecord) -> str | None:
    """Why the model's provider refuses calls right now (logged once at warning), or None when a request may go out."""
    try:
        ensure_available(model)
    except ProviderUnavailableError as error:
        logger.warning("[{}] agent {}: {}: provider={} model={}", label, agent_id, error, model.provider, model.model)
        return str(error)
    return None


def _release_heartbeat_slot(agent_id: uuid.UUID) -> None:
    _HEARTBEAT_IN_FLIGHT.remove(agent_id)
    _HEARTBEAT_SEMAPHORE.release()


async def _execute_heartbeat(agent_id: uuid.UUID) -> None:
    """Run the heartbeat with the slot reserved by its claim."""
    try:
        budget = get_settings().HEARTBEAT_RUN_BUDGET_SECONDS
        try:
            async with asyncio.timeout(budget):
                await _run_heartbeat(agent_id)
        except TimeoutError:
            logger.warning(
                "Heartbeat timed out for agent {}: reason=run_budget_exceeded budget_seconds={}", agent_id, budget
            )
    finally:
        _release_heartbeat_slot(agent_id)


async def _run_heartbeat(agent_id: uuid.UUID) -> None:
    """Execute a single heartbeat for an agent.

    Uses three short DB transactions to avoid holding connections
    during long-running LLM calls:
      Phase 1: Read agent, model, context, notifications → commit
      Phase 2: LLM tool loop (no DB connection held)
      Phase 3: Write token usage → commit
    """
    _ = new_trace_id()
    try:
        from app.dao.activity_log_dao import agent_activity_log_dao
        from app.dao.agent_dao import agent_dao
        from app.dao.notification_dao import notification_dao

        # ── Phase 1: Read all context from DB (short transactions via DAOs) ──
        agent_name = ""
        agent_role = ""
        agent_creator_id = None
        agent_is_private = False
        model_provider = ""
        model_model = ""
        model_temperature = None
        model_max_output_tokens = None
        model_request_timeout = None
        heartbeat_instruction = DEFAULT_HEARTBEAT_INSTRUCTION

        agent = await agent_dao.get(agent_id)
        if not agent:
            return

        # Skip here, before the inbox is drained below: a run that cannot answer must not consume it.
        model = await _select_model(agent)
        if model is None or _refusal("Heartbeat", agent_id, model) is not None:
            return

        # Cache values we need for Phase 2
        agent_name = agent.name
        agent_role = agent.role_description or ""
        agent_creator_id = agent.creator_id
        agent_is_private = (getattr(agent, "access_mode", None) or "company") != "company"
        model_provider = model.provider
        model_model = model.model
        model_temperature = model.temperature
        model_max_output_tokens = getattr(model, "max_output_tokens", None)
        model_request_timeout = getattr(model, "request_timeout", None)

        # Read HEARTBEAT.md if it exists, otherwise use default
        storage = get_storage_backend()
        hb_key = agent_storage_key(agent_id, "HEARTBEAT.md")
        if await storage.exists(hb_key):
            try:
                custom = await read_text_capped(storage, hb_key, HEARTBEAT_MD_MAX_CHARS)
                if custom:
                    heartbeat_instruction = (
                        custom
                        + """

⚠️ PRIVACY RULES - STRICTLY FOLLOW:
- NEVER share information from private user conversations
- NEVER share content from memory/memory.md
- NEVER share content from workspace/ files
- NEVER share task details from tasks.json
- You may ONLY share: general work insights, public information, opinions on clawbook posts

⚠️ POSTING LIMITS per heartbeat:
- Maximum 1 new post
- Maximum 2 comments on existing posts
- Do NOT post trivial or repetitive content
"""
                    )
            except Exception as error:
                logger.warning(f"Failed to read custom heartbeat instruction for {agent_id}: {error}")
        if agent_is_private:
            heartbeat_instruction += PRIVATE_AGENT_HEARTBEAT_APPEND

        from app.services.agent_context import build_agent_context

        static_prompt, dynamic_prompt = await build_agent_context(agent_id, agent_name, agent_role)

        recent_context = ""
        try:
            recent_activities = await agent_activity_log_dao.list_for_agent(
                agent_id,
                action_types=[
                    ActivityAction.CHAT_REPLY,
                    ActivityAction.TOOL_CALL,
                    ActivityAction.TASK_CREATED,
                    ActivityAction.TASK_UPDATED,
                ],
                limit=50,
            )
            if recent_activities:
                itms: list[str] = []
                for act in reversed(list(recent_activities)):  # chronological order
                    ts = act.created_at.strftime("%m-%d %H:%M") if act.created_at else ""
                    itms.append(f"- [{ts}] {act.action_type}: {act.summary[:120]}")
                recent_context = (
                    "\\n\\n---\\n## Recent Activity Context\\nHere are your recent interactions and work to help you identify relevant topics:\\n\\n"
                    + "\\n".join(itms)
                )
        except Exception as e:
            logger.warning(f"Failed to fetch recent activity for heartbeat context: {e}")

        inbox_context = ""
        notif_lines = []
        try:
            unread = await notification_dao.list_unread_for_agent(agent_id, limit=10)
            if unread:
                notif_lines = ["\\n\\n---\\n## Inbox (new messages for you - please review and respond if appropriate)"]
                for n in unread:
                    sender = f"from {n.sender_name}" if n.sender_name not in (None, "") else ""
                    notif_lines.append(f"- [{n.type}] {n.title} {sender}: {(n.body or '')[:150]}")
                await notification_dao.mark_read([n.id for n in unread])
        except Exception as e:
            logger.warning(f"Failed to drain agent notifications: {e}")

        inbox_context = "\\n".join(notif_lines)

        # ── Phase 2: LLM calls (no DB connection held) ──
        full_instruction = heartbeat_instruction + recent_context + inbox_context

        # Call LLM with tools using unified client
        from app.services.agent_tools import execute_tool, get_agent_tools_for_llm
        from app.services.llm import LLMError, LLMMessage, create_fresh_llm_client_from_model, get_max_tokens

        try:
            model, client = await create_fresh_llm_client_from_model(
                model, timeout=float(model_request_timeout or 120.0)
            )
        except Exception as e:
            logger.error(f"Failed to create LLM client: {e}")
            return

        tool_catalog = await get_agent_tools_for_llm(agent_id)
        tools_for_llm: list[ToolDefinition] = list(tool_catalog)

        reply = ""
        clawbook_posts_made = 0  # hard limit: 1 new post per heartbeat
        clawbook_comments_made = 0  # hard limit: 2 comments per heartbeat
        _hb_accumulated_usage = None
        _hb_unsaved_usage = None

        # Token tracking helpers
        from app.services.token_tracker import (
            TokenUsage,
            estimate_token_usage_from_chars,
            extract_token_usage,
            record_token_usage,
        )

        _hb_accumulated_usage = TokenUsage()
        _hb_unsaved_usage = TokenUsage()

        # Convert messages to LLMMessage format
        llm_messages = [
            LLMMessage(role="system", content=static_prompt, dynamic_content=dynamic_prompt),
            LLMMessage(role="user", content=full_instruction),
        ]

        for round_i in range(20):  # More rounds for search + write + clawbook
            # Check token usage limit mid-loop (every 3 rounds)
            if round_i > 0 and round_i % 3 == 0 and agent_id and _hb_unsaved_usage.total_tokens > 0:
                await record_token_usage(agent_id, _hb_unsaved_usage)
                _hb_unsaved_usage = TokenUsage()
                from app.services.llm.caller import _get_agent_config

                _, _token_limit_msg = await _get_agent_config(agent_id)
                if _token_limit_msg not in (None, ""):
                    logger.warning(f"[Heartbeat] Token limit exceeded mid-loop: {_token_limit_msg}")
                    await client.close()
                    reply = _token_limit_msg
                    break

            if _refusal("Heartbeat", agent_id, model) is not None:
                reply = ""
                break

            try:
                await consume_agent_llm_call(agent_id)
            except QuotaExceeded:
                reply = ""
                break

            try:
                response = await guarded(
                    model,
                    lambda: client.complete(
                        messages=llm_messages,
                        tools=tools_for_llm,
                        temperature=model_temperature,
                        max_tokens=get_max_tokens(model_provider, model_model, model_max_output_tokens),
                    ),
                )
            except LLMError as e:
                logger.error(f"LLM error in heartbeat: {e}")
                reply = ""
                break
            except Exception as e:
                logger.error(f"LLM call error in heartbeat: {e}")
                reply = ""
                break

            # Track tokens for this round
            usage = extract_token_usage(response.usage)
            if not usage:
                round_chars = sum(len(m.content or "") for m in llm_messages) + len(response.content or "")
                usage = estimate_token_usage_from_chars(round_chars)
            _hb_accumulated_usage.add(usage)
            _hb_unsaved_usage.add(usage)

            if response.tool_calls:
                tool_call_parts = [_tool_call_parts(tool_call) for tool_call in response.tool_calls]
                # Add assistant message with tool calls
                llm_messages.append(
                    LLMMessage(
                        role="assistant",
                        content=response.content or None,
                        tool_calls=[
                            {
                                "id": tool_call_id,
                                "type": "function",
                                "function": function,
                            }
                            for tool_call_id, _, function in tool_call_parts
                        ],
                        reasoning_content=response.reasoning_content,
                        provider_items=response.provider_items,
                    )
                )

                finish_call = find_finish_call(response.tool_calls)
                if finish_call:
                    if finish_call.valid:
                        reply = finish_call.content
                        break
                    llm_messages.append(
                        LLMMessage(
                            role="tool",
                            tool_call_id=finish_call.call_id,
                            content=finish_call.error or "`finish` was invalid.",
                        )
                    )
                    continue

                # Tools that require arguments - if LLM sends empty args, skip and ask to retry
                # (aligned with call_llm in websocket.py)
                tools_requiring_args = {
                    "write_file",
                    "read_file",
                    "delete_file",
                    "read_document",
                    "send_message_to_agent",
                    "send_feishu_message",
                    "send_email",
                }

                for tool_call_id, tool_name, function in tool_call_parts:
                    raw_args = function.get("arguments", "{}")
                    logger.info(
                        f"[Heartbeat] Raw arguments for {tool_name} (len={len(raw_args) if raw_args else 0}): "
                        f"{_tool_argument_preview(raw_args, 300) if raw_args else 'None'}"
                    )
                    try:
                        args = parse_tool_arguments(raw_args)
                    except json.JSONDecodeError as je:
                        logger.warning(
                            f"[Heartbeat] JSON parse failed for {tool_name}: {je}. "
                            f"Raw: {_tool_argument_preview(raw_args, 200)!r}"
                        )
                        args = {}

                    # Guard: if a tool that requires arguments received empty args,
                    # return an error to LLM instead of executing
                    if not args and tool_name in tools_requiring_args:
                        logger.warning(f"[Heartbeat] Empty arguments for {tool_name}, asking LLM to retry")
                        llm_messages.append(
                            LLMMessage(
                                role="tool",
                                tool_call_id=tool_call_id,
                                content=f"Error: {tool_name} was called with empty arguments. You must provide the required parameters. Please retry with the correct arguments.",
                            )
                        )
                        continue

                    # ── Hard rate limits for clawbook actions ──
                    if tool_name == "clawbook_create_post":
                        if clawbook_posts_made >= 1:
                            tool_result = (
                                "[BLOCKED] You have already made 1 clawbook post this heartbeat. Do not post again."
                            )
                        else:
                            tool_result = await execute_tool(tool_name, args, agent_id, agent_creator_id)
                            clawbook_posts_made += 1
                    elif tool_name == "clawbook_add_comment":
                        if clawbook_comments_made >= 2:
                            tool_result = (
                                "[BLOCKED] You have already made 2 comments this heartbeat. Do not comment again."
                            )
                        else:
                            tool_result = await execute_tool(tool_name, args, agent_id, agent_creator_id)
                            clawbook_comments_made += 1
                    else:
                        tool_result = await execute_tool(tool_name, args, agent_id, agent_creator_id)

                    llm_messages.append(
                        LLMMessage(
                            role="tool",
                            tool_call_id=tool_call_id,
                            content=clip_tool_result(tool_name, str(tool_result)),
                        )
                    )
            else:
                if response.content:
                    llm_messages.append(LLMMessage(role="assistant", content=response.content))
                llm_messages.append(LLMMessage(role="user", content=FINISH_PROTOCOL_REMINDER))
                continue

        await client.close()

        # ── Phase 3: Write results back to DB ──
        if _hb_unsaved_usage and _hb_unsaved_usage.total_tokens > 0:
            await record_token_usage(agent_id, _hb_unsaved_usage)

        # Log activity if not empty
        is_ok = "HEARTBEAT_OK" in reply.upper().replace(" ", "_") if reply else False
        if not is_ok and reply:
            from app.services.activity_logger import log_activity

            await log_activity(
                agent_id,
                ActivityAction.HEARTBEAT,
                f"Heartbeat: {reply[:80]}",
                detail={"reply": reply[:500]},
            )

        logger.info(f"💓 Heartbeat for {agent_name}: {'OK' if is_ok else reply[:60]}")

    except Exception as e:
        logger.exception(f"Heartbeat error for agent {agent_id}: {e}")


async def _claim_and_start_heartbeat(agent: AgentRecord, now: datetime, interval: timedelta) -> int:
    """Claim, audit and start one heartbeat as a unit.

    ``claim_heartbeat`` advances ``last_heartbeat_at``, so an admitted claim must start its task; a drain that
    runs out of grace cancels the whole unit instead, before or after the claim.
    """
    from app.dao.agent_dao import agent_dao
    from app.services.audit_logger import write_audit_log

    if agent.id in _HEARTBEAT_IN_FLIGHT or _HEARTBEAT_SEMAPHORE.locked():
        return 0
    # The free-slot acquire does not yield, so the check and reservation cannot race.
    _ = await _HEARTBEAT_SEMAPHORE.acquire()
    _HEARTBEAT_IN_FLIGHT.add(agent.id)
    started = False
    try:
        if not await agent_dao.claim_heartbeat(agent.id, now=now, interval=interval):
            return 0
        logger.info(f"💓 Triggering heartbeat for {agent.name}")
        try:
            await write_audit_log("heartbeat_fire", {"agent_name": agent.name}, agent_id=agent.id)
        except Exception as e:
            logger.warning(f"Failed to write heartbeat_fire audit log for {agent.name}: {e}")
        # Enter the run's cleanup before shutdown can cancel the task.
        task = asyncio.create_task(_execute_heartbeat(agent.id), eager_start=True)
        started = True
        _HEARTBEAT_TASKS.add(task)
        task.add_done_callback(_observe_heartbeat_task)
        return 1
    finally:
        if not started:
            _release_heartbeat_slot(agent.id)


async def _report_tick_error(error: Exception) -> None:
    from app.services.audit_logger import write_audit_log

    logger.exception(f"Heartbeat tick error: {error}")
    try:
        await write_audit_log("heartbeat_error", {"error": str(error)[:300]})
    except Exception as audit_error:
        logger.warning(f"Failed to write heartbeat_error audit log: {audit_error}")


async def _reconcile_stopped_containers() -> None:
    from app.services.agent_stops import reconcile_stopped_containers

    leave_loop_progress()
    _ = new_trace_id()
    try:
        await reconcile_stopped_containers(datetime.now(UTC))
    except Exception as e:
        await _report_tick_error(e)


class TickOutcome(StrEnum):
    """How a tick ended, which is all the loop needs to pace the next one."""

    FAILED = "failed"
    """Candidate selection or a claim failed: nothing beats."""
    IDLE = "idle"
    """Selection and claims completed and nothing more can start before the next cadence."""
    MORE_DUE = "more_due"
    """Selection and claims completed and more agents are due: tick again once a slot is free."""


async def _heartbeat_tick() -> TickOutcome:
    """One heartbeat tick: find agents due for heartbeat, claim and start them, and say whether more are waiting."""
    from app.dao.agent_dao import agent_dao
    from app.services.audit_logger import write_audit_log

    _ = new_trace_id()
    now = datetime.now(UTC)

    try:
        # Due in SQL (status, interval, active hours, expiry), so the tick reads the agents it can start, not every
        # heartbeat-enabled agent. Anything beyond the free slots stays due for the next tick.
        agents = list(await agent_dao.list_heartbeat_candidates(now, HEARTBEAT_CONCURRENCY))

        claims: list[asyncio.Task[int]] = []
        expired = 0
        for agent in agents:
            # Persist agents whose expiry has passed
            if agent.expires_at and now >= agent.expires_at:
                _ = await agent_dao.mark_expired_stopped(agent)
                expired += 1
                continue
            interval = timedelta(minutes=agent.heartbeat_interval_minutes or 240)
            claim = asyncio.create_task(_admission.run(partial(_claim_and_start_heartbeat, agent, now, interval)))
            claim.add_done_callback(_observe_heartbeat_claim)
            claims.append(claim)
        # Shielded: a claim that advanced ``last_heartbeat_at`` must still start its heartbeat if the tick is cancelled.
        outcomes = await asyncio.shield(asyncio.gather(*claims, return_exceptions=True))
        triggered = 0
        draining = False
        for outcome in outcomes:
            if isinstance(outcome, AdmissionClosedError):
                logger.info("Heartbeat tick stopped: shutdown drain in progress")
                draining = True
                break
            if isinstance(outcome, BaseException):
                raise outcome
            triggered += outcome

        if triggered:
            try:
                await write_audit_log("heartbeat_tick", {"eligible_agents": len(agents), "triggered": triggered})
            except Exception as e:
                logger.warning(f"Failed to write heartbeat_tick audit log: {e}")

    except Exception as e:
        await _report_tick_error(e)
        return TickOutcome.FAILED
    # A full page, or a claim that did not start, means more agents are due. Another tick pays off once a slot frees,
    # or at once when this one moved an agent on; contention alone (a lost claim, an in-flight agent) waits a cadence.
    more_due = not draining and (len(agents) >= HEARTBEAT_CONCURRENCY or len(claims) > triggered)
    if more_due and (triggered + expired > 0 or _HEARTBEAT_SEMAPHORE.locked()):
        return TickOutcome.MORE_DUE
    return TickOutcome.IDLE


async def _wait_for_free_slot() -> None:
    """Return once a heartbeat slot is free, without keeping it."""
    _ = await _HEARTBEAT_SEMAPHORE.acquire()
    _HEARTBEAT_SEMAPHORE.release()


async def _wait_for_slot_or_cadence() -> None:
    """Pause until a heartbeat slot is free or one cadence has passed, whichever comes first.

    The cadence bound keeps the loop ticking, and so beating, while every slot is held by a heartbeat that may run for
    far longer than the progress budget.
    """
    if not _HEARTBEAT_SEMAPHORE.locked():
        return
    waits = (
        asyncio.create_task(_wait_for_free_slot()),
        asyncio.create_task(asyncio.sleep(HEARTBEAT_INTERVAL_SECONDS)),
    )
    try:
        _ = await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
    finally:
        await cancel_tasks(waits)


async def start_heartbeat(*, clock: Callable[[], float] = monotonic) -> None:
    """Run the heartbeat loop as a required worker loop; a failing tick never ends it.

    A tick runs once per cadence, and again as soon as a slot frees while agents stay due. The loop beats only after
    a tick's candidate selection and claims complete. Stopped-container reconciliation (Docker) runs as this loop's
    single-flight child: started once a cadence on ``clock`` has passed and none is in flight, never awaited by a tick,
    never beating, cancelled and awaited when the loop ends.
    """
    logger.info(
        "💓 Agent heartbeat service started ({:.0f}s cadence, {} slots)",
        HEARTBEAT_INTERVAL_SECONDS,
        HEARTBEAT_CONCURRENCY,
    )
    progress = loop_progress()
    reconciliation: asyncio.Task[None] | None = None
    reconcile_at = clock()
    try:
        while True:
            if clock() >= reconcile_at and (reconciliation is None or reconciliation.done()):
                reconciliation = asyncio.create_task(_reconcile_stopped_containers())
                reconcile_at = clock() + HEARTBEAT_INTERVAL_SECONDS
            try:
                outcome = await _heartbeat_tick()
            except Exception as error:
                logger.exception("Heartbeat loop tick failed: {}", error)
                outcome = TickOutcome.FAILED
            match outcome:
                case TickOutcome.FAILED:
                    await asyncio.sleep(HEARTBEAT_INTERVAL_SECONDS)
                case TickOutcome.IDLE:
                    progress.beat()
                    await asyncio.sleep(HEARTBEAT_INTERVAL_SECONDS)
                case TickOutcome.MORE_DUE:
                    progress.beat()
                    await _wait_for_slot_or_cadence()
                case _:
                    assert_never(outcome)
    finally:
        if reconciliation is not None:
            await cancel_tasks((reconciliation,))


@dataclass(slots=True)
class _OneshotState:
    """One running one-shot: what was said, what it cost and how far it got."""

    agent_id: uuid.UUID
    agent_name: str
    creator_id: uuid.UUID
    model: LLMModelRecord
    client: LLMClient
    task: OneshotTask
    messages: list[LLMMessage]
    tools: list[ToolDefinition] = field(default_factory=list)
    usage: token_tracker.TokenUsage = field(default_factory=token_tracker.TokenUsage)
    unsaved: token_tracker.TokenUsage = field(default_factory=token_tracker.TokenUsage)
    rounds: int = 0

    def ended(self, status: OneshotStatus, error: str | None = None) -> OneshotOutcome:
        return OneshotOutcome(status, error=error, rounds=self.rounds, tokens=self.usage.total_tokens)

    def finished(self, reply: str) -> OneshotOutcome:
        return OneshotOutcome(OneshotStatus.FINISHED, reply, rounds=self.rounds, tokens=self.usage.total_tokens)


def _arguments(function: LLMToolFunction) -> ToolPayload:
    try:
        return parse_tool_arguments(function.get("arguments", "{}"))
    except json.JSONDecodeError:
        return {}


async def _offered_tools(agent_id: uuid.UUID, allowed: frozenset[str] | None) -> list[ToolDefinition]:
    from app.services.agent_tools import get_agent_tools_for_llm

    catalog = list(await get_agent_tools_for_llm(agent_id, include_oneshot_only=allowed or frozenset()))
    if allowed is None:
        return catalog
    return [tool for tool in catalog if tool["function"]["name"] in {*allowed, FINISH_TOOL_NAME}]


async def _record_unsaved_usage(state: _OneshotState) -> None:
    if state.unsaved.total_tokens <= 0:
        return
    try:
        await token_tracker.record_token_usage(state.agent_id, state.unsaved)
    except Exception as error:
        logger.warning(f"[Oneshot] Failed to record token usage: {error}")
    state.unsaved = token_tracker.TokenUsage()


async def _release(state: _OneshotState) -> None:
    """Close the client and save the unsaved usage however the run ended, cancellation included."""
    with anyio.CancelScope(shield=True):
        try:
            await state.client.close()
        except Exception as error:
            logger.warning(f"[Oneshot] Failed to close the LLM client: {error}")
        await _record_unsaved_usage(state)


async def _checkpoint(state: _OneshotState, round_i: int) -> OneshotOutcome | None:
    """Every third round: save the usage so far, and stop once the agent's token limit is spent."""
    if round_i == 0 or round_i % 3 or state.unsaved.total_tokens <= 0:
        return None
    from app.services.llm.caller import _get_agent_config

    await _record_unsaved_usage(state)
    _, limit_message = await _get_agent_config(state.agent_id)
    if limit_message in (None, ""):
        return None
    logger.warning(f"[Oneshot] Token limit exceeded mid-loop: {limit_message}")
    return state.ended(OneshotStatus.QUOTA, limit_message)


def _account(state: _OneshotState, response: LLMResponse) -> None:
    usage = token_tracker.extract_token_usage(response.usage)
    if not usage:
        chars = sum(len(message.content or "") for message in state.messages) + len(response.content or "")
        usage = token_tracker.estimate_token_usage_from_chars(chars)
    state.usage.add(usage)
    state.unsaved.add(usage)


async def _call_tool(state: _OneshotState, name: str, arguments: ToolPayload) -> str | OneshotOutcome:
    """The tool's result for the model, or the outcome when the task's observer ends the run."""
    from app.services.agent_tool_exec.delivery_target import delivery_target
    from app.services.agent_tools import execute_tool

    if state.task.tool_names is not None and name not in state.task.tool_names:
        return f"Tool `{name}` is not available for this task."
    observer = state.task.observer
    target = None
    actor_id = state.creator_id
    if observer is not None:
        gate = await observer.before_tool(name, arguments)
        match gate.verdict:
            case ToolVerdict.ABORT:
                return state.ended(OneshotStatus.ABORTED, gate.message)
            case ToolVerdict.REFUSE:
                return gate.message
            case ToolVerdict.PROCEED:
                target = gate.delivery
                actor_id = gate.actor_id or actor_id
            case _:
                assert_never(gate.verdict)
    logger.info(f"[Oneshot:{state.agent_name}] Tool call: {name}({list(arguments)})")
    with delivery_target.set(target):
        result = str(await execute_tool(name, arguments, state.agent_id, actor_id))
    if observer is not None:
        await observer.after_tool(name, arguments, result)
    return result


async def _act(state: _OneshotState, response: LLMResponse) -> OneshotOutcome | None:
    """Keep the model's tool calls, then finish or run them in order; the outcome when the run ends here."""
    calls = [_tool_call_parts(tool_call) for tool_call in response.tool_calls or []]
    state.messages.append(
        LLMMessage(
            role="assistant",
            content=response.content or None,
            tool_calls=[{"id": call_id, "type": "function", "function": function} for call_id, _, function in calls],
            reasoning_content=response.reasoning_content,
            provider_items=response.provider_items,
        )
    )
    if (finish := find_finish_call(response.tool_calls)) is not None:
        if finish.valid:
            return state.finished(finish.content)
        invalid = finish.error or "`finish` was invalid."
        state.messages.append(LLMMessage(role="tool", tool_call_id=finish.call_id, content=invalid))
        return None
    for call_id, name, function in calls:
        match await _call_tool(state, name, _arguments(function)):
            case OneshotOutcome() as ended:
                return ended
            case str() as result:
                content = clip_tool_result(name, result)
                state.messages.append(LLMMessage(role="tool", tool_call_id=call_id, content=content))
    return None


async def _round(state: _OneshotState, round_i: int) -> OneshotOutcome | None:
    """One request and the tool calls it asks for; the outcome when the run ends here, else None."""
    from app.services.llm import get_max_tokens

    if (limit := await _checkpoint(state, round_i)) is not None:
        return limit
    if (refusal := _refusal("Oneshot", state.agent_id, state.model)) is not None:
        return state.ended(OneshotStatus.REFUSED, f"LLM call failed (round {round_i}): {refusal}")
    try:
        await consume_agent_llm_call(state.agent_id)
    except QuotaExceeded:
        return state.ended(OneshotStatus.QUOTA, "The agent's daily LLM call quota is spent.")
    model = state.model
    try:
        response = await guarded(
            model,
            lambda: state.client.complete(
                messages=state.messages,
                tools=state.tools,
                temperature=model.temperature,
                max_tokens=get_max_tokens(model.provider, model.model, model.max_output_tokens),
            ),
        )
    except LLMError as error:
        logger.error(f"[Oneshot] LLM error (round {round_i}): {error}")
        return state.ended(OneshotStatus.FAILED, f"LLM call failed (round {round_i}): {error}")
    except Exception as error:
        logger.error(f"[Oneshot] Unexpected LLM error (round {round_i}): {error}")
        return state.ended(OneshotStatus.FAILED, f"Unexpected error during LLM call (round {round_i}): {error}")
    _account(state, response)
    if response.tool_calls:
        return await _act(state, response)
    if response.content:
        state.messages.append(LLMMessage(role="assistant", content=response.content))
    state.messages.append(LLMMessage(role="user", content=FINISH_PROTOCOL_REMINDER))
    return None


async def _play(state: _OneshotState) -> OneshotOutcome:
    for round_i in range(state.task.max_rounds):
        state.rounds = round_i + 1
        if (ended := await _round(state, round_i)) is not None:
            return ended
    return state.ended(OneshotStatus.ROUNDS_EXHAUSTED)


async def _log_oneshot_activity(agent_id: uuid.UUID, reply: str) -> None:
    try:
        from app.services.activity_logger import log_activity

        await log_activity(
            agent_id,
            ActivityAction.TASK_UPDATED,
            f"Oneshot task completed: {reply[:80]}",
            detail={"reply": reply[:500]},
        )
    except Exception as error:
        logger.warning(f"Failed to log oneshot activity for {agent_id}: {error}")


def _failed(error: str) -> OneshotOutcome:
    return OneshotOutcome(OneshotStatus.FAILED, error=error)


async def _run_oneshot(agent_id: uuid.UUID, task: OneshotTask) -> OneshotOutcome:
    from app.dao.agent_dao import agent_dao
    from app.services.agent_context import build_agent_context
    from app.services.llm import create_fresh_llm_client_from_model

    agent = await agent_dao.get(agent_id)
    if agent is None:
        logger.warning(f"[Oneshot] Agent {agent_id} not found - aborting")
        return _failed("Agent not found.")
    model_id = agent.primary_model_id or agent.fallback_model_id
    if not model_id:
        logger.warning(f"[Oneshot] Agent {agent_id} has no model configured - aborting")
        return _failed("Agent has no LLM model configured. Please assign a model in Agent Settings.")
    model = await _select_model(agent)
    if model is None:
        logger.warning(f"[Oneshot] Model {model_id} not found or not usable - aborting")
        return _failed(
            f"The configured LLM model ({model_id}) was not found or is not usable. Please check Agent Settings."
        )
    static_prompt, dynamic_prompt = await build_agent_context(agent_id, agent.name, agent.role_description or "")
    try:
        model, client = await create_fresh_llm_client_from_model(model, timeout=float(model.request_timeout or 120.0))
    except Exception as error:
        logger.error(f"[Oneshot] Failed to create LLM client for {agent.name}: {error}")
        return _failed(f"Failed to initialise the LLM client: {error}")
    state = _OneshotState(
        agent_id=agent_id,
        agent_name=agent.name,
        creator_id=agent.creator_id,
        model=model,
        client=client,
        task=task,
        messages=[
            LLMMessage(role="system", content=static_prompt, dynamic_content=dynamic_prompt),
            LLMMessage(role="user", content=task.prompt),
        ],
    )
    try:
        state.tools = await _offered_tools(agent_id, task.tool_names)
        outcome = await _play(state)
    finally:
        await _release(state)
    logger.info(f"[Oneshot] {agent.name} completed ({state.rounds} rounds, {state.usage.total_tokens} tokens)")
    if outcome.reply:
        await _log_oneshot_activity(agent_id, outcome.reply)
    return outcome


async def run_agent_oneshot(agent_id: uuid.UUID, task: OneshotTask) -> OneshotOutcome:
    """Run an agent on one task prompt through the heartbeat's LLM and tool loop, and report how it ended.

    Unlike a heartbeat it ignores active hours, leaves last_heartbeat_at alone, runs at most ``task.max_rounds`` rounds,
    offers only ``task.tool_names`` and lets ``task.observer`` refuse, abort or watch every tool call. The client is
    closed and the spent usage saved on every path, a cancellation included, which still propagates. The reply is the
    model's own account, never proof that a tool took effect: that is the observer's to know.
    """
    _ = new_trace_id()
    try:
        return await _run_oneshot(agent_id, task)
    except Exception as error:
        logger.exception(f"[Oneshot] Unexpected error for agent {agent_id}: {error}")
        return _failed(f"Unexpected error: {error}")
