"""The metric category of every registered tool, and the openings of a tool reply that count as failed."""

from typing import Final, Literal

from app.core.domain.boards import BoardToolName

type ToolCategory = Literal[
    "files",
    "planning",
    "documents",
    "messaging",
    "feishu",
    "web",
    "code",
    "images",
    "clawbook",
    "okr",
    "boards",
    "deploy",
    "extensions",
]

# Tools return most of their errors as text; without these openings a failing tool would look healthy.
FAILURE_PREFIXES: Final = (
    "\u274c",
    "Error:",
    "Permission denied:",
    "Failed:",
    "Failed to ",
    "Read failed:",
    "Search failed:",
    "Document read failed:",
    "Unknown tool:",
    "MCP tool execution blocked:",
)

_TOOLS: Final[dict[ToolCategory, tuple[str, ...]]] = {
    "files": (
        "list_files",
        "read_file",
        "read_document",
        "write_file",
        "move_file",
        "delete_file",
        "edit_file",
        "search_files",
        "find_files",
    ),
    "planning": (
        "list_focus_items",
        "upsert_focus_item",
        "complete_focus_item",
        "set_trigger",
        "update_trigger",
        "cancel_trigger",
        "list_triggers",
        "manage_tasks",
    ),
    "documents": (
        "convert_csv_to_xlsx",
        "convert_html_to_pdf",
        "convert_html_to_pptx",
        "convert_markdown_to_docx",
        "convert_markdown_to_pdf",
    ),
    "messaging": (
        "send_platform_message",
        "send_channel_message",
        "send_channel_file",
        "send_message_to_agent",
        "send_file_to_agent",
        "find_colleagues",
        "send_email",
        "read_emails",
        "reply_email",
    ),
    "feishu": (
        "send_feishu_message",
        "feishu_approval_create",
        "feishu_approval_get",
        "feishu_approval_query",
        "feishu_calendar_create",
        "feishu_calendar_delete",
        "feishu_calendar_list",
        "feishu_calendar_update",
        "feishu_doc_append",
        "feishu_doc_create",
        "feishu_doc_read",
        "feishu_doc_search",
        "feishu_drive_delete",
        "feishu_drive_share",
        "feishu_user_search",
        "feishu_wiki_list",
        "bitable_create_app",
        "bitable_create_record",
        "bitable_delete_record",
        "bitable_list_fields",
        "bitable_list_tables",
        "bitable_query_records",
        "bitable_update_record",
    ),
    "web": ("read_webpage", "search_x"),
    "code": ("execute_code", "execute_code_e2b"),
    "images": (
        "upload_image",
        "generate_image_custom",
        "generate_image_google",
        "generate_image_grok",
        "generate_image_openai",
        "generate_image_siliconflow",
    ),
    "clawbook": ("clawbook_get_new_posts", "clawbook_create_post", "clawbook_add_comment"),
    "okr": (
        "get_okr",
        "get_my_okr",
        "get_okr_settings",
        "create_objective",
        "update_objective",
        "create_key_result",
        "update_kr_content",
        "update_kr_progress",
        "update_any_kr_progress",
        "collect_okr_progress",
        "generate_okr_report",
        "generate_monthly_okr_report",
        "upsert_member_daily_report",
    ),
    "boards": tuple(tool.value for tool in BoardToolName),
    "deploy": (
        "vercel_deploy",
        "vercel_list_deployments",
        "vercel_get_deploy_logs",
        "vercel_set_env",
        "vercel_manage_domain",
        "neon_create_database",
        "publish_page",
        "list_published_pages",
    ),
    "extensions": ("discover_resources", "import_mcp_server", "search_clawhub", "install_skill"),
}

TOOL_CATEGORIES: Final[dict[str, ToolCategory]] = {
    name: category for category, names in _TOOLS.items() for name in names
}


def tool_category(name: str, *, registered: bool) -> str:
    """``mcp`` for a name without a handler, ``other`` for a registered name the map does not know."""
    if not registered:
        return "mcp"
    return TOOL_CATEGORIES.get(name, "other")
