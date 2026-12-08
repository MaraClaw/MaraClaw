"""Builtin tool definition tables."""

from app.services.tool_definitions.builtin import BUILTIN_TOOLS
from app.services.tool_definitions.deploy import DEPLOY_BUILTIN_TOOLS
from app.services.tool_definitions.okr import OKR_BUILTIN_TOOLS

__all__ = [
    "BUILTIN_TOOLS",
    "DEPLOY_BUILTIN_TOOLS",
    "OKR_BUILTIN_TOOLS",
]
