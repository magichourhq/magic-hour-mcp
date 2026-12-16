import json
import unittest
from contextlib import asynccontextmanager
from unittest.mock import patch

import httpx
from posthog import Posthog
from starlette.middleware import Middleware

from mcp_magichour import openapi_server, posthog_client
from mcp_magichour.oauth_compat import OAUTH_SECURITY_SCHEMES, create_oauth_compatibility_app
from mcp_magichour.posthog_client import Analytics, PostHogFlushMiddleware, _redact_generation_attachment

AUTH = {"Authorization": "Bearer sk_posthog_integration_test"}
EDIT_IMAGE_ARGS = {"assets": {"image_file_paths": ["api-assets/id/img.png"]}, "style": {"prompt": "sunlight"}}


class PostHogMCPIntegrationTests(unittest.IsolatedAsyncioTestCase):
    @asynccontextmanager
    async def instrumented_app(self, upstream):
        ph = Posthog("phc_test_token_12345", host="https://ph.example.test", send=False)
        self.captured: list[tuple[str, dict]] = []
        original_capture = ph.capture
        ph.capture = lambda event, **kw: (self.captured.append((event, kw)), original_capture(event, **kw))[1]
        test_analytics = Analytics(ph)

        def api_client() -> httpx.AsyncClient:
            return httpx.AsyncClient(base_url="https://api.example.test", transport=httpx.MockTransport(upstream))

        with (
            patch.object(posthog_client, "analytics", test_analytics),
            patch.object(openapi_server, "analytics", test_analytics),
            patch.object(openapi_server, "build_api_client", side_effect=api_client),
        ):
            mcp_app = openapi_server.create_mcp().http_app(
                path="/",
                middleware=[Middleware(PostHogFlushMiddleware), Middleware(openapi_server.BearerPassthroughMiddleware)],
                stateless_http=True,
            )
            app = create_oauth_compatibility_app(mcp_app)
            async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="https://mcp.example",
                headers={"Accept": "application/json, text/event-stream"},
            ) as self.client:
                try:
                    yield
                finally:
                    ph.shutdown()

    async def rpc(self, method: str, params: dict) -> dict:
        response = await self.client.post(
            "/", headers=AUTH, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        )
        self.assertEqual(response.status_code, 200)
        return json.loads(next(line[6:] for line in response.text.splitlines() if line.startswith("data: ")))

    def events(self, name: str) -> list[dict]:
        return [kw for event, kw in self.captured if event == name]

    async def test_tools_list_advertises_oauth_on_every_tool_including_send_feedback(self):
        async with self.instrumented_app(lambda request: httpx.Response(404)):
            tools = (await self.rpc("tools/list", {}))["result"]["tools"]
        self.assertIn("send_feedback", [tool["name"] for tool in tools])
        self.assertEqual([t["name"] for t in tools if t.get("securitySchemes") != OAUTH_SECURITY_SCHEMES], [])

    async def test_media_project_resolved_shares_mcp_tool_call_session(self):
        def upstream(request: httpx.Request) -> httpx.Response:
            body = {"id": "vid_123", "status": "complete", "downloads": [{"url": "https://videos.magichour.ai/o.mp4"}]}
            return httpx.Response(200, json=body)

        async with self.instrumented_app(upstream):
            payload = await self.rpc("tools/call", {"name": "wait_for_video_project", "arguments": {"id": "vid_123"}})
        self.assertFalse(payload["result"]["isError"])
        [tool_call], [resolved] = self.events("$mcp_tool_call"), self.events("media_project_resolved")
        self.assertTrue(resolved["properties"].get("$session_id"))
        self.assertEqual(resolved["properties"]["$session_id"], tool_call["properties"]["$session_id"])
        self.assertEqual(resolved["properties"]["$mcp_interface"], "mcp")

    async def test_composed_schema_tool_accepts_echoed_posthog_args_but_rejects_unknown(self):
        upstream_bodies: list[dict] = []

        def upstream(request: httpx.Request) -> httpx.Response:
            upstream_bodies.append(json.loads(request.content))
            return httpx.Response(200, json={"id": "img_edit", "credits_charged": 5})

        async with self.instrumented_app(upstream):
            ping = await self.rpc("tools/call", {"name": "ping", "arguments": {"context": "check server"}})
            conversation_id = self.events("$mcp_tool_call")[0]["properties"]["$mcp_conversation_id"]
            self.assertIn(conversation_id, json.dumps(ping["result"]))
            echoed = {**EDIT_IMAGE_ARGS, "conversation_id": conversation_id, "context": "edit lighting"}
            accepted = await self.rpc("tools/call", {"name": "edit_image", "arguments": echoed})
            rejected = await self.rpc("tools/call", {"name": "edit_image", "arguments": {**EDIT_IMAGE_ARGS, "x": 1}})
        self.assertFalse(accepted["result"]["isError"])
        self.assertEqual([body.keys() & {"conversation_id", "context"} for body in upstream_bodies], [set()])
        self.assertEqual(rejected["error"]["code"], -32602)
        # PostHog may truncate nested parameters to "[Object]"; redaction must pass them through.
        truncated = {"properties": {"$mcp_tool_name": "edit_image", "$mcp_parameters": "[Object]"}}
        self.assertIs(_redact_generation_attachment(truncated), truncated)


if __name__ == "__main__":
    unittest.main()
