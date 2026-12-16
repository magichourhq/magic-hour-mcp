"""Tests for batched/concurrent media transfers and early Content-Length rejection."""

import asyncio
import base64
import contextlib
import json
import unittest
from collections import defaultdict
from pathlib import Path
from unittest.mock import patch

import httpx
from fastmcp import Client
from fastmcp.exceptions import ToolError

import mcp_magichour.openapi_server as srv
from mcp_magichour.openapi_auth import BearerPassthroughAuth, _authorization_header

API = "https://api.example.test"
MEDIA = "https://videos.magichour.ai"
CHATGPT = "https://files.oaiusercontent.com"
FIXTURES = Path(__file__).parent / "fixtures"
PNG_BYTES = (FIXTURES / "agent-smoke.png").read_bytes()
MP4_BYTES = (FIXTURES / "agent-smoke.mp4").read_bytes()
JPEG_BYTES = b"\xff\xd8\xff\xe0" + b"\x00" * 32
WEBP_BYTES = b"RIFF\x24\x00\x00\x00WEBPVP8 " + b"\x00" * 24
KIB, MIB = 1024, 1024 * 1024
REAL_CLIENT = httpx.AsyncClient


class CountingStream(httpx.AsyncByteStream):
    """Yields `size` bytes lazily, counting what the reader actually consumed."""

    def __init__(self, size: int, chunk: int = 64 * KIB) -> None:
        self.size, self.chunk, self.read = size, chunk, 0

    async def __aiter__(self):
        while self.read < self.size:
            await asyncio.sleep(0)   # let concurrent streams interleave
            n = min(self.chunk, self.size - self.read)
            self.read += n
            yield b"a" * n


class FakeHTTP:
    """One MockTransport behind every httpx client. Routes match by method and URL prefix (the
    latest registration wins), with per-route delay, headers, status, body, JSON or a lazily read
    stream. Records every request and the peak number of in-flight requests per group."""

    def __init__(self) -> None:
        self.routes: list[tuple[str, str, dict]] = []
        self.requests: list[httpx.Request] = []
        self.active: dict[str, int] = defaultdict(int)
        self.peak: dict[str, int] = defaultdict(int)
        self.streams: dict[str, CountingStream] = {}
        self.on("GET", "/v1/account", json={"id": "acct-1", "credits": 100, "tier": "pro"})

    def on(self, method: str, url: str, **spec) -> "FakeHTTP":
        self.routes.insert(0, (method, url if url.startswith("https://") else API + url, spec))
        return self

    def upload_urls(self) -> "FakeHTTP":
        def echo(request: httpx.Request) -> httpx.Response:
            items = json.loads(request.content)["items"]
            return httpx.Response(200, json={"items": [
                {"upload_url": f"{MEDIA}/up/{i}.{it['extension']}?sig=ok", "file_path": f"api-assets/acct/{i}.{it['extension']}",
                 "expires_at": "2030-01-01T00:00:00Z"} for i, it in enumerate(items)
            ]})
        return self.on("POST", "/v1/files/upload-urls", respond=echo).on("PUT", f"{MEDIA}/up/", delay=0.03)

    def video_projects(self, **spec) -> "FakeHTTP":
        """Every video project is complete with one download at MEDIA/clips/<id>.mp4, served per `spec`."""
        def project(request: httpx.Request) -> httpx.Response:
            pid = request.url.path.rsplit("/", 1)[1]
            return httpx.Response(200, json={"id": pid, "status": "complete", "downloads": [{"url": f"{MEDIA}/clips/{pid}.mp4?sig=1"}]})
        return self.on("GET", "/v1/video-projects/", respond=project, delay=0.03).on("GET", f"{MEDIA}/clips/", **spec)

    def calls(self, method: str, url: str) -> list[httpx.Request]:
        url = url if url.startswith("https://") else API + url
        return [r for r in self.requests if r.method == method and str(r.url).startswith(url)]

    async def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        bare = str(request.url.copy_with(query=None))
        spec, prefix = next(((s, p) for m, p, s in self.routes if m == request.method and bare.startswith(p)), (None, None))
        if spec is None:
            raise AssertionError(f"Unexpected request: {request.method} {request.url}")
        group = spec.get("group", f"{request.method} {prefix}")
        self.active[group] += 1
        self.peak[group] = max(self.peak[group], self.active[group])
        try:
            await asyncio.sleep(spec.get("delay", 0))
            if "respond" in spec:
                return spec["respond"](request)
            status, headers = spec.get("status", 200), spec.get("headers", {})
            if "stream" in spec:
                self.streams[bare] = CountingStream(spec["stream"], spec.get("chunk", 64 * KIB))
                return httpx.Response(status, headers=headers, stream=self.streams[bare])
            if "json" in spec:
                return httpx.Response(status, json=spec["json"])
            return httpx.Response(status, headers=headers, content=spec.get("body", b""))
        finally:
            self.active[group] -= 1


class FakeHTTPTestCase(unittest.IsolatedAsyncioTestCase):
    """Routes httpx.AsyncClient and build_api_client to `self.http`; replace it for a fresh fake."""

    def setUp(self) -> None:
        self.http = FakeHTTP()
        transport = lambda: httpx.MockTransport(lambda request: self.http.handle(request))  # noqa: E731
        for target, fake in (
            ("httpx.AsyncClient", lambda *a, **kw: REAL_CLIENT(*a, **{**kw, "transport": transport()})),
            ("mcp_magichour.openapi_server.build_api_client",
             lambda: REAL_CLIENT(base_url=API, auth=BearerPassthroughAuth(), transport=transport())),
        ):
            patcher = patch(target, side_effect=fake)
            patcher.start()
            self.addCleanup(patcher.stop)
        token = _authorization_header.set("Bearer test-token")
        self.addCleanup(_authorization_header.reset, token)

    async def tool(self, name: str, arguments: dict, **kwargs):
        async with Client(srv.create_mcp()) as caller:
            return await caller.call_tool(name, arguments, **kwargs)

    async def project_videos(self, ids: list[str]):
        async with srv.build_api_client() as api, httpx.AsyncClient() as files:
            return await srv._from_project_video(api, files, ids, lambda paths, folder: paths)

    async def previews(self, count: int):
        project = {"id": "img", "status": "complete", "downloads": [{"url": f"{MEDIA}/out/{i}.png?sig=1"} for i in range(count)]}
        result = await srv._project_to_tool_result(
            "image", project, include_inline_downloads=True, max_inline_downloads=count,
            max_bytes_per_download=srv.DEFAULT_MEDIA_FETCH_MAX_BYTES,
        )
        return result.content[2:]   # after the status and download guidance blocks


def attachments(*names: str) -> list[dict[str, str]]:
    return [{"download_url": f"{CHATGPT}/{name}?sig=1", "file_id": name} for name in names]


class BatchedChatGPTUploadTests(FakeHTTPTestCase):
    async def test_multi_attachment_batches_dedups_and_transfers_concurrently(self):
        for name, body in (("file-png", PNG_BYTES), ("file-jpg", JPEG_BYTES), ("file-webp", WEBP_BYTES)):
            self.http.on("GET", f"{CHATGPT}/{name}", body=body, delay=0.03, group="download")
        self.http.upload_urls().on("POST", "/v1/ai-image-editor", json={"id": "img-1", "credits_charged": 5})

        images = attachments("file-png", "file-jpg", "file-png", "file-webp")   # one duplicate
        result = await self.tool("edit_image", {"images": images, "style": {"prompt": "merge"}})

        self.assertFalse(result.is_error)
        self.assertEqual(len(self.http.calls("GET", "/v1/account")), 1)
        [batch] = self.http.calls("POST", "/v1/files/upload-urls")
        self.assertEqual(json.loads(batch.content)["items"], [
            {"type": "image", "extension": "png"}, {"type": "image", "extension": "jpg"}, {"type": "image", "extension": "webp"},
        ])
        self.assertEqual(len(self.http.calls("GET", CHATGPT)), 3)
        self.assertGreater(self.http.peak["download"], 1)
        self.assertGreater(self.http.peak[f"PUT {MEDIA}/up/"], 1)
        [editor] = self.http.calls("POST", "/v1/ai-image-editor")
        self.assertEqual(json.loads(editor.content)["assets"]["image_file_paths"], [
            "api-assets/acct/0.png", "api-assets/acct/1.jpg", "api-assets/acct/0.png", "api-assets/acct/2.webp",
        ])
        puts = {r.url.path: r for r in self.http.calls("PUT", MEDIA)}
        for path, body in (("/up/0.png", PNG_BYTES), ("/up/1.jpg", JPEG_BYTES), ("/up/2.webp", WEBP_BYTES)):
            self.assertEqual(puts[path].content, body)
            self.assertEqual(puts[path].headers.get("content-length"), str(len(body)))
            self.assertNotIn("transfer-encoding", puts[path].headers)

    async def test_untrusted_hosts_are_rejected_before_any_transfer(self):
        with self.subTest("source host"):
            images = [*attachments("good"), {"download_url": "https://evil.example.test/bad?sig=2", "file_id": "bad"}]
            with self.assertRaisesRegex(ToolError, "unsupported host"):
                await self.tool("edit_image", {"images": images, "style": {"prompt": "merge"}})
            self.assertEqual(self.http.requests, [])

        with self.subTest("upload destination"):
            self.http = FakeHTTP().on("GET", CHATGPT, body=PNG_BYTES).on("PUT", "https://", status=200)
            self.http.on("POST", "/v1/files/upload-urls", json={"items": [
                {"upload_url": f"{MEDIA}/up/0.png", "file_path": "p0", "expires_at": "2030-01-01T00:00:00Z"},
                {"upload_url": "https://evil.example.test/up/1.png", "file_path": "p1", "expires_at": "2030-01-01T00:00:00Z"},
            ]})
            with self.assertRaisesRegex(ToolError, "Magic Hour upload destination: unsupported host"):
                await self.tool("edit_image", {"images": attachments("f1", "f2"), "style": {"prompt": "merge"}})
            self.assertEqual(self.http.calls("PUT", "https://"), [])

    async def test_api_401_still_propagates_as_oauth_challenge(self):
        issuer = type("Settings", (), {"issuer_url": "https://mcp.example"})()
        for fail_path in ("/v1/account", "/v1/files/upload-urls"):
            with self.subTest(fail_path=fail_path), patch("mcp_magichour.oauth_compat.OAuthSettings.from_env", return_value=issuer):
                self.http = FakeHTTP().on("GET", CHATGPT, body=PNG_BYTES)
                self.http.on("GET" if fail_path == "/v1/account" else "POST", fail_path, status=401,
                             json={"code": "unauthorized", "message": "Unauthorized"})
                result = await self.tool("edit_image", {"images": attachments("f1", "f2"), "style": {"prompt": "merge"}},
                                         raise_on_error=False)
                self.assertTrue(result.is_error)
                self.assertIn("Authentication required (HTTP 401)", result.content[0].text)
                self.assertIn("mcp/www_authenticate", result.meta or {})


class ConcurrentInlinePreviewTests(FakeHTTPTestCase):
    async def test_previews_fetch_concurrently_in_order_within_8mib_budget(self):
        # Later items finish first, but the budget is spent in index order: 0 (5 MiB) fits, leaving 3 MiB;
        # 1 (5 MiB) is refused; 2 (1 MiB) and 3 (tiny) still fit.
        for i, (delay, body) in enumerate([(0.06, b"A" * 5 * MIB), (0.01, b"B" * 5 * MIB), (0.02, b"C" * MIB), (0.0, b"D")]):
            self.http.on("GET", f"{MEDIA}/out/{i}.png", body=body, delay=delay, group="preview", headers={"Content-Type": "image/png"})

        blocks = await self.previews(4)

        self.assertGreater(self.http.peak["preview"], 1)
        self.assertEqual([b.type for b in blocks], ["image", "text", "image", "image"])
        self.assertEqual(base64.b64decode(blocks[0].data), b"A" * 5 * MIB)
        self.assertIn("Inline image download 2 could not be fetched", blocks[1].text)
        self.assertIn(f"{5 * MIB} bytes > {3 * MIB} bytes", blocks[1].text)
        self.assertEqual(base64.b64decode(blocks[2].data), b"C" * MIB)
        self.assertEqual(base64.b64decode(blocks[3].data), b"D")

    async def test_one_failing_preview_does_not_cancel_siblings(self):
        for i in range(4):
            self.http.on("GET", f"{MEDIA}/out/{i}.png", body=f"img-{i}".encode(), delay=0.02, headers={"Content-Type": "image/png"})
        self.http.on("GET", f"{MEDIA}/out/1.png", status=500)

        blocks = await self.previews(4)

        self.assertEqual([b.type for b in blocks], ["image", "text", "image", "image"])
        self.assertIn("Inline image download 2 could not be fetched", blocks[1].text)
        self.assertEqual([base64.b64decode(blocks[i].data) for i in (0, 2, 3)], [b"img-0", b"img-2", b"img-3"])


class VideoEditBatchAndConcurrencyTests(FakeHTTPTestCase):
    async def test_join_videos_downloads_concurrently_and_batches_video_and_poster(self):
        self.http.video_projects(body=MP4_BYTES, delay=0.03, group="download").upload_urls()
        self.http.on("POST", "/v1/video-import", json={"id": "joined-job"})

        result = await self.tool("join_videos", {"ids": ["clip-1", "clip-2", "clip-3"]})

        self.assertEqual(result.structured_content["id"], "joined-job")
        self.assertGreater(self.http.peak[f"GET {API}/v1/video-projects/"], 1)
        self.assertGreater(self.http.peak["download"], 1)
        [batch] = self.http.calls("POST", "/v1/files/upload-urls")
        self.assertEqual(json.loads(batch.content)["items"], [{"type": "video", "extension": "mp4"}, {"type": "image", "extension": "jpg"}])
        [saved] = self.http.calls("POST", "/v1/video-import")
        self.assertEqual(json.loads(saved.content)["assets"],
                         {"video_file_path": "api-assets/acct/0.mp4", "image_file_path": "api-assets/acct/1.jpg"})

    async def test_shared_source_limit_holds_across_concurrent_streams_without_content_length(self):
        self.http.video_projects(stream=180 * KIB, chunk=16 * KIB, headers={"Content-Type": "video/mp4"})
        with patch.object(srv, "FRAME_SOURCE_MAX_BYTES", 256 * KIB), self.assertRaisesRegex(ToolError, "200 MiB limit"):
            await self.project_videos(["v1", "v2"])
        self.assertLess(sum(s.read for s in self.http.streams.values()), 2 * 180 * KIB)


class EarlyContentLengthRejectionTests(FakeHTTPTestCase):
    def upload_chatgpt_media(self, url: str):
        return self.tool("upload_chatgpt_media", {"file": {"download_url": url, "file_id": "f1"}, "media_type": "video"})

    async def test_oversized_content_length_is_rejected_after_reading_zero_bytes(self):
        cases = [   # (entry point, served URL, its limit, call, expected error)
            ("_fetch_media_bytes", f"{MEDIA}/big.mp4", srv.DEFAULT_MEDIA_FETCH_MAX_BYTES,
             lambda: srv._fetch_media_bytes(f"{MEDIA}/big.mp4?sig=1", "video/", srv.DEFAULT_MEDIA_FETCH_MAX_BYTES),
             srv.InlineMediaTooLargeError),
            ("upload_chatgpt_media", f"{CHATGPT}/big.mp4", 20 * MIB,
             lambda: self.upload_chatgpt_media(f"{CHATGPT}/big.mp4?sig=1"), ToolError),
            ("_from_project_video", f"{MEDIA}/clips/huge.mp4", srv.FRAME_SOURCE_MAX_BYTES,
             lambda: self.project_videos(["huge"]), ToolError),
        ]
        for name, url, limit, call, error in cases:
            with self.subTest(name):
                size = limit + MIB
                self.http = FakeHTTP().video_projects()
                self.http.on("GET", url, stream=size, headers={"Content-Type": "video/mp4", "Content-Length": str(size)})
                with self.assertRaises(error):
                    await call()
                self.assertEqual(self.http.streams[url].read, 0)

    async def test_streaming_counter_still_enforces_when_content_length_missing_or_lying(self):
        fetch = lambda: srv._fetch_media_bytes(f"{MEDIA}/m.png?sig=1", "image/", 1024)  # noqa: E731
        cases = [   # (label, served URL, headers, body size, chunk, limit, limit patch, call, expected error)
            *((label, f"{MEDIA}/m.png", {"Content-Type": "image/png", **extra}, 4096, 512, 1024, {}, fetch, srv.InlineMediaTooLargeError)
              for label, extra in (("missing", {}), ("malformed", {"Content-Length": "not-an-int"}), ("lying", {"Content-Length": "100"}))),
            ("upload lying", f"{CHATGPT}/lie.mp4", {"Content-Type": "video/mp4", "Content-Length": "1024"}, 128 * KIB, 16 * KIB,
             64 * KIB, {"CHATGPT_UPLOAD_MAX_BYTES": 64 * KIB}, lambda: self.upload_chatgpt_media(f"{CHATGPT}/lie.mp4?sig=1"), ToolError),
        ]
        for label, url, headers, size, chunk, limit, limits, call, error in cases:
            with self.subTest(label), (patch.multiple(srv, **limits) if limits else contextlib.nullcontext()):
                self.http = FakeHTTP().on("GET", url, stream=size, chunk=chunk, headers=headers)
                with self.assertRaises(error):
                    await call()
                self.assertGreater(self.http.streams[url].read, limit)
                self.assertLess(self.http.streams[url].read, size)


if __name__ == "__main__":
    unittest.main()
