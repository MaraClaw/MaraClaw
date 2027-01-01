from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path

from . import document_convert, workspace
from .registry import ToolArguments, ToolOutputCallback, current_execution_context, register

type ConvertRunner = Callable[[uuid.UUID, Path, ToolArguments], Awaitable[str]]


def _path_argument(arguments: ToolArguments, name: str) -> str | None:
    value = arguments.get(name)
    return value if isinstance(value, str) else None


async def _run_convert(
    convert: ConvertRunner,
    *,
    arguments: ToolArguments,
    agent_id: uuid.UUID,
) -> str:
    from app.services import agent_tools

    context = current_execution_context()
    tenant_id = context.tenant_id if context is not None else await agent_tools._get_agent_tenant_id(agent_id)
    # The converter reads and writes under the names that are copied and written back.
    settled = {
        name: workspace.settle_tool_path(path)
        for name in ("source_path", "target_path")
        if (path := _path_argument(arguments, name)) is not None
    }
    named: ToolArguments = {**arguments, **settled}
    target = settled.get("target_path", "")
    # Without both paths the converter answers what is missing.
    if target and settled.get("source_path", ""):
        if (refusal := workspace.read_only_refusal(target)) is not None:
            return refusal
        for name, path in settled.items():
            if (refusal := workspace.name_refusal(name, path)) is not None:
                return refusal
        if (parent := await workspace.file_in_the_way(agent_id, target)) is not None:
            return workspace.below_a_file(parent)

    async def runner(temp_ws: Path) -> str:
        return await convert(agent_id, temp_ws, named)

    return await workspace._run_with_temp_workspace(
        agent_id,
        tenant_id,
        runner,
        paths=agent_tools._non_empty_paths(*settled.values()),
        sync_back=True,
        company_files=True,
    )


@register("convert_csv_to_xlsx")
async def convert_csv_to_xlsx(
    *,
    arguments: ToolArguments,
    agent_id: uuid.UUID,
    user_id: uuid.UUID,
    session_id: str,
    on_output: ToolOutputCallback | None,
) -> str:
    del user_id, session_id, on_output
    return await _run_convert(document_convert._convert_csv_to_xlsx, arguments=arguments, agent_id=agent_id)


@register("convert_html_to_pdf")
async def convert_html_to_pdf(
    *,
    arguments: ToolArguments,
    agent_id: uuid.UUID,
    user_id: uuid.UUID,
    session_id: str,
    on_output: ToolOutputCallback | None,
) -> str:
    del user_id, session_id, on_output
    return await _run_convert(document_convert._convert_html_to_pdf, arguments=arguments, agent_id=agent_id)


@register("convert_html_to_pptx")
async def convert_html_to_pptx(
    *,
    arguments: ToolArguments,
    agent_id: uuid.UUID,
    user_id: uuid.UUID,
    session_id: str,
    on_output: ToolOutputCallback | None,
) -> str:
    del user_id, session_id, on_output
    return await _run_convert(document_convert._convert_html_to_pptx, arguments=arguments, agent_id=agent_id)


@register("convert_markdown_to_docx")
async def convert_markdown_to_docx(
    *,
    arguments: ToolArguments,
    agent_id: uuid.UUID,
    user_id: uuid.UUID,
    session_id: str,
    on_output: ToolOutputCallback | None,
) -> str:
    del user_id, session_id, on_output
    return await _run_convert(document_convert._convert_markdown_to_docx, arguments=arguments, agent_id=agent_id)


@register("convert_markdown_to_pdf")
async def convert_markdown_to_pdf(
    *,
    arguments: ToolArguments,
    agent_id: uuid.UUID,
    user_id: uuid.UUID,
    session_id: str,
    on_output: ToolOutputCallback | None,
) -> str:
    del user_id, session_id, on_output
    return await _run_convert(document_convert._convert_markdown_to_pdf, arguments=arguments, agent_id=agent_id)
