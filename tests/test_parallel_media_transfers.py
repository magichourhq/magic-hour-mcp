"""Tests for batched/concurrent media transfers and early Content-Length rejection."""

import asyncio
import base64
import json
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from fastmcp import Client
from fastmcp.exceptions import ToolError

from mcp_magichour.openapi_auth import BearerPassthroughAuth, _authorization_header
from mcp_magichour.openapi_server import (
    CHATGPT_UPLOAD_MAX_BYTES,
    DEFAULT_MEDIA_FETCH_MAX_BYTES,
    FRAME_SOURCE_MAX_BYTES,
    MEDIA_TRANSFER_CONCURRENCY,
    InlineMediaTooLargeError,
    _fetch_media_bytes,
    _from_project_video,
    _project_to_tool_result,
    create_mcp,
)

FIXTURES = Path(__file__).parent / "fixtures"
PNG_BYTES = (FIXTURES / "agent-smoke.png").read_bytes()
MP4_BYTES = (FIXTURES / "agent-smoke.mp4").read_bytes()
JPEG_BYTES = b"\xff\xd8\xff\xe0" + b"\x00" * 32
WEBP_BYTES = b"RIFF\x24\x00\x00\x00WEBPVP8 " + b"\x00" * 24
ORIG_ASYNC_CLIENT = httpx.AsyncClient


class CountingStream(httpx.AsyncByteStream):
    """Yields fixed-size chunks while counting every byte consumed by the reader."""

    def __init__(
        self,
        total_bytes: int,
        *,
        chunk_size: int = 65536,
        prefix: bytes = b"",
        yield_control: bool = False,
    ) -> None:
        self.total_bytes = total_bytes
        self.chunk_size = chunk_size
        self.prefix = prefix
        self.yield_control = yield_control
        self.bytes_read = 0

    async def __aiter__(self):
        remaining = self.total_bytes
        if self.prefix and remaining > 0:
            head = self.prefix[:remaining]
            self.bytes_read += len(head)
            remaining -= len(head)
            if self.yield_control:
                await asyncio.sleep(0)
            yield head
        chunk = b"a" * self.chunk_size
        while remaining > 0:
            if self.yield_control:
                await asyncio.sleep(0)
            n = min(remaining, self.chunk_size)
            data = chunk if n == self.chunk_size else b"a" * n
            self.bytes_read += n
            remaining -= n
            yield data


class BatchedChatGPTUploadTests(unittest.IsolatedAsyncioTestCase):
    async def test_multi_attachment_edit_image_batches_dedups_and_runs_concurrently(self):
        files_by_id = {
            "file-png": PNG_BYTES,
            "file-jpg": JPEG_BYTES,
            "file-webp": WEBP_BYTES,
        }
        account_calls = 0
        upload_url_requests: list[list[dict[str, str]]] = []
        downloaded_ids: list[str] = []
        uploaded_payloads: dict[str, tuple[bytes, str | None, str | None]] = {}
        forwarded_editor_payload: dict | None = None

        active_gets = 0
        max_active_gets = 0
        active_puts = 0
        max_active_puts = 0

        async def handler(request: httpx.Request) -> httpx.Response:
            nonlocal account_calls, forwarded_editor_payload
            nonlocal active_gets, max_active_gets, active_puts, max_active_puts

            if request.url.path == "/v1/account":
                account_calls += 1
                return httpx.Response(200, json={"id": "acct-1", "credits": 100, "tier": "pro"})

            if request.url.host == "files.oaiusercontent.com":
                active_gets += 1
                max_active_gets = max(max_active_gets, active_gets)
                try:
                    await asyncio.sleep(0.03)
                    fid = request.url.path.lstrip("/")
                    downloaded_ids.append(fid)
                    return httpx.Response(200, content=files_by_id[fid])
                finally:
                    active_gets -= 1

            if request.url.path == "/v1/files/upload-urls":
                items = json.loads(request.content)["items"]
                upload_url_requests.append(items)
                return httpx.Response(200, json={"items": [
                    {
                        "upload_url": f"https://videos.magichour.ai/up/{i}.{item['extension']}?sig=ok",
                        "file_path": f"api-assets/acct/{i}.{item['extension']}",
                        "expires_at": "2030-01-01T00:00:00Z",
                    }
                    for i, item in enumerate(items)
                ]})

            if request.method == "PUT" and request.url.host == "videos.magichour.ai":
                active_puts += 1
                max_active_puts = max(max_active_puts, active_puts)
                try:
                    await asyncio.sleep(0.03)
                    uploaded_payloads[request.url.path] = (
                        request.content,
                        request.headers.get("content-length"),
                        request.headers.get("transfer-encoding"),
                    )
                    return httpx.Response(200)
                finally:
                    active_puts -= 1

            if request.url.path == "/v1/ai-image-editor":
                forwarded_editor_payload = json.loads(request.content)
                return httpx.Response(200, json={"id": "img-1", "credits_charged": 5})

            raise AssertionError(f"Unexpected request: {request.method} {request.url}")

        transport = httpx.MockTransport(handler)
        token = _authorization_header.set("Bearer test-token")
        try:
            with (
                patch("httpx.AsyncClient", side_effect=lambda *a, **kw: ORIG_ASYNC_CLIENT(*a, **{**kw, "transport": transport})),
                patch(
                    "mcp_magichour.openapi_server.build_api_client",
                    side_effect=lambda: ORIG_ASYNC_CLIENT(
                        base_url="https://api.example.test",
                        auth=BearerPassthroughAuth(),
                        transport=transport,
                    ),
                ),
            ):
                server = create_mcp()
                async with Client(server) as caller:
                    # Include a duplicate attachment to verify deduplication + exact ordering.
                    images = [
                        {"download_url": "https://files.oaiusercontent.com/file-png?sig=1", "file_id": "file-png"},
                        {"download_url": "https://files.oaiusercontent.com/file-jpg?sig=2", "file_id": "file-jpg"},
                        {"download_url": "https://files.oaiusercontent.com/file-png?sig=1", "file_id": "file-png"},
                        {"download_url": "https://files.oaiusercontent.com/file-webp?sig=3", "file_id": "file-webp"},
                    ]
                    result = await caller.call_tool("edit_image", {"images": images, "style": {"prompt": "merge"}})
                    self.assertFalse(result.is_error)
        finally:
            _authorization_header.reset(token)

        self.assertEqual(account_calls, 1)
        self.assertEqual(len(upload_url_requests), 1)
        self.assertEqual(
            upload_url_requests[0],
            [
                {"type": "image", "extension": "png"},
                {"type": "image", "extension": "jpg"},
                {"type": "image", "extension": "webp"},
            ],
        )
        self.assertEqual(sorted(downloaded_ids), ["file-jpg", "file-png", "file-webp"])
        self.assertGreater(max_active_gets, 1)
        self.assertGreater(max_active_puts, 1)
        self.assertEqual(
            forwarded_editor_payload["assets"]["image_file_paths"],
            [
                "api-assets/acct/0.png",
                "api-assets/acct/1.jpg",
                "api-assets/acct/0.png",
                "api-assets/acct/2.webp",
            ],
        )
        for path, expected_bytes in (
            ("/up/0.png", PNG_BYTES),
            ("/up/1.jpg", JPEG_BYTES),
            ("/up/2.webp", WEBP_BYTES),
        ):
            body, content_length, transfer_encoding = uploaded_payloads[path]
            self.assertEqual(body, expected_bytes)
            self.assertEqual(content_length, str(len(expected_bytes)))
            self.assertIsNone(transfer_encoding)

    async def test_multi_attachment_validates_all_hosts_before_account_check(self):
        requests: list[str] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            requests.append(str(request.url))
            return httpx.Response(200)

        transport = httpx.MockTransport(handler)
        token = _authorization_header.set("Bearer test-token")
        try:
            with (
                patch("httpx.AsyncClient", side_effect=lambda *a, **kw: ORIG_ASYNC_CLIENT(*a, **{**kw, "transport": transport})),
                patch(
                    "mcp_magichour.openapi_server.build_api_client",
                    side_effect=lambda: ORIG_ASYNC_CLIENT(
                        base_url="https://api.example.test",
                        auth=BearerPassthroughAuth(),
                        transport=transport,
                    ),
                ),
            ):
                server = create_mcp()
                async with Client(server) as caller:
                    images = [
                        {"download_url": "https://files.oaiusercontent.com/good?sig=1", "file_id": "good"},
                        {"download_url": "https://evil.example.test/bad?sig=2", "file_id": "bad"},
                    ]
                    with self.assertRaisesRegex(ToolError, "unsupported host"):
                        await caller.call_tool("edit_image", {"images": images, "style": {"prompt": "merge"}})
        finally:
            _authorization_header.reset(token)

        self.assertEqual(requests, [])

    async def test_multi_attachment_401_from_api_propagates_oauth_challenge(self):
        for fail_path in ("/v1/account", "/v1/files/upload-urls"):
            with self.subTest(fail_path=fail_path):
                async def handler(request: httpx.Request, *, target=fail_path) -> httpx.Response:
                    if request.url.path == target:
                        return httpx.Response(401, json={"code": "unauthorized", "message": "Unauthorized"})
                    if request.url.path == "/v1/account":
                        return httpx.Response(200, json={"id": "acct-1", "credits": 100, "tier": "pro"})
                    if request.url.host == "files.oaiusercontent.com":
                        return httpx.Response(200, content=PNG_BYTES)
                    raise AssertionError(f"Unexpected: {request.method} {request.url}")

                transport = httpx.MockTransport(handler)
                token = _authorization_header.set("Bearer expired-token")
                try:
                    with (
                        patch("httpx.AsyncClient", side_effect=lambda *a, **kw: ORIG_ASYNC_CLIENT(*a, **{**kw, "transport": transport})),
                        patch(
                            "mcp_magichour.openapi_server.build_api_client",
                            side_effect=lambda: ORIG_ASYNC_CLIENT(
                                base_url="https://api.example.test",
                                auth=BearerPassthroughAuth(),
                                transport=transport,
                            ),
                        ),
                        patch("mcp_magichour.oauth_compat.OAuthSettings.from_env", return_value=type("S", (), {"issuer_url": "https://mcp.example"})()),
                    ):
                        server = create_mcp()
                        async with Client(server) as caller:
                            images = [
                                {"download_url": "https://files.oaiusercontent.com/f1?sig=1", "file_id": "f1"},
                                {"download_url": "https://files.oaiusercontent.com/f2?sig=2", "file_id": "f2"},
                            ]
                            result = await caller.call_tool(
                                "edit_image",
                                {"images": images, "style": {"prompt": "merge"}},
                                raise_on_error=False,
                            )
                finally:
                    _authorization_header.reset(token)

                self.assertTrue(result.is_error)
                self.assertIn("Authentication required (HTTP 401)", result.content[0].text)
                self.assertIn("mcp/www_authenticate", result.meta or {})

    async def test_multi_attachment_expired_link_raises_friendly_error_and_skips_upload_urls(self):
        upload_url_calls = 0

        async def handler(request: httpx.Request) -> httpx.Response:
            nonlocal upload_url_calls
            if request.url.path == "/v1/account":
                return httpx.Response(200, json={"id": "acct-1", "credits": 100, "tier": "pro"})
            if request.url.path == "/f1":
                await asyncio.sleep(0.05)
                return httpx.Response(200, content=PNG_BYTES)
            if request.url.path == "/f2":
                return httpx.Response(410)
            if request.url.path == "/v1/files/upload-urls":
                upload_url_calls += 1
                return httpx.Response(200, json={"items": []})
            raise AssertionError(f"Unexpected: {request.method} {request.url}")

        transport = httpx.MockTransport(handler)
        token = _authorization_header.set("Bearer test-token")
        try:
            with (
                patch("httpx.AsyncClient", side_effect=lambda *a, **kw: ORIG_ASYNC_CLIENT(*a, **{**kw, "transport": transport})),
                patch(
                    "mcp_magichour.openapi_server.build_api_client",
                    side_effect=lambda: ORIG_ASYNC_CLIENT(
                        base_url="https://api.example.test",
                        auth=BearerPassthroughAuth(),
                        transport=transport,
                    ),
                ),
            ):
                server = create_mcp()
                async with Client(server) as caller:
                    images = [
                        {"download_url": "https://files.oaiusercontent.com/f1?sig=1", "file_id": "f1"},
                        {"download_url": "https://files.oaiusercontent.com/f2?sig=2", "file_id": "f2"},
                    ]
                    with self.assertRaisesRegex(ToolError, "attached image can no longer be read"):
                        await caller.call_tool("edit_image", {"images": images, "style": {"prompt": "merge"}})
        finally:
            _authorization_header.reset(token)

        self.assertEqual(upload_url_calls, 0)

    async def test_multi_attachment_rejects_untrusted_upload_url_before_any_put(self):
        put_calls = 0

        async def handler(request: httpx.Request) -> httpx.Response:
            nonlocal put_calls
            if request.url.path == "/v1/account":
                return httpx.Response(200, json={"id": "acct-1", "credits": 100, "tier": "pro"})
            if request.url.host == "files.oaiusercontent.com":
                return httpx.Response(200, content=PNG_BYTES)
            if request.url.path == "/v1/files/upload-urls":
                return httpx.Response(200, json={"items": [
                    {"upload_url": "https://videos.magichour.ai/up/0.png", "file_path": "p0", "expires_at": "2030-01-01T00:00:00Z"},
                    {"upload_url": "https://evil.example.test/up/1.png", "file_path": "p1", "expires_at": "2030-01-01T00:00:00Z"},
                ]})
            if request.method == "PUT":
                put_calls += 1
                return httpx.Response(200)
            raise AssertionError(f"Unexpected: {request.method} {request.url}")

        transport = httpx.MockTransport(handler)
        token = _authorization_header.set("Bearer test-token")
        try:
            with (
                patch("httpx.AsyncClient", side_effect=lambda *a, **kw: ORIG_ASYNC_CLIENT(*a, **{**kw, "transport": transport})),
                patch(
                    "mcp_magichour.openapi_server.build_api_client",
                    side_effect=lambda: ORIG_ASYNC_CLIENT(
                        base_url="https://api.example.test",
                        auth=BearerPassthroughAuth(),
                        transport=transport,
                    ),
                ),
            ):
                server = create_mcp()
                async with Client(server) as caller:
                    images = [
                        {"download_url": "https://files.oaiusercontent.com/f1?sig=1", "file_id": "f1"},
                        {"download_url": "https://files.oaiusercontent.com/f2?sig=2", "file_id": "f2"},
                    ]
                    with self.assertRaisesRegex(ToolError, "Magic Hour upload destination: unsupported host"):
                        await caller.call_tool("edit_image", {"images": images, "style": {"prompt": "merge"}})
        finally:
            _authorization_header.reset(token)

        self.assertEqual(put_calls, 0)

    async def test_multi_attachment_timeout_uses_middleware_timeout_message(self):
        async def slow_wait_for(coro, *args, **kwargs):
            coro.close()
            raise asyncio.TimeoutError

        token = _authorization_header.set("Bearer test-token")
        try:
            with patch("mcp_magichour.openapi_server.asyncio.wait_for", side_effect=slow_wait_for):
                server = create_mcp()
                async with Client(server) as caller:
                    images = [
                        {"download_url": "https://files.oaiusercontent.com/f1?sig=1", "file_id": "f1"},
                    ]
                    with self.assertRaisesRegex(
                        ToolError,
                        "Attachment upload timed out\\. Attach the files again and keep the requested settings\\.",
                    ):
                        await caller.call_tool("edit_image", {"images": images, "style": {"prompt": "merge"}})
        finally:
            _authorization_header.reset(token)


class ConcurrentInlinePreviewTests(unittest.IsolatedAsyncioTestCase):
    async def test_inline_previews_fetch_concurrently_and_preserve_order(self):
        active = 0
        max_active = 0
        delays = {"0.png": 0.06, "1.png": 0.04, "2.png": 0.02, "3.png": 0.01}

        async def fake_fetch(url: str, expected_prefix: str, max_bytes: int):
            nonlocal active, max_active
            name = url.rsplit("/", 1)[1].split("?")[0]
            active += 1
            max_active = max(max_active, active)
            try:
                await asyncio.sleep(delays[name])
                return f"img-{name}".encode(), "image/png"
            finally:
                active -= 1

        project = {
            "id": "img-4",
            "status": "complete",
            "downloads": [{"url": f"https://videos.magichour.ai/out/{i}.png?sig=1"} for i in range(4)],
        }
        with patch("mcp_magichour.openapi_server._fetch_media_bytes", side_effect=fake_fetch):
            result = await _project_to_tool_result(
                "image",
                project,
                include_inline_downloads=True,
                max_inline_downloads=4,
                max_bytes_per_download=DEFAULT_MEDIA_FETCH_MAX_BYTES,
            )

        self.assertGreater(max_active, 1)
        inlined = [base64.b64decode(item.data) for item in result.content if item.type == "image"]
        self.assertEqual(inlined, [b"img-0.png", b"img-1.png", b"img-2.png", b"img-3.png"])

    async def test_inline_previews_enforce_8mib_budget_deterministically_in_index_order(self):
        mb = 1024 * 1024
        # Later items finish faster, but budget decisions must follow index order:
        # item 0 (5 MiB) -> accepted (3 MiB left)
        # item 1 (5 MiB) -> exceeds remaining 3 MiB -> error message, still 3 MiB left
        # item 2 (1 MiB) -> accepted (2 MiB left)
        payloads = {
            "0.png": (0.05, b"A" * (5 * mb)),
            "1.png": (0.01, b"B" * (5 * mb)),
            "2.png": (0.02, b"C" * (1 * mb)),
        }

        async def fake_fetch(url: str, expected_prefix: str, max_bytes: int):
            name = url.rsplit("/", 1)[1].split("?")[0]
            delay, data = payloads[name]
            await asyncio.sleep(delay)
            return data, "image/png"

        project = {
            "id": "img-budget",
            "status": "complete",
            "downloads": [{"url": f"https://videos.magichour.ai/out/{i}.png?sig=1"} for i in range(3)],
        }
        with patch("mcp_magichour.openapi_server._fetch_media_bytes", side_effect=fake_fetch):
            result = await _project_to_tool_result(
                "image",
                project,
                include_inline_downloads=True,
                max_inline_downloads=4,
                max_bytes_per_download=DEFAULT_MEDIA_FETCH_MAX_BYTES,
            )

        # First 2 blocks are status + download guidance; remaining blocks reflect indices 1, 2, 3.
        preview_blocks = result.content[2:]
        self.assertEqual([block.type for block in preview_blocks], ["image", "text", "image"])
        self.assertEqual(len(base64.b64decode(preview_blocks[0].data)), 5 * mb)
        self.assertIn("Inline image download 2 could not be fetched", preview_blocks[1].text)
        self.assertIn(f"{5 * mb} bytes > {3 * mb} bytes", preview_blocks[1].text)
        self.assertEqual(len(base64.b64decode(preview_blocks[2].data)), 1 * mb)

    async def test_inline_previews_stop_at_zero_remaining_budget_and_skip_next_wave(self):
        mb = 1024 * 1024
        fetched_indices: list[int] = []

        async def fake_fetch(url: str, expected_prefix: str, max_bytes: int):
            idx = int(url.rsplit("/", 1)[1].split(".")[0])
            fetched_indices.append(idx)
            # Items 0 and 1 together consume the entire 8 MiB budget.
            size = 4 * mb if idx < 2 else 1 * mb
            return b"X" * size, "image/png"

        total_urls = MEDIA_TRANSFER_CONCURRENCY + 2
        project = {
            "id": "img-full",
            "status": "complete",
            "downloads": [{"url": f"https://videos.magichour.ai/out/{i}.png?sig=1"} for i in range(total_urls)],
        }
        with patch("mcp_magichour.openapi_server._fetch_media_bytes", side_effect=fake_fetch):
            result = await _project_to_tool_result(
                "image",
                project,
                include_inline_downloads=True,
                max_inline_downloads=total_urls,
                max_bytes_per_download=DEFAULT_MEDIA_FETCH_MAX_BYTES,
            )

        preview_blocks = result.content[2:]
        self.assertEqual([block.type for block in preview_blocks], ["image", "image", "text"])
        self.assertEqual(
            preview_blocks[2].text,
            "Inline preview limit reached. Use exact_download_urls for the remaining outputs.",
        )
        # Wave 2 URLs should never have been requested after wave 1 exhausted the budget.
        self.assertTrue(all(idx < MEDIA_TRANSFER_CONCURRENCY for idx in fetched_indices))

    async def test_inline_previews_isolate_single_failure_without_cancelling_siblings(self):
        async def fake_fetch(url: str, expected_prefix: str, max_bytes: int):
            idx = int(url.rsplit("/", 1)[1].split(".")[0])
            if idx == 1:
                raise RuntimeError("synthetic fetch failure")
            await asyncio.sleep(0.02)
            return f"img-{idx}".encode(), "image/png"

        project = {
            "id": "img-partial",
            "status": "complete",
            "downloads": [{"url": f"https://videos.magichour.ai/out/{i}.png?sig=1"} for i in range(4)],
        }
        with patch("mcp_magichour.openapi_server._fetch_media_bytes", side_effect=fake_fetch):
            result = await _project_to_tool_result(
                "image",
                project,
                include_inline_downloads=True,
                max_inline_downloads=4,
                max_bytes_per_download=DEFAULT_MEDIA_FETCH_MAX_BYTES,
            )

        preview_blocks = result.content[2:]
        self.assertEqual([block.type for block in preview_blocks], ["image", "text", "image", "image"])
        self.assertEqual(base64.b64decode(preview_blocks[0].data), b"img-0")
        self.assertIn("Inline image download 2 could not be fetched: synthetic fetch failure", preview_blocks[1].text)
        self.assertEqual(base64.b64decode(preview_blocks[2].data), b"img-2")
        self.assertEqual(base64.b64decode(preview_blocks[3].data), b"img-3")


class VideoEditBatchAndConcurrencyTests(unittest.IsolatedAsyncioTestCase):
    async def test_join_videos_fetches_and_downloads_concurrently_and_batches_save_upload(self):
        upload_url_calls: list[list[dict[str, str]]] = []
        active_meta = 0
        max_active_meta = 0
        active_downloads = 0
        max_active_downloads = 0
        active_puts = 0
        max_active_puts = 0

        async def handler(request: httpx.Request) -> httpx.Response:
            nonlocal active_meta, max_active_meta
            nonlocal active_downloads, max_active_downloads
            nonlocal active_puts, max_active_puts

            if request.url.path.startswith("/v1/video-projects/"):
                active_meta += 1
                max_active_meta = max(max_active_meta, active_meta)
                try:
                    await asyncio.sleep(0.03)
                    pid = request.url.path.rsplit("/", 1)[1]
                    return httpx.Response(200, json={
                        "id": pid,
                        "status": "complete",
                        "downloads": [{"url": f"https://videos.magichour.ai/clips/{pid}.mp4?sig=1"}],
                    })
                finally:
                    active_meta -= 1

            if request.method == "GET" and request.url.host == "videos.magichour.ai":
                active_downloads += 1
                max_active_downloads = max(max_active_downloads, active_downloads)
                try:
                    await asyncio.sleep(0.03)
                    return httpx.Response(200, content=MP4_BYTES, headers={"Content-Length": str(len(MP4_BYTES))})
                finally:
                    active_downloads -= 1

            if request.url.path == "/v1/files/upload-urls":
                items = json.loads(request.content)["items"]
                upload_url_calls.append(items)
                return httpx.Response(200, json={"items": [
                    {
                        "upload_url": f"https://videos.magichour.ai/out/{i}.{item['extension']}?sig=ok",
                        "file_path": f"api-assets/out/{i}.{item['extension']}",
                        "expires_at": "2030-01-01T00:00:00Z",
                    }
                    for i, item in enumerate(items)
                ]})

            if request.method == "PUT" and request.url.host == "videos.magichour.ai":
                active_puts += 1
                max_active_puts = max(max_active_puts, active_puts)
                try:
                    await asyncio.sleep(0.03)
                    return httpx.Response(200)
                finally:
                    active_puts -= 1

            if request.url.path == "/v1/video-import":
                payload = json.loads(request.content)
                self.assertEqual(
                    payload["assets"],
                    {"video_file_path": "api-assets/out/0.mp4", "image_file_path": "api-assets/out/1.jpg"},
                )
                return httpx.Response(200, json={"id": "joined-job"})

            raise AssertionError(f"Unexpected: {request.method} {request.url}")

        transport = httpx.MockTransport(handler)
        token = _authorization_header.set("Bearer test-token")
        try:
            with (
                patch("httpx.AsyncClient", side_effect=lambda *a, **kw: ORIG_ASYNC_CLIENT(*a, **{**kw, "transport": transport})),
                patch(
                    "mcp_magichour.openapi_server.build_api_client",
                    side_effect=lambda: ORIG_ASYNC_CLIENT(
                        base_url="https://api.example.test",
                        auth=BearerPassthroughAuth(),
                        transport=transport,
                    ),
                ),
            ):
                server = create_mcp()
                async with Client(server) as caller:
                    result = await caller.call_tool("join_videos", {"ids": ["clip-1", "clip-2", "clip-3"]})
                    self.assertFalse(result.is_error)
                    self.assertEqual(result.structured_content["id"], "joined-job")
        finally:
            _authorization_header.reset(token)

        self.assertGreater(max_active_meta, 1)
        self.assertGreater(max_active_downloads, 1)
        self.assertGreater(max_active_puts, 1)
        self.assertEqual(
            upload_url_calls,
            [[{"type": "video", "extension": "mp4"}, {"type": "image", "extension": "jpg"}]],
        )

    async def test_from_project_video_enforces_shared_200mib_limit_across_concurrent_streams(self):
        streams: list[CountingStream] = []
        each_size = 80 * 1024 * 1024  # 3 * 80 MiB = 240 MiB > 200 MiB

        async def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.startswith("/v1/video-projects/"):
                pid = request.url.path.rsplit("/", 1)[1]
                return httpx.Response(200, json={
                    "id": pid,
                    "status": "complete",
                    "downloads": [{"url": f"https://videos.magichour.ai/big/{pid}.mp4?sig=1"}],
                })
            if request.url.host == "videos.magichour.ai":
                stream = CountingStream(each_size, yield_control=True)
                streams.append(stream)
                return httpx.Response(
                    200,
                    headers={"Content-Type": "video/mp4", "Content-Length": str(each_size)},
                    stream=stream,
                )
            raise AssertionError(f"Unexpected: {request.method} {request.url}")

        transport = httpx.MockTransport(handler)
        token = _authorization_header.set("Bearer test-token")
        try:
            async with (
                ORIG_ASYNC_CLIENT(base_url="https://api.example.test", transport=transport) as api,
                ORIG_ASYNC_CLIENT(transport=transport) as files,
            ):
                with self.assertRaisesRegex(ToolError, "200 MiB limit"):
                    await _from_project_video(
                        api,
                        files,
                        ["v1", "v2", "v3"],
                        lambda paths, folder: paths,
                    )
        finally:
            _authorization_header.reset(token)

        # Third header declares total 240 MiB > 200 MiB; total bytes read across all streams stays tiny.
        total_read = sum(s.bytes_read for s in streams)
        self.assertLess(total_read, 1024 * 1024)

    async def test_from_project_video_enforces_shared_limit_when_content_length_absent(self):
        # Two concurrent streams without Content-Length each yielding 180 KiB against a 256 KiB shared cap.
        async def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.startswith("/v1/video-projects/"):
                pid = request.url.path.rsplit("/", 1)[1]
                return httpx.Response(200, json={
                    "id": pid,
                    "status": "complete",
                    "downloads": [{"url": f"https://videos.magichour.ai/stream/{pid}.mp4?sig=1"}],
                })
            if request.url.host == "videos.magichour.ai":
                return httpx.Response(
                    200,
                    headers={"Content-Type": "video/mp4"},
                    stream=CountingStream(180 * 1024, chunk_size=16 * 1024),
                )
            raise AssertionError(f"Unexpected: {request.method} {request.url}")

        transport = httpx.MockTransport(handler)
        token = _authorization_header.set("Bearer test-token")
        try:
            with patch("mcp_magichour.openapi_server.FRAME_SOURCE_MAX_BYTES", 256 * 1024):
                async with (
                    ORIG_ASYNC_CLIENT(base_url="https://api.example.test", transport=transport) as api,
                    ORIG_ASYNC_CLIENT(transport=transport) as files,
                ):
                    with self.assertRaisesRegex(ToolError, "200 MiB limit"):
                        await _from_project_video(
                            api,
                            files,
                            ["v1", "v2"],
                            lambda paths, folder: paths,
                        )
        finally:
            _authorization_header.reset(token)


class EarlyContentLengthRejectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_fetch_media_bytes_rejects_oversized_content_length_with_zero_bytes_read(self):
        stream = CountingStream(50 * 1024 * 1024)

        async def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"Content-Type": "video/mp4", "Content-Length": str(50 * 1024 * 1024)},
                stream=stream,
            )

        transport = httpx.MockTransport(handler)
        with patch("httpx.AsyncClient", side_effect=lambda *a, **kw: ORIG_ASYNC_CLIENT(*a, **{**kw, "transport": transport})):
            with self.assertRaises(InlineMediaTooLargeError):
                await _fetch_media_bytes(
                    "https://videos.magichour.ai/big.mp4?sig=1",
                    expected_prefix="video/",
                    max_bytes=DEFAULT_MEDIA_FETCH_MAX_BYTES,
                )

        self.assertEqual(stream.bytes_read, 0)

    async def test_fetch_media_bytes_still_enforces_streaming_limit_when_content_length_missing_or_inaccurate(self):
        for headers in (
            {"Content-Type": "image/png"},
            {"Content-Type": "image/png", "Content-Length": "not-an-int"},
            {"Content-Type": "image/png", "Content-Length": "100"},
        ):
            with self.subTest(headers=headers):
                stream = CountingStream(4096, chunk_size=512)
                transport = httpx.MockTransport(lambda req, h=headers, s=stream: httpx.Response(200, headers=h, stream=s))
                with patch("httpx.AsyncClient", side_effect=lambda *a, **kw: ORIG_ASYNC_CLIENT(*a, **{**kw, "transport": transport})):
                    with self.assertRaises(InlineMediaTooLargeError):
                        await _fetch_media_bytes(
                            "https://videos.magichour.ai/lie.png?sig=1",
                            expected_prefix="image/",
                            max_bytes=1024,
                        )
                self.assertGreater(stream.bytes_read, 1024)
                self.assertLess(stream.bytes_read, 4096)

    async def test_upload_chatgpt_media_rejects_oversized_content_length_with_zero_bytes_read(self):
        stream = CountingStream(CHATGPT_UPLOAD_MAX_BYTES + 5 * 1024 * 1024)

        async def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/v1/account":
                return httpx.Response(200, json={"id": "acct-1", "credits": 100, "tier": "pro"})
            if request.url.host == "files.oaiusercontent.com":
                return httpx.Response(
                    200,
                    headers={"Content-Type": "video/mp4", "Content-Length": str(stream.total_bytes)},
                    stream=stream,
                )
            raise AssertionError(f"Unexpected: {request.method} {request.url}")

        transport = httpx.MockTransport(handler)
        token = _authorization_header.set("Bearer test-token")
        try:
            with (
                patch("httpx.AsyncClient", side_effect=lambda *a, **kw: ORIG_ASYNC_CLIENT(*a, **{**kw, "transport": transport})),
                patch(
                    "mcp_magichour.openapi_server.build_api_client",
                    side_effect=lambda: ORIG_ASYNC_CLIENT(
                        base_url="https://api.example.test",
                        auth=BearerPassthroughAuth(),
                        transport=transport,
                    ),
                ),
            ):
                server = create_mcp()
                async with Client(server) as caller:
                    with self.assertRaisesRegex(ToolError, "20 MiB upload limit"):
                        await caller.call_tool("upload_chatgpt_media", {
                            "file": {"download_url": "https://files.oaiusercontent.com/big.mp4?sig=1", "file_id": "f1"},
                            "media_type": "video",
                        })
        finally:
            _authorization_header.reset(token)

        self.assertEqual(stream.bytes_read, 0)

    async def test_upload_chatgpt_media_still_enforces_streaming_limit_when_content_length_inaccurate(self):
        stream = CountingStream(128 * 1024, chunk_size=16 * 1024)

        async def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/v1/account":
                return httpx.Response(200, json={"id": "acct-1", "credits": 100, "tier": "pro"})
            if request.url.host == "files.oaiusercontent.com":
                return httpx.Response(
                    200,
                    headers={"Content-Type": "video/mp4", "Content-Length": "1024"},
                    stream=stream,
                )
            raise AssertionError(f"Unexpected: {request.method} {request.url}")

        transport = httpx.MockTransport(handler)
        token = _authorization_header.set("Bearer test-token")
        try:
            with (
                patch("mcp_magichour.openapi_server.CHATGPT_UPLOAD_MAX_BYTES", 64 * 1024),
                patch("httpx.AsyncClient", side_effect=lambda *a, **kw: ORIG_ASYNC_CLIENT(*a, **{**kw, "transport": transport})),
                patch(
                    "mcp_magichour.openapi_server.build_api_client",
                    side_effect=lambda: ORIG_ASYNC_CLIENT(
                        base_url="https://api.example.test",
                        auth=BearerPassthroughAuth(),
                        transport=transport,
                    ),
                ),
            ):
                server = create_mcp()
                async with Client(server) as caller:
                    with self.assertRaisesRegex(ToolError, "20 MiB upload limit"):
                        await caller.call_tool("upload_chatgpt_media", {
                            "file": {"download_url": "https://files.oaiusercontent.com/lie.mp4?sig=1", "file_id": "f1"},
                            "media_type": "video",
                        })
        finally:
            _authorization_header.reset(token)

        self.assertGreater(stream.bytes_read, 64 * 1024)
        self.assertLess(stream.bytes_read, 128 * 1024)

    async def test_from_project_video_rejects_oversized_content_length_with_zero_bytes_read(self):
        stream = CountingStream(FRAME_SOURCE_MAX_BYTES + 10 * 1024 * 1024)

        async def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/v1/video-projects/huge-1":
                return httpx.Response(200, json={
                    "id": "huge-1",
                    "status": "complete",
                    "downloads": [{"url": "https://videos.magichour.ai/huge.mp4?sig=1"}],
                })
            if request.url.host == "videos.magichour.ai":
                return httpx.Response(
                    200,
                    headers={"Content-Type": "video/mp4", "Content-Length": str(stream.total_bytes)},
                    stream=stream,
                )
            raise AssertionError(f"Unexpected: {request.method} {request.url}")

        transport = httpx.MockTransport(handler)
        token = _authorization_header.set("Bearer test-token")
        try:
            async with (
                ORIG_ASYNC_CLIENT(base_url="https://api.example.test", transport=transport) as api,
                ORIG_ASYNC_CLIENT(transport=transport) as files,
            ):
                with self.assertRaisesRegex(ToolError, "200 MiB limit"):
                    await _from_project_video(api, files, "huge-1", lambda path, folder: path)
        finally:
            _authorization_header.reset(token)

        self.assertEqual(stream.bytes_read, 0)


if __name__ == "__main__":
    unittest.main()
