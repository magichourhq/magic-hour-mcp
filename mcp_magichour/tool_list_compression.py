"""Gzip the tool list, the largest reply every client downloads when it connects."""

import zlib

from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

GZIP_WBITS = 31
GZIP_LEVEL = 4


class ToolListCompressionMiddleware:
    """Starlette's GZipMiddleware skips event streams, which is how MCP sends the tool list."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or "gzip" not in Headers(scope=scope).get("accept-encoding", ""):
            await self.app(scope, receive, send)
            return

        lists_tools = False
        compressor = None

        async def receive_request() -> Message:
            nonlocal lists_tools
            message = await receive()
            lists_tools = lists_tools or b'"tools/list"' in message.get("body", b"")
            return message

        async def send_response(message: Message) -> None:
            nonlocal compressor
            if message["type"] == "http.response.start" and lists_tools and message["status"] == 200:
                headers = MutableHeaders(scope=message)
                if "content-encoding" not in headers:
                    compressor = zlib.compressobj(GZIP_LEVEL, zlib.DEFLATED, GZIP_WBITS)
                    headers["Content-Encoding"] = "gzip"
                    headers.add_vary_header("Accept-Encoding")
                    del headers["Content-Length"]
            elif message["type"] == "http.response.body" and compressor is not None:
                # Flush every event so the client never waits for a later one.
                flush = zlib.Z_SYNC_FLUSH if message.get("more_body", False) else zlib.Z_FINISH
                body = compressor.compress(message.get("body", b"")) + compressor.flush(flush)
                message = {**message, "body": body}
            await send(message)

        await self.app(scope, receive_request, send_response)
