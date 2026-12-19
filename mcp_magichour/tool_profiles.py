from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from fastmcp.server.dependencies import get_http_request
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools.base import Tool

from .chatgpt_media import is_openai_request

# Compact core tool catalog for context-constrained non-OpenAI coding and workflow agents
# connecting with ?profile=core (e.g. https://mcp.magichour.ai/?profile=core).
CORE_PROFILE_TOOLS: frozenset[str] = frozenset(
    {
        "ping",
        "get_account_info",
        "get_upload_urls",
        "list_saved_items",
        "create_credit_checkout",
        "generate_image",
        "edit_image",
        "wait_for_image_project",
        "create_video_from_image",
        "create_video_from_text",
        "swap_face_in_video",
        "create_lip_sync_video",
        "translate_video",
        "wait_for_video_project",
        "voices_list",
        "ai_voice_generator_create_audio",
        "wait_for_audio_project",
    }
)


def requested_tool_profile() -> str | None:
    try:
        request = get_http_request()
    except RuntimeError:
        return None
    raw = request.query_params.get("profile")
    if not raw:
        return None
    profile = raw.strip().lower()
    return profile if profile == "core" else None


class ToolProfileMiddleware(Middleware):
    """Filter tools/list when a non-OpenAI HTTP client requests ?profile=core."""

    async def on_list_tools(
        self,
        context: MiddlewareContext[Any],
        call_next: CallNext[Any, Sequence[Tool]],
    ) -> Sequence[Tool]:
        tools = await call_next(context)
        if is_openai_request(context) or requested_tool_profile() != "core":
            return tools
        return [tool for tool in tools if tool.name in CORE_PROFILE_TOOLS]
