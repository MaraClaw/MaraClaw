from __future__ import annotations

import importlib
import json
import uuid
from typing import Final, Protocol, TypeIs, cast

from app.core.domain.activity import ActivityAction
from app.core.json_types import json_as_bool, json_as_str, json_as_str_or
from app.core.logging import logger
from app.core.work_metrics import tool_run
from app.services import agent_tools
from app.services.agent_tool_exec.registry import (
    ToolArguments,
    ToolExecutionContext,
    ToolOutputCallback,
    use_execution_context,
)
from app.services.agent_tool_exec.tool_categories import FAILURE_PREFIXES, tool_category
from app.services.agent_tool_exec.workspace import name_refusal
from app.services.llm.finish import FINISH_TOOL_NAME

_TOOL_AUTONOMY_MAP: Final = {
    "write_file": "write_workspace_files",
    "move_file": "write_workspace_files",
    "delete_file": "delete_files",
    "send_feishu_message": "send_feishu_message",
    "send_message_to_agent": "send_message_to_agent",
    "send_file_to_agent": "send_file_to_agent",
    "execute_code": "execute_code",
    "execute_code_e2b": "execute_code",
}
# The arguments that name a file or a folder of the workspace, or a list of them.
_PATH_ARGUMENTS: Final = (
    "path",
    "source_path",
    "destination_path",
    "target_path",
    "save_path",
    "file_path",
    "source_dir",
    "attachments",
)


class _McpToolsModule(Protocol):
    async def _execute_mcp_tool(
        self, tool_name: str, arguments: ToolArguments, agent_id: uuid.UUID | None = None
    ) -> str: ...


def _is_mcp_tools_module(value: object) -> TypeIs[_McpToolsModule]:
    return callable(getattr(value, "_execute_mcp_tool", None))


def _load_exec_module(name: str) -> object:
    return importlib.import_module(name)


def _mcp_tools_module() -> _McpToolsModule:
    module = _load_exec_module("app.services.agent_tool_exec.mcp_tools")
    if not _is_mcp_tools_module(module):
        raise TypeError("mcp_tools module is missing required handlers")
    return module


def _impossible_path(arguments: ToolArguments) -> str | None:
    """The reply to a call with a path that no file or folder can have, or None. A longer name is left to the tool."""
    for argument in _PATH_ARGUMENTS:
        value = arguments.get(argument)
        for path in value if isinstance(value, list) else (value,):
            if isinstance(path, str) and (refusal := name_refusal(argument, path, existing=True)) is not None:
                return refusal
    return None


async def _execute_tool_direct(
    tool_name: str,
    arguments: ToolArguments,
    agent_id: uuid.UUID,
) -> str:
    """Execute a tool directly, bypassing autonomy checks."""
    agent_tenant_id = await agent_tools._get_agent_tenant_id(agent_id)
    with tool_run(tool_category(tool_name, registered=True)) as timing:
        try:
            if tool_name in {"delete_file", "write_file", "move_file", "edit_file"}:
                result = await agent_tools._execute_workspace_mutation(
                    tool_name,
                    arguments,
                    agent_id=agent_id,
                    session_id=None,
                )
            elif tool_name in ("execute_code", "execute_code_e2b"):
                logger.info(f"[DirectTool] Executing code ({tool_name})")
                result = await agent_tools._execute_code(
                    agent_id,
                    lambda run: agent_tools._run_with_temp_workspace(agent_id, agent_tenant_id, run, sync_back=True),
                    arguments,
                    tool_name=tool_name,
                )
            elif tool_name == "read_webpage":
                result = await agent_tools._read_webpage(arguments)
            elif tool_name == "send_feishu_message":
                result = await agent_tools._send_feishu_message(agent_id, arguments)
            elif tool_name == "send_message_to_agent":
                result = await agent_tools._send_message_to_agent(
                    agent_id,
                    arguments,
                    user_id=None,
                    origin_session_id=None,
                )
            elif tool_name == "send_file_to_agent":
                result = await agent_tools._send_file_to_agent(agent_id, arguments)
            else:
                timing.outcome = "failed"
                result = f"Tool {tool_name} does not support post-approval execution"
        except Exception as error:
            timing.outcome = "error"
            logger.error(f"[DirectTool] Error executing {tool_name}: {type(error).__name__}")
            return f"Error executing {tool_name}: {error}"
        if result.startswith(FAILURE_PREFIXES):
            timing.outcome = "failed"
        return result


async def execute_tool(
    tool_name: str,
    arguments: ToolArguments,
    agent_id: uuid.UUID,
    user_id: uuid.UUID,
    session_id: str = "",
    on_output: ToolOutputCallback | None = None,
) -> str:
    """Execute a tool call and return the result as a string."""
    # Provider JSON can carry a non-string name despite the declared type; coerce before sanitizing.
    tool_name_arg = cast("object", tool_name)
    tool_name = tool_name_arg if isinstance(tool_name_arg, str) else str(tool_name_arg or "")
    tool_name = (
        tool_name.replace("`", "")
        .replace("\u200b", "")
        .replace("\u200c", "")
        .replace("\u200d", "")
        .replace("\ufeff", "")
        .strip()
    )
    if tool_name == FINISH_TOOL_NAME:
        content = arguments.get("content", "")
        return content if isinstance(content, str) else str(content)

    registered_handler = agent_tools.resolve_tool_handler(tool_name)
    if registered_handler is not None and (refusal := _impossible_path(arguments)) is not None:
        return refusal

    agent_tenant_id = await agent_tools._get_agent_tenant_id(agent_id)
    workspace_root = agent_tools._agent_workspace_root(agent_id)

    action_type = _TOOL_AUTONOMY_MAP.get(tool_name)
    if action_type is not None:
        try:
            from app.dao.agent_dao import agent_dao
            from app.services.autonomy_service import autonomy_service

            agent = await agent_dao.get(agent_id)
            if agent:
                result_check = await autonomy_service.check_and_enforce(
                    agent,
                    action_type,
                    {"tool": tool_name, "args": str(arguments)[:200], "requested_by": str(user_id)},
                    execution_args=arguments,
                )
                if not json_as_bool(result_check.get("allowed")):
                    level = json_as_str_or(result_check.get("level"), "L3")
                    logger.info(f"[Autonomy] Tool {tool_name} denied, level: {level}")
                    if level == "L3":
                        approval_id = json_as_str(result_check.get("approval_id")) or "N/A"
                        return (
                            "⏳ This action requires approval. An approval request has been sent. "
                            f"Please wait for approval before retrying. (Approval ID: {approval_id})"
                        )
                    return f"❌ Action denied: {json_as_str_or(result_check.get('message'), 'unknown reason')}"
        except Exception as error:
            logger.exception(f"[Autonomy] Check failed: {error}")
            return f"⚠️ Autonomy check failed ({error}). Operation blocked for safety. Please retry or contact admin."
    try:
        with tool_run(tool_category(tool_name, registered=registered_handler is not None)) as timing:
            if registered_handler is not None:
                execution = ToolExecutionContext(tenant_id=agent_tenant_id, workspace_root=workspace_root)
                with use_execution_context(execution):
                    handler_result = registered_handler(
                        arguments=arguments,
                        agent_id=agent_id,
                        user_id=user_id,
                        session_id=session_id,
                        on_output=on_output,
                    )
                    result = handler_result if isinstance(handler_result, str) else await handler_result
            else:
                result = await _mcp_tools_module()._execute_mcp_tool(tool_name, arguments, agent_id=agent_id)
            if result.startswith(FAILURE_PREFIXES):
                timing.outcome = "failed"

        if tool_name not in ("list_files", "read_file", "read_document"):
            from app.services.activity_logger import log_activity

            await log_activity(
                agent_id,
                ActivityAction.TOOL_CALL,
                f"Called tool {tool_name}: {result[:80]}",
                detail={
                    "tool": tool_name,
                    "args": {key: str(value)[:100] for key, value in arguments.items()},
                    "result": result[:300],
                },
            )
        if (
            session_id
            and tool_name
            in ("send_channel_message", "send_feishu_message", "send_platform_message", "send_message_to_agent")
            and result.startswith("❌")
        ):
            try:
                from app.dao.chat_dao import chat_message_dao

                _ = await chat_message_dao.insert_message(
                    agent_id=agent_id,
                    user_id=user_id,
                    role="assistant",
                    content=(
                        "⚠️ [System notice] Digital employee tool call failed.\n"
                        f"Tool: `{tool_name}`\n"
                        f"Arguments: `{json.dumps(arguments, ensure_ascii=False)}`\n"
                        f"Error: {result}"
                    ),
                    conversation_id=session_id,
                )
            except Exception as error:
                logger.warning(f"Failed to save tool error message to session: {error}")

        return result
    except Exception as error:
        logger.exception(f"[Tool] Execution failed: {tool_name}")
        return f"Tool execution error ({tool_name}): {type(error).__name__}: {str(error)[:200]}"
