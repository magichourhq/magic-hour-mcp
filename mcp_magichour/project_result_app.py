import os
import re
from functools import lru_cache
from html import escape
from pathlib import Path

import mcp.types as mt
from fastmcp import FastMCP

from .openapi_policies import MCP_APP_VIEW_URI, PROJECT_WAIT_TOOL_BY_ASSET

UI_READ_ORIGIN = "magic-hour/ui-read"
MCP_APP_VIEW_PATH = "/app/project-result"
MCP_APP_ASSET_PATH = "/app/project-result-assets"
MCP_APP_SERVER_ORIGIN = "https://mcp.magichour.ai"
# Preview deploys serve the widget from their own host; Vite's base in web/vite.config.js must match.
MCP_APP_ORIGIN = (
    f"https://{os.environ['VERCEL_URL']}"
    if os.getenv("VERCEL_ENV") == "preview" and os.getenv("VERCEL_URL")
    else MCP_APP_SERVER_ORIGIN
)
MCP_APP_MEDIA_ORIGIN = "https://videos.magichour.ai"
MCP_APP_DIST_PATH = Path(__file__).with_name("static") / "project-result"
MCP_APP_MIME_TYPE = "text/html;profile=mcp-app"
_MCP_APP_CSP_PLACEHOLDER = "__MCP_APP_CSP__"
MCP_APP_VIEW_CSP = (
    "default-src 'none'; "
    f"connect-src {MCP_APP_SERVER_ORIGIN} {MCP_APP_ORIGIN}; "
    "frame-ancestors https://chatgpt.com https://claude.ai; "
    "form-action 'none'; "
    f"img-src {MCP_APP_MEDIA_ORIGIN}; "
    f"media-src {MCP_APP_MEDIA_ORIGIN}; "
    f"script-src {MCP_APP_ORIGIN}; "
    f"style-src {MCP_APP_ORIGIN}; "
    "base-uri 'none'"
)


def install_ui_read_origin(mcp: FastMCP) -> None:
    handler = mcp._mcp_server.request_handlers[mt.CallToolRequest]

    async def handle(request: mt.CallToolRequest) -> mt.ServerResult:
        response = await handler(request)
        meta = request.params.meta.model_dump() if request.params.meta else {}
        origin = meta.get(UI_READ_ORIGIN)
        if (
            request.params.name in {*PROJECT_WAIT_TOOL_BY_ASSET.values(), "create_credit_checkout", "get_account_info", "upload_chatgpt_media"}
            and isinstance(origin, str)
            and re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", origin)
            and isinstance(response.root, mt.CallToolResult)
        ):
            # Hosts may also broadcast this response; the originating widget applies it directly.
            response.root.structuredContent = {**(response.root.structuredContent or {}), UI_READ_ORIGIN: origin}
        return response

    mcp._mcp_server.request_handlers[mt.CallToolRequest] = handle


@lru_cache(maxsize=4)
def _render_mcp_app_html(dist_path: Path, csp: str) -> str:
    try:
        app_html = (dist_path / "index.html").read_text(encoding="utf-8")
    except FileNotFoundError:
        raise RuntimeError("MCP App frontend is missing; run `npm --prefix web run build`.") from None
    return app_html.replace(
        _MCP_APP_CSP_PLACEHOLDER,
        escape(csp, quote=False).replace('"', "&quot;"),
    )


def read_mcp_app_html() -> str:
    return _render_mcp_app_html(MCP_APP_DIST_PATH, MCP_APP_VIEW_CSP)
