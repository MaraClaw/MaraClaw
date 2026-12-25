"""Run an approved tool call once and record what can be proven about it.

The decision and its ``unknown`` marker are committed before this module is reached (``approval_request_dao.resolve``,
then ``flush_request_transaction``). Nothing here retries or replays: a call that dies, is cancelled, answers with
something unrecognized or whose result write is lost keeps the marker, which is the honest answer.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from typing import assert_never
from uuid import UUID

from app.core.domain.approvals import ApprovalExecutionOutcome
from app.core.json_types import JsonObject, is_json_object, object_from_literal
from app.core.logging import logger
from app.dao.approval_dao import approval_request_dao
from app.db.session import flush_request_transaction
from app.records.audit import ApprovalRequestRecord

_NOT_AN_OBJECT = "Execution failed: approved action arguments must be a JSON object"
_SUCCESS_MARKER = "✅"
_FAILURE_MARKER = "❌"
# These handlers turn exceptions into text even when the destination may already have accepted the call.
_UNCONFIRMED_PREFIXES = (
    "❌ OpenClaw send error (",
    "❌ Message send error:",
    "❌ Agent file send error:",
    "❌ Execution error:",
    "❌ E2B execution error:",
    "❌ Storage failed while finalizing move for ",
)


@dataclass(frozen=True, slots=True)
class ApprovalExecution:
    """What an approved call proved: ``outcome`` for the record, ``text`` for the audit trail and notification."""

    outcome: ApprovalExecutionOutcome
    text: str | None


@dataclass(frozen=True, slots=True)
class _Call:
    tool: str
    arguments: JsonObject


@dataclass(frozen=True, slots=True)
class _Refusal:
    """No call can be formed, so nothing reaches the executor; ``text`` is what the trail says, if anything."""

    text: str | None


def _approved_call(details: JsonObject, execution_args: JsonObject | None) -> _Call | _Refusal:
    """The call an approval holds: the stored complete arguments, else the bounded summary of an older approval."""
    tool = details.get("tool")
    if not isinstance(tool, str) or not tool:
        return _Refusal(None)
    raw = execution_args if execution_args is not None else details.get("args", "{}")
    if isinstance(raw, str):
        try:
            arguments = object_from_literal(raw)
        except ValueError, SyntaxError, json.JSONDecodeError:
            return _Refusal(_NOT_AN_OBJECT)
    else:
        arguments = raw
    if not is_json_object(arguments):
        return _Refusal(_NOT_AN_OBJECT)
    return _Call(tool, arguments)


def classify(tool: str, answer: str) -> ApprovalExecutionOutcome | None:
    """The outcome an executor answer proves, or ``None`` when it carries none of the markers the tools use.

    Only a success or a failure the tools themselves mark is recorded as one: an answer that is not recognized stays
    unknown rather than being guessed. The executor's ``Error executing ...`` wraps an exception raised somewhere in
    the call, possibly after it took effect, so it is a lost acknowledgement, not a failure.
    """
    if answer == f"Tool {tool} does not support post-approval execution":
        return ApprovalExecutionOutcome.NOT_DISPATCHED
    if answer.startswith(_UNCONFIRMED_PREFIXES):
        return None
    if answer.startswith(_FAILURE_MARKER):
        return ApprovalExecutionOutcome.FAILED
    if answer.startswith(_SUCCESS_MARKER):
        return ApprovalExecutionOutcome.SUCCEEDED
    return None


async def run_approved_call(
    agent_id: UUID, details: JsonObject, execution_args: JsonObject | None
) -> ApprovalExecution:
    """Hand the approved call to the post-approval executor, without touching storage."""
    call = _approved_call(details, execution_args)
    match call:
        case _Refusal(text=text):
            return ApprovalExecution(ApprovalExecutionOutcome.NOT_DISPATCHED, text)
        case _Call(tool=tool, arguments=arguments):
            # Resolved at call time: the executor imports the autonomy service lazily, and tests replace it on its module.
            from app.services.agent_tool_exec.dispatcher import _execute_tool_direct

            try:
                answer = await _execute_tool_direct(tool, arguments, agent_id)
            except Exception as error:
                logger.error(f"Failed to execute approved action {tool}: {type(error).__name__}")
                # No acknowledgement arrived, so the call may have run: nothing is claimed about it.
                return ApprovalExecution(ApprovalExecutionOutcome.UNKNOWN, f"Execution failed: {error}")
            outcome = classify(tool, answer)
            return ApprovalExecution(ApprovalExecutionOutcome.UNKNOWN if outcome is None else outcome, answer)
        case _:
            assert_never(call)


async def execute_approval(approval: ApprovalRequestRecord) -> ApprovalExecution:
    """Run the call a winning approval holds and record what was proven.

    A proof the row cannot take (the write fails, or the row is no longer unconfirmed) is reported as ``unknown``,
    which is what the claim's marker still says.
    """
    execution = await run_approved_call(approval.agent_id, approval.details, approval.execution_args)
    if execution.outcome is ApprovalExecutionOutcome.UNKNOWN or await _record(approval.id, execution.outcome):
        return execution
    return replace(execution, outcome=ApprovalExecutionOutcome.UNKNOWN)


async def _record(approval_id: UUID, outcome: ApprovalExecutionOutcome) -> bool:
    try:
        recorded = await approval_request_dao.record_execution(approval_id, outcome)
        await flush_request_transaction()
    except Exception as error:
        logger.error(f"Could not record the execution outcome of approval {approval_id}: {type(error).__name__}")
        return False
    return recorded
