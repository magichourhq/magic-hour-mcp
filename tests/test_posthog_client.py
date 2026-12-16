import asyncio
import json
import os
import threading
import time
import unittest
from contextlib import contextmanager
from unittest.mock import AsyncMock, patch

import httpx
import posthog.capture_send as capture_send
import requests
from fastmcp import FastMCP
from starlette.requests import Request

from mcp_magichour import posthog_client
from mcp_magichour.app_events import app_events
from mcp_magichour.posthog_client import Analytics, PostHogFlushMiddleware, initialize_posthog
from mcp_magichour.server import capture_unhandled_exception


@contextmanager
def real_posthog(on_post=lambda: None):
    """Yield a real configured PostHog client whose ingest POSTs are recorded, not sent."""
    posts: list[list[str]] = []

    def fake_post_v1(api_key, host, batch_body, **kwargs):
        posts.append([event.get("event") for event in batch_body.get("batch", [])])
        on_post()
        response = requests.Response()
        response.status_code = 200
        results = {event["uuid"]: {"result": "ok"} for event in batch_body.get("batch", [])}
        response._content = json.dumps({"results": results}).encode("utf-8")
        return response

    with (
        patch.dict(os.environ, {"POSTHOG_PROJECT_TOKEN": "phc_test_token"}),
        patch.object(capture_send, "_post_v1", side_effect=fake_post_v1),
    ):
        client = initialize_posthog()
        try:
            yield client, posts
        finally:
            client.shutdown()


class RealClientFlushTests(unittest.IsolatedAsyncioTestCase):
    async def test_request_events_are_batched_without_blocking_event_loop(self):
        with real_posthog(on_post=lambda: time.sleep(0.08)) as (client, posts):
            analytics = Analytics(client)
            analytics.instrument_mcp(FastMCP("test-batch"))
            ticks = 0
            stop = asyncio.Event()

            async def heartbeat() -> None:
                nonlocal ticks
                while not stop.is_set():
                    await asyncio.sleep(0.01)
                    ticks += 1

            heartbeat_task = asyncio.create_task(heartbeat())
            await asyncio.sleep(0.02)
            ticks = 0
            client.capture("$mcp_tool_call", distinct_id="user_1")
            await analytics.capture_media_project_resolved(
                distinct_id="user_1", project_id="proj_1", project_type="image", status="complete", download_count=1
            )
            analytics.capture_exception(RuntimeError("boom"))
            await analytics.flush_mcp()
            stop.set()
            await heartbeat_task
            self.assertEqual(posts, [["$mcp_tool_call", "media_project_resolved", "$exception"]])
            self.assertGreaterEqual(ticks, 4)

    async def test_flush_mcp_is_bounded_when_ingest_hangs(self):
        release = threading.Event()
        with (
            patch.object(posthog_client, "POSTHOG_FLUSH_TIMEOUT_SECONDS", 0.1, create=True),
            real_posthog(on_post=lambda: release.wait(timeout=1.0)) as (client, _),
        ):
            analytics = Analytics(client)
            analytics.instrument_mcp(FastMCP("test-hang"))
            try:
                start = time.perf_counter()
                client.capture("$mcp_tool_call", distinct_id="user_1")
                await analytics.flush_mcp()
                elapsed = time.perf_counter() - start
            finally:
                release.set()

        self.assertLess(elapsed, 0.5)


class ServerlessEntrypointFlushTests(unittest.IsolatedAsyncioTestCase):
    async def test_middleware_flushes_http_requests_even_on_error_and_skips_lifespan(self):
        async def failing_app(scope, receive, send):
            if scope["type"] == "http":
                raise RuntimeError("handler boom")

        middleware = PostHogFlushMiddleware(failing_app)
        with patch.object(posthog_client.analytics, "flush_mcp", new_callable=AsyncMock) as flush_mcp:
            await middleware({"type": "lifespan"}, AsyncMock(), AsyncMock())
            flush_mcp.assert_not_awaited()
            with self.assertRaisesRegex(RuntimeError, "handler boom"):
                await middleware({"type": "http"}, AsyncMock(), AsyncMock())
        flush_mcp.assert_awaited_once()

    async def test_app_event_is_sent_before_response_completes(self):
        with real_posthog() as (client, posts), patch.object(posthog_client.analytics, "_client", client):
            transport = httpx.ASGITransport(app=app_events)
            async with httpx.AsyncClient(transport=transport, base_url="https://mcp.example") as http:
                response = await http.post("/app/events", json={"error": "media_load"})
            self.assertEqual(response.status_code, 202)
            self.assertEqual(posts, [["mcp_app_error"]])

    async def test_unhandled_exception_is_sent_before_500_returns(self):
        request = Request({"type": "http", "method": "GET", "path": "/", "headers": [], "query_string": b""})
        with real_posthog() as (client, posts), patch.object(posthog_client.analytics, "_client", client):
            response = await capture_unhandled_exception(request, RuntimeError("unhandled boom"))
            self.assertEqual(response.status_code, 500)
            self.assertEqual(posts, [["$exception"]])


if __name__ == "__main__":
    unittest.main()
