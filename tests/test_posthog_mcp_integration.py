import json
import unittest
from contextlib import asynccontextmanager
from unittest.mock import patch

import httpx
from posthog import Posthog
from starlette.middleware import Middleware

from mcp_magichour import openapi_server, posthog_client
from mcp_magichour.oauth_compat import OAUTH_SECURITY_SCHEMES, create_oauth_compatibility_app
from mcp_magichour.posthog_client import (
    Analytics,
    PostHogFlushMiddleware,
    _redact_generation_attachment,
    api_key_distinct_id,
)

TEST_BEARER_TOKEN = "sk_posthog_integration_test"
EXPECTED_DISTINCT_ID = api_key_distinct_id(TEST_BEARER_TOKEN)


def _parse_sse_json(response: httpx.Response) -> dict:
    payload = next(
        line.removeprefix("data: ")
        for line in response.text.splitlines()
        if line.startswith("data: ")
    )
    return json.loads(payload)


def _extract_minted_conversation_id(tool_result: dict) -> str:
    for block in tool_result.get("content", []):
        if block.get("type") != "text":
            continue
        try:
            parsed = json.loads(block["text"])
        except ValueError:
            continue
        if isinstance(parsed, dict) and isinstance(parsed.get("conversation_id"), str):
            return parsed["conversation_id"]
    raise AssertionError(f"No minted conversation_id found in result: {tool_result!r}")


class PostHogMCPIntegrationTests(unittest.IsolatedAsyncioTestCase):
    @asynccontextmanager
    async def instrumented_app(self, upstream_handler=None):
        ph = Posthog("phc_test_token_12345", host="https://ph.example.test", send=False)
        captured: list[tuple[str, dict]] = []
        original_capture = ph.capture

        def spy_capture(event: str, **kwargs):
            captured.append((event, kwargs))
            return original_capture(event, **kwargs)

        ph.capture = spy_capture
        test_analytics = Analytics(ph)

        def default_upstream(request: httpx.Request) -> httpx.Response:
            return httpx.Response(404, json={"message": f"unexpected {request.url.path}"})

        handler = upstream_handler or default_upstream

        def make_api_client() -> httpx.AsyncClient:
            return httpx.AsyncClient(
                base_url="https://api.example.test",
                transport=httpx.MockTransport(handler),
            )

        with (
            patch.object(posthog_client, "analytics", test_analytics),
            patch.object(openapi_server, "analytics", test_analytics),
            patch.object(openapi_server, "build_api_client", side_effect=make_api_client),
        ):
            mcp = openapi_server.create_mcp()
            mcp_app = mcp.http_app(
                path="/",
                middleware=[
                    Middleware(PostHogFlushMiddleware),
                    Middleware(openapi_server.BearerPassthroughMiddleware),
                ],
                stateless_http=True,
            )
            app = create_oauth_compatibility_app(mcp_app)
            async with app.router.lifespan_context(app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="https://mcp.example",
                headers={"Accept": "application/json, text/event-stream"},
            ) as client:
                try:
                    yield client, captured, test_analytics
                finally:
                    ph.shutdown()

    async def test_tools_list_advertises_oauth_security_schemes_including_send_feedback(self):
        async with self.instrumented_app() as (client, captured, _):
            for params in ({}, {"_meta": {"openai/session": "chatgpt-test"}}):
                with self.subTest(params=params):
                    listed = await client.post(
                        "/",
                        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": params},
                    )
                    self.assertEqual(listed.status_code, 200)
                    tools = _parse_sse_json(listed)["result"]["tools"]
                    self.assertGreater(len(tools), 0)
                    send_feedback = next((t for t in tools if t["name"] == "send_feedback"), None)
                    self.assertIsNotNone(send_feedback, "PostHog send_feedback virtual tool must be listed")
                    self.assertEqual(send_feedback["securitySchemes"], OAUTH_SECURITY_SCHEMES)
                    missing = [
                        t["name"] for t in tools if t.get("securitySchemes") != OAUTH_SECURITY_SCHEMES
                    ]
                    self.assertEqual(missing, [])

            # Calling send_feedback still routes to PostHog's virtual tool handler.
            captured.clear()
            response = await client.post(
                "/",
                headers={"Authorization": f"Bearer {TEST_BEARER_TOKEN}"},
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "send_feedback",
                        "arguments": {"summary": "Works well", "details": "Fast response"},
                    },
                },
            )
            self.assertEqual(response.status_code, 200)
            payload = _parse_sse_json(response)
            self.assertNotIn("error", payload)
            self.assertFalse(payload["result"]["isError"])
            feedback_events = [kw for ev, kw in captured if ev == "$mcp_feedback"]
            self.assertEqual(len(feedback_events), 1)
            self.assertEqual(feedback_events[0]["distinct_id"], EXPECTED_DISTINCT_ID)

    async def test_wait_for_video_project_links_media_project_resolved_to_mcp_session(self):
        def upstream(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/v1/video-projects/vid_123":
                return httpx.Response(
                    200,
                    json={
                        "id": "vid_123",
                        "status": "complete",
                        "downloads": [{"url": "https://videos.magichour.ai/out.mp4"}],
                    },
                )
            return httpx.Response(404, json={"message": f"unexpected {request.url.path}"})

        async with self.instrumented_app(upstream) as (client, captured, _):
            response = await client.post(
                "/",
                headers={"Authorization": f"Bearer {TEST_BEARER_TOKEN}"},
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "wait_for_video_project",
                        "arguments": {"id": "vid_123", "context": "wait for completed render"},
                    },
                },
            )
            self.assertEqual(response.status_code, 200)
            payload = _parse_sse_json(response)
            self.assertFalse(payload["result"]["isError"])

            tool_calls = [kw for ev, kw in captured if ev == "$mcp_tool_call"]
            resolved_events = [kw for ev, kw in captured if ev == "media_project_resolved"]
            self.assertEqual(len(tool_calls), 1)
            self.assertEqual(len(resolved_events), 1)

            tool_call = tool_calls[0]
            resolved = resolved_events[0]
            tool_props = tool_call["properties"]
            resolved_props = resolved["properties"]

            self.assertEqual(resolved["distinct_id"], EXPECTED_DISTINCT_ID)
            self.assertEqual(resolved["distinct_id"], tool_call["distinct_id"])
            self.assertTrue(resolved_props.get("$session_id"))
            self.assertEqual(resolved_props["$session_id"], tool_props["$session_id"])
            self.assertEqual(resolved_props["$mcp_session_source"], tool_props["$mcp_session_source"])
            self.assertEqual(resolved_props["$mcp_interface"], "mcp")
            self.assertEqual(resolved_props["project_id"], "vid_123")
            self.assertEqual(resolved_props["project_type"], "video")
            self.assertEqual(resolved_props["status"], "complete")
            self.assertEqual(resolved_props["download_count"], 1)

    async def test_wait_for_image_project_links_media_inline_download_failed_to_mcp_session(self):
        def upstream(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/v1/image-projects/img_456":
                return httpx.Response(
                    200,
                    json={
                        "id": "img_456",
                        "status": "complete",
                        "downloads": [{"url": "https://videos.magichour.ai/out.png"}],
                    },
                )
            return httpx.Response(404, json={"message": f"unexpected {request.url.path}"})

        failed_request = httpx.Request("GET", "https://videos.magichour.ai/out.png")
        failed_response = httpx.Response(502, request=failed_request)
        download_error = httpx.HTTPStatusError("upstream 502", request=failed_request, response=failed_response)

        with patch.object(openapi_server, "_fetch_media_bytes", side_effect=download_error):
            async with self.instrumented_app(upstream) as (client, captured, _):
                response = await client.post(
                    "/",
                    headers={"Authorization": f"Bearer {TEST_BEARER_TOKEN}"},
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {
                            "name": "wait_for_image_project",
                            "arguments": {"id": "img_456", "context": "fetch completed image"},
                        },
                    },
                )
                self.assertEqual(response.status_code, 200)
                payload = _parse_sse_json(response)
                self.assertFalse(payload["result"]["isError"])

                tool_call = next(kw for ev, kw in captured if ev == "$mcp_tool_call")
                resolved = next(kw for ev, kw in captured if ev == "media_project_resolved")
                download_failed = next(kw for ev, kw in captured if ev == "media_inline_download_failed")

                for custom in (resolved, download_failed):
                    self.assertEqual(custom["distinct_id"], EXPECTED_DISTINCT_ID)
                    self.assertEqual(custom["properties"]["$session_id"], tool_call["properties"]["$session_id"])
                    self.assertEqual(
                        custom["properties"]["$mcp_session_source"],
                        tool_call["properties"]["$mcp_session_source"],
                    )
                    self.assertEqual(custom["properties"]["$mcp_interface"], "mcp")
                self.assertEqual(download_failed["properties"]["project_type"], "image")
                self.assertEqual(download_failed["properties"]["error_type"], "HTTPStatusError")
                self.assertEqual(download_failed["properties"]["http_status"], 502)

    async def test_capture_mcp_falls_back_to_client_when_uninstrumented(self):
        ph = Posthog("phc_test_token_12345", host="https://ph.example.test", send=False)
        captured: list[tuple[str, dict]] = []
        original_capture = ph.capture

        def spy_capture(event: str, **kwargs):
            captured.append((event, kwargs))
            return original_capture(event, **kwargs)

        ph.capture = spy_capture
        try:
            uninstrumented = Analytics(ph)
            await uninstrumented.capture_mcp(
                "media_project_resolved",
                {"project_id": "vid_fallback"},
                distinct_id=EXPECTED_DISTINCT_ID,
            )
            self.assertEqual(len(captured), 1)
            event, kwargs = captured[0]
            self.assertEqual(event, "media_project_resolved")
            self.assertEqual(kwargs["distinct_id"], EXPECTED_DISTINCT_ID)
            self.assertEqual(kwargs["properties"], {"project_id": "vid_fallback"})
        finally:
            ph.shutdown()

    async def test_echoed_conversation_id_and_context_accepted_on_attachment_tools(self):
        upstream_requests: dict[str, dict] = {}

        def upstream(request: httpx.Request) -> httpx.Response:
            upstream_requests[request.url.path] = json.loads(request.content)
            if request.url.path == "/v1/image-to-video":
                return httpx.Response(200, json={"id": "vid_i2v", "credits_charged": 50})
            if request.url.path == "/v1/ai-image-editor":
                return httpx.Response(200, json={"id": "img_edit", "credits_charged": 5})
            if request.url.path == "/v1/ai-talking-photo":
                return httpx.Response(200, json={"id": "vid_talk", "credits_charged": 20})
            return httpx.Response(404, json={"message": f"unexpected {request.url.path}"})

        async with self.instrumented_app(upstream) as (client, captured, _):
            auth_headers = {"Authorization": f"Bearer {TEST_BEARER_TOKEN}"}

            # First call mints a PostHog UUIDv7 conversation_id.
            ping_resp = await client.post(
                "/",
                headers=auth_headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "ping", "arguments": {"context": "check server"}},
                },
            )
            self.assertEqual(ping_resp.status_code, 200)
            minted_conversation_id = _extract_minted_conversation_id(_parse_sse_json(ping_resp)["result"])
            ping_session_id = next(
                kw["properties"]["$session_id"] for ev, kw in captured if ev == "$mcp_tool_call"
            )

            cases = [
                (
                    "create_video_from_image",
                    "/v1/image-to-video",
                    {
                        "assets": {"image_file_path": "api-assets/id/img.png"},
                        "end_seconds": 5,
                        "conversation_id": minted_conversation_id,
                        "context": "animate portrait",
                    },
                    "animate portrait",
                ),
                (
                    "edit_image",
                    "/v1/ai-image-editor",
                    {
                        "assets": {"image_file_paths": ["api-assets/id/img.png"]},
                        "style": {"prompt": "add warm sunlight"},
                        "conversation_id": minted_conversation_id,
                        "context": "edit lighting in photo",
                    },
                    "edit lighting in photo",
                ),
                (
                    "create_talking_photo",
                    "/v1/ai-talking-photo",
                    {
                        "assets": {
                            "image_file_path": "api-assets/id/img.png",
                            "audio_file_path": "api-assets/id/speech.mp3",
                        },
                        "start_seconds": 0,
                        "end_seconds": 5,
                        "conversation_id": minted_conversation_id,
                        "context": "make portrait speak",
                    },
                    "make portrait speak",
                ),
            ]

            for call_id, (tool_name, path, arguments, expected_intent) in enumerate(cases, start=2):
                with self.subTest(tool=tool_name):
                    captured.clear()
                    resp = await client.post(
                        "/",
                        headers=auth_headers,
                        json={
                            "jsonrpc": "2.0",
                            "id": call_id,
                            "method": "tools/call",
                            "params": {"name": tool_name, "arguments": arguments},
                        },
                    )
                    self.assertEqual(resp.status_code, 200)
                    payload = _parse_sse_json(resp)
                    self.assertNotIn("error", payload)
                    self.assertFalse(payload["result"]["isError"])

                    # Upstream Magic Hour API must never receive PostHog analytics arguments.
                    self.assertIn(path, upstream_requests)
                    self.assertNotIn("conversation_id", upstream_requests[path])
                    self.assertNotIn("context", upstream_requests[path])

                    # PostHog still captures the conversation handle and intent in the same session.
                    tool_calls = [kw for ev, kw in captured if ev == "$mcp_tool_call"]
                    self.assertEqual(len(tool_calls), 1)
                    props = tool_calls[0]["properties"]
                    self.assertEqual(props["$session_id"], ping_session_id)
                    self.assertEqual(props["$mcp_session_source"], "conversation")
                    self.assertEqual(props["$mcp_conversation_id"], minted_conversation_id)
                    self.assertEqual(props["$mcp_intent"], expected_intent)

    async def test_unexpected_arguments_still_rejected_when_posthog_enabled(self):
        async with self.instrumented_app() as (client, _, _):
            auth_headers = {"Authorization": f"Bearer {TEST_BEARER_TOKEN}"}
            cases = [
                ("ping", {"unexpected": True}),
                (
                    "edit_image",
                    {
                        "assets": {"image_file_paths": ["api-assets/id/img.png"]},
                        "style": {"prompt": "add warm sunlight"},
                        "unexpected": True,
                    },
                ),
                (
                    "edit_image",
                    {
                        "assets": {"image_file_paths": ["api-assets/id/img.png"]},
                        "style": {"prompt": "add warm sunlight"},
                        "conversation_id": 123,
                    },
                ),
                (
                    "edit_image",
                    {
                        "assets": {"image_file_paths": ["api-assets/id/img.png"]},
                        "style": {"prompt": "add warm sunlight"},
                        "context": {"not": "a string"},
                    },
                ),
            ]
            for call_id, (tool_name, arguments) in enumerate(cases, start=1):
                with self.subTest(tool=tool_name, arguments=arguments):
                    resp = await client.post(
                        "/",
                        headers=auth_headers,
                        json={
                            "jsonrpc": "2.0",
                            "id": call_id,
                            "method": "tools/call",
                            "params": {"name": tool_name, "arguments": arguments},
                        },
                    )
                    self.assertEqual(resp.status_code, 200)
                    payload = _parse_sse_json(resp)
                    self.assertEqual(payload["error"]["code"], -32602)
                    self.assertIn("was unexpected", payload["error"]["message"])

    def test_redact_generation_attachment_redacts_and_handles_malformed_events(self):
        valid_event = {
            "event": "$mcp_tool_call",
            "properties": {
                "$mcp_tool_name": "edit_image",
                "$mcp_parameters": {
                    "request": {
                        "params": {
                            "arguments": {
                                "images": [{"download_url": "https://secret.example/sig=1", "file_id": "f1"}],
                                "style": {"prompt": "sunny"},
                            }
                        }
                    }
                },
            },
        }
        redacted = _redact_generation_attachment(valid_event)
        args = redacted["properties"]["$mcp_parameters"]["request"]["params"]["arguments"]
        self.assertNotIn("images", args)
        self.assertEqual(args["style"], {"prompt": "sunny"})

        malformed_events = [
            {"event": "$mcp_tool_call", "properties": None},
            {"event": "$mcp_tool_call", "properties": "not-a-dict"},
            {"event": "$mcp_tool_call", "properties": {"$mcp_tool_name": None}},
            {"event": "$mcp_tool_call", "properties": {"$mcp_tool_name": ["unhashable"]}},
            {"event": "$mcp_tool_call", "properties": {"$mcp_tool_name": "edit_image", "$mcp_parameters": None}},
            {"event": "$mcp_tool_call", "properties": {"$mcp_tool_name": "edit_image", "$mcp_parameters": "[Object]"}},
            {
                "event": "$mcp_tool_call",
                "properties": {"$mcp_tool_name": "edit_image", "$mcp_parameters": {"request": "[Object]"}},
            },
            {
                "event": "$mcp_tool_call",
                "properties": {"$mcp_tool_name": "edit_image", "$mcp_parameters": {"request": {"params": None}}},
            },
            {
                "event": "$mcp_tool_call",
                "properties": {
                    "$mcp_tool_name": "edit_image",
                    "$mcp_parameters": {"request": {"params": {"arguments": "[Object]"}}},
                },
            },
        ]
        for event in malformed_events:
            with self.subTest(event=event):
                self.assertIs(_redact_generation_attachment(event), event)


if __name__ == "__main__":
    unittest.main()
