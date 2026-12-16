import json
import re
import unittest
from base64 import b64encode
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from fastmcp import Client

from mcp_magichour.chatgpt_media import ChatGPTFile
from mcp_magichour.openapi_server import (
    _project_download_guidance_text,
    _fetch_media_bytes,
    _project_status_text,
    _project_structured_content_for_agent,
    _project_to_tool_result,
    _resolve_media_mime_type,
    _upload_chatgpt_file,
    app,
    create_mcp,
    load_openapi_spec,
    mcp,
)
from mcp.shared.exceptions import McpError
from fastmcp.exceptions import ToolError


class OpenApiServerTests(unittest.IsolatedAsyncioTestCase):
    async def test_ui_metadata_is_exposed_to_clients(self):
        from mcp_magichour.project_result_app import (
            MCP_APP_MIME_TYPE, MCP_APP_ORIGIN, MCP_APP_VIEW_URI,
        )

        async with Client(mcp) as caller:
            tools = {tool.name: tool for tool in await caller.list_tools()}
            resources = await caller.list_resources()
            contents = await caller.read_resource(MCP_APP_VIEW_URI)
        for asset in ("video", "image", "audio"):
            meta = tools[f"wait_for_{asset}_project"].meta
            self.assertEqual(meta["ui"]["resourceUri"], MCP_APP_VIEW_URI)
            for state in ("invoking", "invoked"):
                label = meta["openai/toolInvocation"][state]
                self.assertIsInstance(label, str)
                self.assertTrue(label.strip())
                self.assertLessEqual(len(label), 64)
                self.assertNotIn(f"openai/toolInvocation/{state}", meta)
        resource = next(r for r in resources if str(r.uri) == MCP_APP_VIEW_URI)
        self.assertEqual(resource.mimeType, MCP_APP_MIME_TYPE)
        self.assertTrue(resource.description)
        self.assertEqual(len(contents), 1)
        content = contents[0]
        self.assertEqual(content.mimeType, MCP_APP_MIME_TYPE)
        self.assertTrue(content.meta["openai/widgetDescription"])
        self.assertNotIn("domain", content.meta["ui"])
        self.assertEqual(content.meta["openai/widgetDomain"], MCP_APP_ORIGIN)
        self.assertIn("csp", content.meta["ui"])

    async def test_image_and_audio_getters_show_the_card_and_keep_downloads(self):
        from mcp_magichour.openapi_auth import BearerPassthroughAuth, _authorization_header
        from mcp_magichour.project_result_app import MCP_APP_VIEW_URI

        downloads = {
            "image": [
                {"url": "https://videos.magichour.ai/demo/image-1.png?sig=1", "expires_at": "2026-11-19T18:00:00.000Z"},
                {"url": "https://videos.magichour.ai/demo/image-2.png?sig=1", "expires_at": "2026-11-19T18:00:00.000Z"},
            ],
            "audio": [
                {"url": "https://videos.magichour.ai/demo/audio.wav?sig=1", "expires_at": "2026-11-19T18:00:00.000Z"},
            ],
        }
        seen = []

        def upstream(request):
            seen.append((request.method, request.url.path))
            kind = request.url.path.split("/")[2].removesuffix("-projects")
            return httpx.Response(
                200,
                json={
                    "id": f"{kind}-1",
                    "name": "Example Name",
                    "status": "complete",
                    "image_count": len(downloads[kind]),
                    "type": "AI_IMAGE" if kind == "image" else "VOICE_GENERATOR",
                    "created_at": "2024-10-19T04:16:19.027Z",
                    "enabled": True,
                    "credits_charged": 1,
                    "downloads": downloads[kind],
                    "error": None,
                },
            )

        token = _authorization_header.set("Bearer synthetic-test-token")
        try:
            async with httpx.AsyncClient(
                base_url="https://api.example.test",
                auth=BearerPassthroughAuth(),
                transport=httpx.MockTransport(upstream),
            ) as api:
                with patch("mcp_magichour.openapi_server.build_api_client", return_value=api):
                    server = create_mcp()
                async with Client(server) as caller:
                    tools = {tool.name: tool for tool in await caller.list_tools()}
                    results = {
                        kind: await caller.call_tool(f"get_{kind}_project", {"id": f"{kind}-1"})
                        for kind in downloads
                    }
        finally:
            _authorization_header.reset(token)

        self.assertEqual(seen, [("GET", "/v1/image-projects/image-1"), ("GET", "/v1/audio-projects/audio-1")])
        for kind, expected in downloads.items():
            with self.subTest(kind=kind):
                self.assertEqual(tools[f"get_{kind}_project"].meta["ui"]["resourceUri"], MCP_APP_VIEW_URI)
                project = results[kind].structured_content
                self.assertEqual(project["project_type"], kind)
                self.assertEqual(project["exact_download_urls"], [item["url"] for item in expected])
                self.assertEqual(
                    [item["expires_at"] for item in project["download_expiration_metadata"]],
                    [item["expires_at"] for item in expected],
                )

    async def test_metadata_fits_claude_code_utf8_budget(self):
        from mcp_magichour.openapi_server import MCP_SERVER_INSTRUCTIONS

        self.assertLessEqual(len(MCP_SERVER_INSTRUCTIONS.encode("utf-8")), 2048)
        for tool in await mcp.list_tools():
            with self.subTest(tool=tool.name):
                self.assertLessEqual(len((tool.description or "").encode("utf-8")), 2048)

    async def test_synced_likeness_descriptions_fit_client_budget(self):
        from mcp_magichour.openapi_policies import LIKENESS_USAGE_GUIDANCE

        spec = load_openapi_spec()
        paths = ("/v1/face-swap", "/v1/character-replace")
        for path in paths:
            spec["paths"][path]["post"]["description"] = "Upstream boilerplate. " * 200

        async with httpx.AsyncClient() as client:
            with patch("mcp_magichour.openapi_server.load_openapi_spec", return_value=spec), patch(
                "mcp_magichour.openapi_server.build_api_client", return_value=client
            ):
                synced_mcp = create_mcp()
            async with Client(synced_mcp) as caller:
                tools = {tool.name: tool for tool in await caller.list_tools()}

        for name in ("swap_face_in_video", "replace_character_in_video"):
            with self.subTest(tool=name):
                description = tools[name].description
                self.assertLessEqual(len(description.encode("utf-8")), 2048)
                self.assertIn(LIKENESS_USAGE_GUIDANCE, description)
                self.assertIn("wait_for_video_project", description)
                self.assertIn("costs credits", description)

    async def test_restored_generation_tools_forward_valid_requests(self):
        spec = load_openapi_spec()
        voice = spec["paths"]["/v1/ai-voice-generator"]["post"]["requestBody"]["content"]["application/json"]["schema"]
        preset = voice["properties"]["style"]["properties"]["voice_name"]["enum"][0]
        cases = (
            ("ai_voice_generator_create_audio", "/v1/ai-voice-generator",
             {"style": {"prompt": "Hello", "voice_name": preset}}),
            ("ai_voice_cloner_create_audio", "/v1/ai-voice-cloner",
             {"assets": {"audio_file_path": "uploaded/sample.wav"}, "style": {"prompt": "Hello"}}),
            ("create_meme", "/v1/ai-meme-generator",
             {"style": {"topic": "A friendly cat", "template": "Two Buttons"}}),
        )
        forwarded = []

        def upstream(request):
            forwarded.append((request.method, request.url.path, json.loads(request.content)))
            return httpx.Response(200, json={"id": "test-project", "credits_charged": 1})

        async with httpx.AsyncClient(
            base_url="https://api.example.test", transport=httpx.MockTransport(upstream)
        ) as client:
            with patch("mcp_magichour.openapi_server.build_api_client", return_value=client):
                restored_mcp = create_mcp()
            with patch("mcp_magichour.oauth_compat.current_authorization_header", return_value="Bearer test-token"):
                async with Client(restored_mcp) as caller:
                    for name, _, arguments in cases:
                        with self.subTest(name=name):
                            result = await caller.call_tool(name, arguments)
                            self.assertFalse(result.is_error)

        self.assertEqual(forwarded, [("POST", path, arguments) for _, path, arguments in cases])

    async def test_favicon_is_public_and_serves_packaged_asset(self):
        favicon_path = Path(__file__).parent.parent / "mcp_magichour" / "favicon.ico"

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="https://mcp.example.test",
        ) as client:
            response = await client.get("/favicon.ico")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["content-type"], "image/x-icon")
        self.assertEqual(response.content, favicon_path.read_bytes())
        self.assertNotIn("www-authenticate", response.headers)

    async def test_custom_media_fetch_tools_are_registered(self):
        tools = await mcp.list_tools()
        names = {tool.name for tool in tools}

        self.assertIn("fetch_image_download", names)
        self.assertIn("fetch_audio_download", names)
        self.assertIn("fetch_video_download", names)
        by_name = {tool.name: tool for tool in tools}
        for media_type in ("image", "audio"):
            with self.subTest(media_type=media_type):
                description = by_name[f"fetch_{media_type}_download"].description or ""
                self.assertIn("result card", description)
                self.assertIn(f"get_{media_type}_project", description)
                self.assertIn(f"wait_for_{media_type}_project", description)
                self.assertIn("Download", description)
        self.assertIn("wait_for_video_project", names)
        self.assertIn("wait_for_image_project", names)
        self.assertIn("wait_for_audio_project", names)

    async def test_server_does_not_expose_local_filesystem_upload_tool(self):
        names = {tool.name for tool in await mcp.list_tools()}

        self.assertNotIn("upload_file_to_presigned_url", names)

    async def test_video_download_is_returned_as_embedded_binary_resource(self):
        url = "https://videos.magichour.ai/id/output.mp4?sig=123"

        tool = await mcp.get_tool("fetch_video_download")
        with patch(
            "mcp_magichour.openapi_server._fetch_media_bytes",
            new=AsyncMock(return_value=(b"video-bytes", "video/mp4")),
        ):
            result = await tool.run({"download_url": url})

        content = result.content[0]
        self.assertEqual(content.type, "resource")
        self.assertEqual(str(content.resource.uri), url)
        self.assertEqual(content.resource.mimeType, "video/mp4")
        self.assertEqual(content.resource.blob, b64encode(b"video-bytes").decode("ascii"))

    async def test_media_fetch_rejects_non_magic_hour_url(self):
        with self.assertRaisesRegex(ValueError, "download_url must use https://videos.magichour.ai"):
            await _fetch_media_bytes("https://example.test/output.mp4", "video/", 1024)

    async def test_media_fetch_rejects_ports_credentials_fragments_and_malformed_urls(self):
        bad_urls = (
            "http://videos.magichour.ai/output.png",
            "https://videos.magichour.ai:8443/output.png",
            "https://user:pass@videos.magichour.ai/output.png",
            "https://@videos.magichour.ai/output.png",
            "https://user:pass@videos.magichour.ai:8443/output.png",
            "https://videos.magichour.ai/output.png#fragment",
            "https://videos.magichour.ai:notaport/output.png",
            "https://videos.magichour.ai:99999/output.png",
        )
        with patch("mcp_magichour.openapi_server.httpx.AsyncClient") as client_cls:
            for url in bad_urls:
                with self.subTest(url=url):
                    with self.assertRaisesRegex(ValueError, r"^download_url must use https://videos\.magichour\.ai\.$"):
                        await _fetch_media_bytes(url, "image/", 1024)
            client_cls.assert_not_called()

    async def test_wait_and_fetch_helpers_enforce_numeric_schema_bounds(self):
        tools = {tool.name: tool for tool in await mcp.list_tools()}
        for name in ("wait_for_video_project", "wait_for_image_project", "wait_for_audio_project"):
            props = tools[name].parameters["properties"]
            self.assertEqual(props["poll_interval_seconds"]["minimum"], 0)
            self.assertEqual(props["timeout_seconds"]["exclusiveMinimum"], 0)
        for name in ("wait_for_image_project", "wait_for_audio_project"):
            self.assertEqual(tools[name].parameters["properties"]["max_bytes_per_download"]["exclusiveMinimum"], 0)
        for name in ("fetch_image_download", "fetch_audio_download", "fetch_video_download"):
            self.assertEqual(tools[name].parameters["properties"]["max_bytes"]["exclusiveMinimum"], 0)

        invalid_calls = (
            ("wait_for_video_project", {"id": "v1", "poll_interval_seconds": -0.1}, "minimum"),
            ("wait_for_video_project", {"id": "v1", "timeout_seconds": 0}, "exclusiveMinimum"),
            ("wait_for_image_project", {"id": "i1", "max_bytes_per_download": 0}, "exclusiveMinimum"),
            ("wait_for_audio_project", {"id": "a1", "max_bytes_per_download": -10}, "exclusiveMinimum"),
            ("fetch_image_download", {"download_url": "https://videos.magichour.ai/a.png", "max_bytes": 0}, "exclusiveMinimum"),
            ("fetch_video_download", {"download_url": "https://videos.magichour.ai/a.mp4", "max_bytes": -1}, "exclusiveMinimum"),
        )
        with patch("mcp_magichour.openapi_server._wait_for_project") as wait_fn, patch(
            "mcp_magichour.openapi_server._fetch_media_bytes"
        ) as fetch_fn:
            async with Client(mcp) as caller:
                for tool_name, arguments, constraint in invalid_calls:
                    with self.subTest(tool=tool_name, arguments=arguments):
                        with self.assertRaises(McpError) as raised:
                            await caller.call_tool(tool_name, arguments)
                        self.assertEqual(raised.exception.error.code, -32602)
                        self.assertIn(constraint, raised.exception.error.message)
            wait_fn.assert_not_called()
            fetch_fn.assert_not_called()

    async def test_upload_chatgpt_file_sniffs_ftyp_compatible_brands(self):
        def ftyp_box(major: bytes, compat: list[bytes], trailer: bytes = b"") -> bytes:
            size = 16 + 4 * len(compat)
            return size.to_bytes(4, "big") + b"ftyp" + major + b"\x00\x00\x02\x00" + b"".join(compat) + trailer

        accepted = (
            ("m4a with major isom and compat M4A", "audio", ftyp_box(b"isom", [b"isom", b"iso2", b"M4A "]), "m4a"),
            ("m4a with major mp42 and compat M4B", "audio", ftyp_box(b"mp42", [b"M4B ", b"mp42", b"isom"]), "m4a"),
            ("mp4 with major dash and compat iso6/mp41", "video", ftyp_box(b"dash", [b"iso6", b"mp41"]), "mp4"),
            ("mp4 with major av01", "video", ftyp_box(b"av01", [b"av01", b"isom"]), "mp4"),
            ("mp4 with major hev1", "video", ftyp_box(b"hev1", [b"hev1", b"mp41"]), "mp4"),
            ("mp4 with major hvc1", "video", ftyp_box(b"hvc1", [b"hvc1", b"mp42"]), "mp4"),
        )
        rejected = (
            ("m4a major rejected as video despite isom compat", "video", ftyp_box(b"M4A ", [b"M4A ", b"isom", b"iso2"])),
            ("video mp4 rejected as audio without M4A compat", "audio", ftyp_box(b"isom", [b"isom", b"iso2", b"avc1"])),
            ("M4A bytes outside ftyp box ignored for audio", "audio", ftyp_box(b"isom", [b"isom"], trailer=b"mdatM4A ")),
            ("heic still image rejected as video", "video", ftyp_box(b"heic", [b"mif1", b"heic", b"hev1"])),
        )
        orig_client = httpx.AsyncClient

        async def run_upload(media_type: str, payload: bytes):
            requested: list[tuple[str, str]] = []

            def handler(request: httpx.Request) -> httpx.Response:
                if request.url.host == "api.example.test" and request.url.path == "/v1/account":
                    return httpx.Response(200, json={"id": "acc"})
                if request.url.host == "api.example.test" and request.url.path == "/v1/files/upload-urls":
                    item = json.loads(request.content)["items"][0]
                    requested.append((item["type"], item["extension"]))
                    return httpx.Response(
                        200,
                        json={
                            "items": [
                                {
                                    "upload_url": f"https://videos.magichour.ai/u.{item['extension']}",
                                    "file_path": f"api-assets/u.{item['extension']}",
                                }
                            ]
                        },
                    )
                if request.url.host == "videos.magichour.ai" and request.method == "PUT":
                    return httpx.Response(200)
                if request.url.host == "files.oaiusercontent.com":
                    return httpx.Response(200, content=payload)
                return httpx.Response(500)

            transport = httpx.MockTransport(handler)
            with patch(
                "mcp_magichour.openapi_server.build_api_client",
                lambda: orig_client(base_url="https://api.example.test", transport=transport),
            ), patch(
                "mcp_magichour.openapi_server.httpx.AsyncClient",
                lambda *args, **kwargs: orig_client(transport=transport),
            ):
                result = await _upload_chatgpt_file(
                    ChatGPTFile(download_url="https://files.oaiusercontent.com/file?sig=1", file_id="file-1"),
                    media_type,
                )
            return result, requested

        for label, media_type, payload, expected_ext in accepted:
            with self.subTest(label=label):
                result, requested = await run_upload(media_type, payload)
                self.assertEqual(requested, [(media_type, expected_ext)])
                self.assertEqual(result, {"file_path": f"api-assets/u.{expected_ext}"})

        for label, media_type, payload in rejected:
            with self.subTest(label=label):
                with self.assertRaises(ToolError):
                    await run_upload(media_type, payload)

    async def test_live_mcp_tool_tags_distinguish_estimates_reads_deletes_and_generations(self):
        tools = {tool.name: tool for tool in await mcp.list_tools()}
        for name in ("estimate_image", "estimate_video", "estimate_audio"):
            with self.subTest(tool=name):
                self.assertIn("read-operation", tools[name].tags)
                self.assertNotIn("generation", tools[name].tags)
                self.assertNotIn("write-operation", tools[name].tags)
                self.assertTrue(tools[name].annotations.readOnlyHint)
        for name in (
            "voices_list",
            "list_video_projects",
            "get_video_project",
            "get_image_project",
            "get_audio_project",
            "delete_video_project",
            "delete_image_project",
            "delete_audio_project",
        ):
            with self.subTest(tool=name):
                self.assertNotIn("generation", tools[name].tags)
        self.assertIn("generation", tools["create_video_from_text"].tags)
        self.assertIn("write-operation", tools["create_video_from_text"].tags)

    async def test_fetch_refreshes_only_the_same_output_of_the_existing_project(self):
        old = "https://videos.magichour.ai/p/second.png?sig=old"
        fresh = "https://videos.magichour.ai/p/second.png?sig=fresh"
        lookup = AsyncMock(return_value={"status": "complete", "downloads": [
            {"url": fresh}, {"url": "https://videos.magichour.ai/p/first.png?sig=new"},
        ]})
        fetch = AsyncMock(return_value=(b"image-bytes", "image/png"))
        tool = await mcp.get_tool("fetch_image_download")
        with patch("mcp_magichour.openapi_server._read_project", lookup), patch(
            "mcp_magichour.openapi_server._fetch_media_bytes", fetch,
        ):
            await tool.run({"project_id": "project-1", "download_url": old})
            with self.assertRaisesRegex(Exception, "selected output does not match"):
                await tool.run({"project_id": "project-1", "download_url": old, "output_index": 2})

        self.assertEqual(lookup.await_args.args[1:], ("image", "project-1"))
        self.assertEqual(fetch.await_count, 1)
        self.assertEqual(fetch.await_args.args, (fresh,))

    async def test_video_wait_accepts_shared_inline_options(self):
        tool = next(tool for tool in await mcp.list_tools() if tool.name == "wait_for_video_project")
        properties = tool.parameters["properties"]

        self.assertEqual(properties["include_inline_downloads"]["default"], False)
        self.assertEqual(properties["max_inline_downloads"]["default"], 0)

    async def test_all_tool_names_follow_descriptive_snake_case_convention(self):
        names = {tool.name for tool in await mcp.list_tools()}

        self.assertIn("ping", names)
        self.assertIn("generate_image", names)
        self.assertIn("get_face_detection_results", names)
        self.assertTrue(all(re.fullmatch(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*", name) for name in names))
        self.assertTrue(all(len(name) >= 4 for name in names))
        self.assertTrue(all(not {"do", "run"}.intersection(name.split("_")) for name in names))

    def test_resolve_media_mime_type_prefers_matching_header(self):
        mime_type = _resolve_media_mime_type(
            "https://videos.magichour.ai/id/output.png",
            "image/png; charset=binary",
            "image/",
        )

        self.assertEqual(mime_type, "image/png")

    def test_resolve_media_mime_type_falls_back_to_url_extension(self):
        mime_type = _resolve_media_mime_type(
            "https://videos.magichour.ai/id/output.mp3",
            "application/octet-stream",
            "audio/",
        )

        self.assertEqual(mime_type, "audio/mpeg")

    def test_resolve_video_mime_type_has_safe_fallback(self):
        mime_type = _resolve_media_mime_type(
            "https://videos.magichour.ai/id/output",
            "application/octet-stream",
            "video/",
        )

        self.assertEqual(mime_type, "video/mp4")

    async def test_wait_result_can_include_inline_media_and_structured_content(self):
        project = {
            "id": "img-123",
            "status": "complete",
            "downloads": [
                {
                    "url": "https://videos.magichour.ai/id/output.png?sig=123",
                    "expires_at": "2026-07-04T15:23:44.751Z",
                }
            ],
        }

        with patch(
            "mcp_magichour.openapi_server._fetch_media_bytes",
            new=AsyncMock(return_value=(b"image-bytes", "image/png")),
        ):
            result = await _project_to_tool_result(
                "image",
                project,
                include_inline_downloads=True,
                max_inline_downloads=4,
                max_bytes_per_download=1024,
            )

        self.assertEqual(result.structured_content["exact_download_urls"], ["https://videos.magichour.ai/id/output.png?sig=123"])
        self.assertEqual(result.structured_content["downloads"], [{"url": "https://videos.magichour.ai/id/output.png?sig=123"}])
        self.assertEqual(result.structured_content["project_type"], "image")
        self.assertNotIn("expires_at", result.structured_content["downloads"][0])
        self.assertEqual(result.content[0].text, "Image project img-123 completed with 1 download(s).")
        self.assertIn("EXACT_DOWNLOAD_URL[0] = https://videos.magichour.ai/id/output.png?sig=123", result.content[1].text)
        self.assertEqual(result.content[2].type, "image")

    async def test_image_wait_in_chatgpt_skips_inline_previews(self):
        project = {"id": "img-123", "status": "complete", "downloads": [{"url": "https://videos.magichour.ai/id/output.png?sig=123"}]}
        fetch = AsyncMock(return_value=(b"image-bytes", "image/png"))

        with patch("mcp_magichour.openapi_server._wait_for_project", new=AsyncMock(return_value=project)), patch(
            "mcp_magichour.openapi_server._fetch_media_bytes", new=fetch
        ), patch("mcp_magichour.openapi_server.current_authorization_header", return_value="Bearer synthetic-test-token"), patch(
            "mcp_magichour.oauth_compat.current_authorization_header", return_value="Bearer synthetic-test-token"
        ):
            async with Client(mcp) as caller:
                inline = await caller.call_tool("wait_for_image_project", {"id": "img-123"})
                in_chatgpt = await caller.call_tool("wait_for_image_project", {"id": "img-123"}, meta={"openai/session": "session-1"})

        self.assertIn("image", [item.type for item in inline.content])
        self.assertNotIn("image", [item.type for item in in_chatgpt.content])
        fetch.assert_awaited_once()

    async def test_video_wait_result_uses_sanitized_download_fields(self):
        project = {
            "id": "vid-123",
            "status": "complete",
            "downloads": [
                {
                    "url": "https://videos.magichour.ai/id/output.mp4?sig=123",
                    "expires_at": "2026-07-04T15:23:44.751Z",
                }
            ],
        }

        result = await _project_to_tool_result(
            "video",
            project,
            include_inline_downloads=False,
            max_inline_downloads=0,
            max_bytes_per_download=1024,
        )

        self.assertEqual(result.structured_content["exact_download_urls"], ["https://videos.magichour.ai/id/output.mp4?sig=123"])
        self.assertEqual(result.structured_content["downloads"], [{"url": "https://videos.magichour.ai/id/output.mp4?sig=123"}])
        self.assertEqual(result.structured_content["project_type"], "video")
        self.assertEqual(result.structured_content["download_expiration_metadata"][0]["expires_at"], "2026-07-04T15:23:44.751Z")
        self.assertNotIn("expires_at", result.structured_content["downloads"][0])
        self.assertEqual(result.content[0].text, "Video project vid-123 completed with 1 download(s).")
        self.assertIn("EXACT_DOWNLOAD_URL[0] = https://videos.magichour.ai/id/output.mp4?sig=123", result.content[1].text)

    def test_project_status_text_uses_timeout_message(self):
        text = _project_status_text(
            "audio",
            {"id": "aud-123", "status": "timeout", "message": "Timed out waiting for audio project aud-123."},
        )

        self.assertEqual(text, "Timed out waiting for audio project aud-123.")

    def test_project_download_guidance_text_warns_against_mutating_urls(self):
        text = _project_download_guidance_text(
            "audio",
            {
                "downloads": [
                    {
                        "url": "https://videos.magichour.ai/id/output.wav?sig=123",
                        "expires_at": "2026-07-04T15:23:44.751Z",
                    }
                ]
            },
        )

        self.assertIn("Do not shorten the URL.", text)
        self.assertIn("Do not append `downloads[n].expires_at` to the URL.", text)
        self.assertIn("EXACT_DOWNLOAD_URL[0] = https://videos.magichour.ai/id/output.wav?sig=123", text)
        self.assertIn("EXPIRES_AT[0] = 2026-07-04T15:23:44.751Z", text)

    def test_structured_content_separates_download_urls_from_expiration_metadata(self):
        structured_content = _project_structured_content_for_agent(
            {
                "id": "aud-123",
                "status": "complete",
                "downloads": [
                    {
                        "url": "https://videos.magichour.ai/id/output.wav?sig=123",
                        "expires_at": "2026-07-04T15:23:44.751Z",
                    }
                ],
            }
        )

        self.assertEqual(structured_content["exact_download_urls"], ["https://videos.magichour.ai/id/output.wav?sig=123"])
        self.assertEqual(structured_content["downloads"], [{"url": "https://videos.magichour.ai/id/output.wav?sig=123"}])
        self.assertNotIn("expires_at", structured_content["downloads"][0])
        self.assertEqual(structured_content["download_expiration_metadata"][0]["expires_at"], "2026-07-04T15:23:44.751Z")


if __name__ == "__main__":
    unittest.main()
