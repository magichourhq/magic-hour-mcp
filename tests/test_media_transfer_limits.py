import asyncio
import time
import unittest
from base64 import b64encode
from unittest.mock import AsyncMock, patch

import httpx

from mcp_magichour.chatgpt_media import ChatGPTFile
from mcp_magichour.openapi_server import _fetch_media_bytes, _from_project_video, _project_to_tool_result, _upload_chatgpt_file

ASYNC_CLIENT = httpx.AsyncClient
URL = "https://videos.magichour.ai/p/out.mp4"


class MediaTransferLimitTests(unittest.IsolatedAsyncioTestCase):
    async def test_oversized_content_length_is_rejected_before_reading_the_body(self):
        read = []

        class Body(httpx.AsyncByteStream):
            async def __aiter__(self):
                for _ in range(300):
                    read.append(1 << 20)
                    yield b"\0" * (1 << 20)

        def upstream(request):
            if request.url.path == "/v1/account":
                return httpx.Response(200, json={})
            return httpx.Response(200, headers={"Content-Length": str(300 << 20), "Content-Type": "video/mp4"}, stream=Body())

        transport = httpx.MockTransport(upstream)
        project = {"status": "complete", "downloads": [{"url": URL}]}
        attachment = ChatGPTFile(download_url="https://files.oaiusercontent.com/f", file_id="f")
        with patch("httpx.AsyncClient", side_effect=lambda *a, **k: ASYNC_CLIENT(*a, **{**k, "transport": transport})), patch(
            "mcp_magichour.openapi_server.build_api_client", lambda: ASYNC_CLIENT(base_url="https://api.test", transport=transport),
        ), patch("mcp_magichour.openapi_server._read_project", AsyncMock(return_value=project)):
            async with ASYNC_CLIENT(transport=transport) as files:
                for name, call in {
                    "fetch": lambda: _fetch_media_bytes(URL, "video/", 1 << 20),
                    "upload": lambda: _upload_chatgpt_file(attachment, "video"),
                    "project video": lambda: _from_project_video(None, files, "p1", lambda video, folder: None),
                }.items():
                    with self.subTest(name):
                        read.clear()
                        with self.assertRaisesRegex(Exception, "too large|exceeds"):
                            await call()
                        self.assertEqual(sum(read), 0)

    async def test_inline_previews_are_fetched_concurrently_in_order(self):
        async def fetch(url, expected_prefix, max_bytes):
            await asyncio.sleep(0.1)
            return url.encode(), "image/png"

        urls = [f"https://videos.magichour.ai/p/{i}.png" for i in range(4)]
        project = {"id": "img", "status": "complete", "downloads": [{"url": url} for url in urls]}
        started = time.perf_counter()
        with patch("mcp_magichour.openapi_server._fetch_media_bytes", fetch):
            result = await _project_to_tool_result("image", project, include_inline_downloads=True, max_inline_downloads=4, max_bytes_per_download=1024)
        self.assertLess(time.perf_counter() - started, 0.3)
        self.assertEqual([c.data for c in result.content if c.type == "image"], [b64encode(url.encode()).decode() for url in urls])
