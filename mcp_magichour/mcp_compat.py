"""Bridge the MCP SDK 1 and 2 tool-call interfaces used by FastMCP 3 and 4."""

from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import mcp.types as mt
from fastmcp import FastMCP

try:
    from httpx2 import HTTPStatusError as HTTPX2StatusError
except ImportError:
    HTTP_STATUS_ERRORS = (httpx.HTTPStatusError,)
else:
    HTTP_STATUS_ERRORS = (httpx.HTTPStatusError, HTTPX2StatusError)

try:
    from mcp.shared.exceptions import MCPError
except ImportError:
    from mcp.shared.exceptions import McpError as MCPError


SDK_V2 = hasattr(MCPError, "from_error_data")
CallNext = Callable[[], Awaitable[Any]]


def invalid_params(message: str, data: dict[str, object] | None = None) -> MCPError:
    error = mt.ErrorData(code=mt.INVALID_PARAMS, message=message, data=data)
    if SDK_V2:
        return MCPError.from_error_data(error)
    return MCPError(error)


def wrap_tool_calls(mcp: FastMCP, wrapper: Callable[[mt.CallToolRequestParams, CallNext], Awaitable[Any]]) -> None:
    server = mcp._mcp_server
    if SDK_V2:
        handler = server.get_request_handler("tools/call").handler

        async def handle(ctx, params):
            return await wrapper(params, lambda: handler(ctx, params))

        server.add_request_handler("tools/call", mt.CallToolRequestParams, handle)
    else:
        handler = server.request_handlers[mt.CallToolRequest]

        async def legacy(request):
            async def call_next():
                return (await handler(request)).root

            return mt.ServerResult(await wrapper(request.params, call_next))

        server.request_handlers[mt.CallToolRequest] = legacy
