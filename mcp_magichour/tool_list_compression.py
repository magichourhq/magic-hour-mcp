import json
import zlib

from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

GZIP_WBITS = 31
GZIP_LEVEL = 4
MAX_TOOL_LIST_REQUEST_BYTES = 16 * 1024


def _accepts_gzip(headers: Headers) -> bool:
    qualities = {}
    for value in headers.getlist("accept-encoding"):
        for item in value.split(","):
            coding, _, option = item.strip().lower().partition(";")
            if coding.strip() not in {"gzip", "*"}:
                continue
            try:
                name, _, weight = option.strip().partition("=")
                quality = 1.0 if not option else float(weight) if name.strip() == "q" else 0.0
            except ValueError:
                quality = 0.0
            qualities[coding.strip()] = 0.0 < quality <= 1.0
    return qualities.get("gzip", qualities.get("*", False))


class ToolListCompressionMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] != "POST" or not _accepts_gzip(Headers(scope=scope)):
            await self.app(scope, receive, send)
            return

        request_body: bytearray | None = bytearray()
        lists_tools = False
        compressor = None

        async def receive_request() -> Message:
            nonlocal lists_tools, request_body
            message = await receive()
            if message["type"] != "http.request" or request_body is None:
                return message
            chunk = message.get("body", b"")
            if len(request_body) + len(chunk) > MAX_TOOL_LIST_REQUEST_BYTES:
                request_body = None
                return message
            request_body.extend(chunk)
            if not message.get("more_body", False):
                try:
                    rpc = json.loads(request_body)
                    lists_tools = isinstance(rpc, dict) and rpc.get("method") == "tools/list"
                except (ValueError, RecursionError):
                    pass
                request_body = None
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
                flush = zlib.Z_SYNC_FLUSH if message.get("more_body", False) else zlib.Z_FINISH
                body = compressor.compress(message.get("body", b"")) + compressor.flush(flush)
                message = {**message, "body": body}
            await send(message)

        await self.app(scope, receive_request, send_response)
