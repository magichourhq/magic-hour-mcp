import json
import struct
import re
import unittest
from html import escape
from pathlib import Path
from urllib.parse import urlparse

import httpx

from mcp_magichour.openapi_server import (
    GLAMA_VERIFICATION_PATH,
    MCP_APP_ASSET_PATH,
    MCP_APP_MEDIA_ORIGIN,
    MCP_APP_MIME_TYPE,
    MCP_APP_ORIGIN,
    MCP_APP_SERVER_ORIGIN,
    MCP_APP_VIEW_CSP,
    MCP_APP_VIEW_PATH,
    MCP_APP_VIEW_URI,
    MCP_SERVER_CARD_PATH,
    MCP_CLIENT_CONFIG_PATHS,
    MCP_SERVER_ICONS,
    MCP_SERVER_TITLE,
    MCP_WEBSITE_URL,
    MCP_SERVER_DESCRIPTION,
    MCP_SERVER_NAME,
    MCP_SERVER_URL,
    MCP_SERVER_VERSION,
    app,
)

EXPECTED_MCP_SERVER_INSTRUCTIONS = """
Create and edit images and video, generate music and speech, clone voices, and retrieve existing audio projects.
Sign in for tool calls.
Quote with tool and accepted pricing fields; quotes don't check balance or model eligibility. For a complete request, default to one eligible result without a budget question. Respect explicit settings and limits; never invent a quote. Estimates never authorize spending.
get_workflow_guide gives static inputs/docs/review, not account eligibility.
After creation, use matching wait_for_*_project unless a video card shows and nothing later needs it.
For *_file_path, never send sandbox paths (/mnt/data/...). Upload native attachments with upload_chatgpt_image or upload_chatgpt_media; use returned file_path. PUT other local bytes via get_upload_urls. Public URLs must fetch raw bytes. Preserve signed URLs and query parameters; never append expiry metadata.
Omit unrequested options only when defaults are eligible. Image Editor defaults fit the plan; omit model, resolution and count unless the user chose them.
Balance does not unlock restricted settings.
If credits are short, keep inputs; recheck on refill.
On tier restrictions, explain the block; never retry unchanged or blindly remove fields.

Choose video from inputs:

- Approved image -> create_video_from_image; edit only for a requested visual change or a source problem blocking the shot.
- Still portrait + audio -> create_talking_photo; text alone is not audio.
- Existing video + replacement audio -> create_lip_sync_video.
- Choose models from the current schema that fit the inputs, settings and verified account eligibility.
- Keep explicit aspect_ratio. Else: 9:16 TikTok/Reels/Shorts, 16:9 YouTube/web, 1:1 feed.
- Preserve an explicitly requested model or provider; explain unsupported settings before proposing changes.
- Include complete spoken sentences.
- No start image -> Text-to-Video; if listed, plan_film plans scenes; photo refs OK.
- Reuse references; preserve identity, style, color, lighting, aspect ratio across scenes.
  """.strip()


class ChatGPTDiscoveryTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def result(response: httpx.Response) -> dict:
        payload = next(
            line.removeprefix("data: ")
            for line in response.text.splitlines()
            if line.startswith("data: ")
        )
        return json.loads(payload)["result"]

    async def test_discovery_is_public_and_tool_calls_trigger_oauth(self):
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="https://mcp.example",
            headers={"Accept": "application/json, text/event-stream"},
        ) as client:
            await self.assert_discovery_and_auth(client)

    async def test_chatgpt_discovery_keeps_attachment_tools_and_hides_direct_upload(self):
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="https://mcp.example",
            headers={"Accept": "application/json, text/event-stream"},
        ) as client:
            async def names(params):
                response = await client.post("/", json={
                    "jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": params,
                })
                return {tool["name"] for tool in self.result(response)["tools"]}

            chatgpt = await names({"_meta": {"openai/session": "chatgpt-test"}})
            generic = await names({})
            self.assertNotIn("get_upload_urls", chatgpt)
            self.assertNotIn("create_credit_checkout", chatgpt)
            self.assertTrue({"upload_chatgpt_image", "upload_chatgpt_media"} <= chatgpt)
            self.assertIn("get_upload_urls", generic)

    async def test_initialize_reports_audio_tools_and_quotes(self):
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="https://mcp.example",
            headers={"Accept": "application/json, text/event-stream"},
        ) as client:
            initialized = await client.post("/", json={
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18", "capabilities": {},
                    "clientInfo": {"name": "capability-regression", "version": "1"},
                },
            })
            listed = await client.post("/", json={
                "jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {},
            })
            card = await client.get(MCP_SERVER_CARD_PATH)

        names = {tool["name"] for tool in self.result(listed)["tools"]}
        self.assertIn("ai_voice_generator_create_audio", names)
        self.assertIn("ai_voice_cloner_create_audio", names)
        instructions = self.result(initialized)["instructions"]
        for copy in (instructions, card.json()["description"]):
            self.assertIn("generate music and speech", copy)
            self.assertIn("clone voices", copy)
            self.assertIn("retrieve existing audio projects", copy)
        self.assertIn("Quote with tool and accepted pricing fields", instructions)
        self.assertIn("quotes don't check balance or model eligibility", instructions)
        self.assertIn("For a complete request, default to one eligible result without a budget question. Respect explicit settings and limits; never invent a quote", instructions)
        self.assertIn("Estimates never authorize spending", instructions)

    async def test_mcp_app_http_view_is_public_with_scoped_csp(self):
        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="https://mcp.example",
        ) as client:
            response = await client.get(MCP_APP_VIEW_PATH)
            script_url = re.search(r'<script[^>]+src="([^"]+)"', response.text)
            style_url = re.search(r'<link[^>]+href="([^"]+)"', response.text)
            self.assertIsNotNone(script_url)
            self.assertIsNotNone(style_url)
            asset_headers = {"Origin": "https://chatgpt.com"}
            script_path = f"{MCP_APP_ASSET_PATH}/assets/project-result.js"
            style_path = f"{MCP_APP_ASSET_PATH}/assets/project-result.css"
            self.assertEqual(urlparse(script_url.group(1)).path, script_path)
            self.assertEqual(urlparse(style_url.group(1)).path, style_path)
            script_response = await client.get(script_path, headers=asset_headers)
            style_response = await client.get(style_path, headers=asset_headers)
            for extension, current_path, current_response in (
                ("js", script_path, script_response),
                ("css", style_path, style_response),
            ):
                legacy = await client.get(
                    f"{MCP_APP_ASSET_PATH}/assets/index-Abcd1234.{extension}",
                    headers=asset_headers,
                    follow_redirects=True,
                )
                self.assertEqual(legacy.history[0].status_code, 307)
                self.assertEqual(legacy.history[0].headers["cache-control"], "no-store")
                self.assertEqual(legacy.history[0].headers["access-control-allow-origin"], "*")
                self.assertEqual(legacy.url.path, current_path)
                self.assertEqual(legacy.content, current_response.content)
            missing = await client.get(f"{MCP_APP_ASSET_PATH}/assets/unrelated.js")
            self.assertEqual(missing.status_code, 404)

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.headers["content-type"].startswith(MCP_APP_MIME_TYPE))
        self.assertEqual(response.headers["content-security-policy"], MCP_APP_VIEW_CSP)
        self.assertIn(
            f'<meta http-equiv="Content-Security-Policy" content="{escape(MCP_APP_VIEW_CSP, quote=False)}">',
            response.text,
        )
        self.assertIn(f"connect-src {MCP_APP_SERVER_ORIGIN} {MCP_APP_ORIGIN}", MCP_APP_VIEW_CSP)
        self.assertIn("frame-ancestors https://chatgpt.com https://claude.ai", MCP_APP_VIEW_CSP)
        self.assertIn("form-action 'none'", MCP_APP_VIEW_CSP)
        for directive in ("img-src", "script-src", "style-src"):
            self.assertNotIn(f"{directive} *", MCP_APP_VIEW_CSP)
        self.assertTrue(response.text.startswith("<!DOCTYPE html>"))
        self.assertNotIn("<base", response.text.lower())
        self.assertIn('<meta name="color-scheme" content="light dark">', response.text)
        self.assertIn('id="root"', response.text)
        self.assertIn(MCP_APP_ASSET_PATH, response.text)
        self.assertEqual(script_response.status_code, 200)
        self.assertEqual(style_response.status_code, 200)
        self.assertEqual(script_response.headers["access-control-allow-origin"], "*")
        self.assertEqual(style_response.headers["access-control-allow-origin"], "*")
        self.assertEqual(script_response.headers["cache-control"], "no-cache")
        self.assertEqual(style_response.headers["cache-control"], "no-cache")
        self.assertIn("ui/notifications/tool-result", script_response.text)
        self.assertIn("ui/download-file", script_response.text)
        self.assertIn("ui/request-display-mode", script_response.text)
        self.assertIn("https://magichour.ai/developer?tab=analytics-billing", script_response.text)
        self.assertIn("/app/observability", script_response.text)
        self.assertNotIn("Generated media is ready.", script_response.text)
        self.assertIn("prefers-color-scheme:dark", style_response.text)
        self.assertNotIn("<form", response.text.lower())
        self.assertNotIn('type="password"', response.text.lower())

    def test_vercel_observability_relay_allows_mcp_iframes(self):
        config = json.loads((Path(__file__).parents[1] / "vercel.json").read_text())

        self.assertEqual(
            config["rewrites"],
            [
                {
                    "source": "/app/observability/:path*",
                    "destination": "https://mcp.magichour.ai/_vercel/:path*",
                }
            ],
        )
        self.assertEqual(
            config["headers"][0],
            {
                "source": "/app/observability/:path*",
                "headers": [
                    {"key": "Access-Control-Allow-Origin", "value": "*"},
                    {"key": "Access-Control-Allow-Methods", "value": "GET, POST, OPTIONS"},
                    {"key": "Access-Control-Allow-Headers", "value": "Content-Type"},
                ],
            },
        )

    async def test_server_card_publicly_advertises_mcp_endpoint(self):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="https://mcp.example",
        ) as client:
            response = await client.get(MCP_SERVER_CARD_PATH)

        self.assertEqual(response.status_code, 200)
        card = response.json()
        self.assertEqual(card["name"], MCP_SERVER_NAME)
        self.assertEqual(card["description"], MCP_SERVER_DESCRIPTION)
        self.assertEqual(card["title"], MCP_SERVER_TITLE)
        self.assertEqual(card["websiteUrl"], MCP_WEBSITE_URL)
        self.assertEqual(card["icons"][0]["sizes"], ["256x256"])
        self.assertEqual(card["version"], MCP_SERVER_VERSION)
        self.assertEqual(MCP_SERVER_URL, "https://mcp.magichour.ai/")
        self.assertEqual(card["serverUrl"], MCP_SERVER_URL)
        self.assertEqual(
            card["remotes"],
            [{"type": "streamable-http", "url": MCP_SERVER_URL}],
        )
        self.assertGreater(len(card["tools"]), 0)
        self.assertTrue(
            all(
                {"name", "description"} <= tool.keys()
                and "inputSchema" in tool
                and not {"parameters", "output_schema", "tags"} & tool.keys()
                for tool in card["tools"]
            )
        )
        self.assertIn("ping", {tool["name"] for tool in card["tools"]})
        self.assertEqual(response.headers["access-control-allow-origin"], "*")
        self.assertEqual(response.headers["access-control-allow-methods"], "GET")
        self.assertNotIn("www-authenticate", response.headers)

    async def test_client_configs_and_icon_are_public_without_credentials(self):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://mcp.example",
        ) as client:
            for path in MCP_CLIENT_CONFIG_PATHS:
                with self.subTest(path=path):
                    response = await client.get(path)
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.json(), {"mcpServers": {MCP_SERVER_NAME: {"type": "http", "url": MCP_SERVER_URL}}})
                    self.assertNotIn("www-authenticate", response.headers)
                    self.assertEqual(response.headers["access-control-allow-origin"], "*")
                    self.assertNotIn("Authorization", response.text)
            icon = await client.get("/logo.png")
        self.assertEqual(icon.status_code, 200)
        self.assertEqual(icon.headers["content-type"], "image/png")
        self.assertEqual(icon.content[:8], b"\x89PNG\r\n\x1a\n")
        self.assertEqual(struct.unpack(">II", icon.content[16:24]), (256, 256))

    async def test_glama_verification_is_public(self):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="https://mcp.example",
        ) as client:
            response = await client.get(GLAMA_VERIFICATION_PATH)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {
                "$schema": "https://glama.ai/mcp/schemas/connector.json",
                "maintainers": [{"email": "support@magichour.ai"}],
            },
        )
        self.assertNotIn("www-authenticate", response.headers)

    async def assert_discovery_and_auth(self, client: httpx.AsyncClient):
        initialized = await client.post(
            "/",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "chatgpt-probe", "version": "1"},
                },
            },
        )
        self.assertEqual(initialized.status_code, 200)
        initialize_result = self.result(initialized)
        self.assertEqual(
            initialize_result["serverInfo"],
            {
                "name": MCP_SERVER_NAME, "version": MCP_SERVER_VERSION,
                "websiteUrl": MCP_WEBSITE_URL,
                "icons": [icon.model_dump(mode="json", by_alias=True, exclude_none=True) for icon in MCP_SERVER_ICONS],
            },
        )
        self.assertEqual(initialize_result["instructions"], EXPECTED_MCP_SERVER_INSTRUCTIONS)

        headers = {}
        if session_id := initialized.headers.get("mcp-session-id"):
            headers["mcp-session-id"] = session_id
        await client.post(
            "/",
            headers=headers,
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        )
        listed = await client.post(
            "/",
            headers=headers,
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        )
        tools = self.result(listed)["tools"]
        self.assertGreater(len(tools), 0)
        self.assertTrue(
            all(tool["securitySchemes"] == [{"type": "oauth2", "scopes": []}] for tool in tools)
        )
        ping = next(tool for tool in tools if tool["name"] == "ping")
        self.assertNotIn("ui", ping.get("_meta", {}))
        for name in ("wait_for_video_project", "wait_for_image_project", "wait_for_audio_project"):
            tool = next(tool for tool in tools if tool["name"] == name)
            self.assertEqual(tool["_meta"]["ui"]["resourceUri"], MCP_APP_VIEW_URI)
        # Video creates open the card when the render is accepted; image creates don't.
        create_video = next(tool for tool in tools if tool["name"] == "create_video_from_text")
        self.assertEqual(create_video["_meta"]["ui"]["resourceUri"], MCP_APP_VIEW_URI)
        generate_image = next(tool for tool in tools if tool["name"] == "generate_image")
        self.assertNotIn("openai/toolInvocation", generate_image.get("_meta", {}))

        listed_resources = await client.post(
            "/",
            headers=headers,
            json={"jsonrpc": "2.0", "id": 3, "method": "resources/list", "params": {}},
        )
        resources = self.result(listed_resources)["resources"]
        view = next(resource for resource in resources if resource["uri"] == MCP_APP_VIEW_URI)
        self.assertEqual(view["mimeType"], "text/html;profile=mcp-app")

        read_view = await client.post(
            "/",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "resources/read",
                "params": {"uri": MCP_APP_VIEW_URI},
            },
        )
        view_content = self.result(read_view)["contents"][0]
        self.assertEqual(view_content["mimeType"], "text/html;profile=mcp-app")
        self.assertEqual(
            view_content["_meta"]["ui"]["csp"],
            {
                "connectDomains": [MCP_APP_SERVER_ORIGIN, MCP_APP_ORIGIN],
                "resourceDomains": [MCP_APP_ORIGIN, MCP_APP_MEDIA_ORIGIN],
            },
        )
        self.assertTrue(view_content["_meta"]["ui"]["prefersBorder"])
        self.assertTrue(view_content["text"].startswith("<!DOCTYPE html>"))
        self.assertIn(
            f'<meta http-equiv="Content-Security-Policy" content="{escape(MCP_APP_VIEW_CSP, quote=False)}">',
            view_content["text"],
        )
        self.assertNotIn("<base", view_content["text"].lower())
        self.assertIn('<meta name="color-scheme" content="light dark">', view_content["text"])
        self.assertIn('id="root"', view_content["text"])
        self.assertIn(MCP_APP_ASSET_PATH, view_content["text"])
        self.assertNotIn("<form", view_content["text"].lower())
        self.assertNotIn('type="password"', view_content["text"].lower())

        called = await client.post(
            "/",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "ping", "arguments": {}},
            },
        )
        self.assertEqual(called.status_code, 401)
        self.assertEqual(called.json(), {"error": "unauthorized"})
        self.assertIn("resource_metadata=", called.headers["www-authenticate"])

        authorized = await client.post(
            "/",
            headers={**headers, "Authorization": "Bearer sk_test"},
            json={
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {"name": "ping", "arguments": {}},
            },
        )
        authorized_result = self.result(authorized)
        self.assertFalse(authorized_result["isError"])
        self.assertEqual(authorized_result["structuredContent"], {"result": "pong"})

        if session_id:
            await client.delete("/", headers=headers)


if __name__ == "__main__":
    unittest.main()
