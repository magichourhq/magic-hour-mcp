import asyncio
import json
import logging
import os
import threading
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import posthog.capture_send as capture_send
import requests
from fastmcp import FastMCP
from starlette.requests import Request

from mcp_magichour import posthog_client
from mcp_magichour.app_events import app_events
from mcp_magichour.posthog_client import (
    DEFAULT_POSTHOG_HOST,
    POSTHOG_FLUSH_TIMEOUT_SECONDS,
    POSTHOG_REQUEST_TIMEOUT_SECONDS,
    POSTHOG_TOKEN_PLACEHOLDER,
    Analytics,
    PostHogFlushMiddleware,
    initialize_posthog,
)
from mcp_magichour.server import capture_unhandled_exception


def _ok_v1_response(batch_body: dict) -> requests.Response:
    response = requests.Response()
    response.status_code = 200
    events = batch_body.get("batch", [])
    results = {event["uuid"]: {"result": "ok"} for event in events if "uuid" in event}
    response._content = json.dumps({"results": results}).encode("utf-8")
    response.headers["Content-Type"] = "application/json"
    return response


class InitializePostHogTests(unittest.TestCase):
    def test_initialize_posthog_uses_nonblocking_bounded_config(self):
        with (
            patch.dict(
                os.environ,
                {"POSTHOG_PROJECT_TOKEN": "phc_test_token"},
                clear=False,
            ),
            patch.object(posthog_client, "Posthog") as mock_posthog,
        ):
            os.environ.pop("POSTHOG_HOST", None)
            client = initialize_posthog()

        self.assertIs(client, mock_posthog.return_value)
        mock_posthog.assert_called_once_with(
            "phc_test_token",
            host=DEFAULT_POSTHOG_HOST,
            enable_exception_autocapture=True,
            sync_mode=False,
            timeout=POSTHOG_REQUEST_TIMEOUT_SECONDS,
            max_retries=1,
        )

    def test_initialize_posthog_respects_custom_host(self):
        with (
            patch.dict(
                os.environ,
                {
                    "POSTHOG_PROJECT_TOKEN": "phc_test_token",
                    "POSTHOG_HOST": "https://eu.i.posthog.com",
                },
                clear=False,
            ),
            patch.object(posthog_client, "Posthog") as mock_posthog,
        ):
            initialize_posthog()

        mock_posthog.assert_called_once_with(
            "phc_test_token",
            host="https://eu.i.posthog.com",
            enable_exception_autocapture=True,
            sync_mode=False,
            timeout=POSTHOG_REQUEST_TIMEOUT_SECONDS,
            max_retries=1,
        )

    def test_initialize_posthog_returns_none_when_unconfigured_outside_debug(self):
        with (
            patch.dict(
                os.environ,
                {
                    "POSTHOG_PROJECT_TOKEN": POSTHOG_TOKEN_PLACEHOLDER,
                    "DEBUG": "false",
                    "ENVIRONMENT": "production",
                },
                clear=False,
            ),
            self.assertLogs(posthog_client.__name__, level=logging.WARNING),
        ):
            self.assertIsNone(initialize_posthog())


class AnalyticsFlushTests(unittest.IsolatedAsyncioTestCase):
    async def test_noop_when_client_is_none(self):
        analytics = Analytics(None)
        analytics.capture("mcp_app_error", {"error": "media_load"})
        analytics.capture_and_flush("mcp_app_error", {"error": "media_load"})
        analytics.flush()
        await analytics.flush_async()
        await analytics.flush_mcp()
        analytics.shutdown()

    def test_flush_passes_timeout_and_swallows_errors(self):
        client = MagicMock()
        analytics = Analytics(client)
        analytics.flush()
        client.flush.assert_called_once_with(timeout_seconds=POSTHOG_FLUSH_TIMEOUT_SECONDS)

        client.flush.side_effect = RuntimeError("flush boom")
        with self.assertLogs(posthog_client.__name__, level=logging.WARNING) as captured:
            analytics.flush()
        self.assertIn("Failed to flush PostHog events", "\n".join(captured.output))

    def test_capture_and_flush_captures_then_flushes(self):
        calls: list[str] = []
        client = MagicMock()
        client.capture.side_effect = lambda *args, **kwargs: calls.append("capture")
        client.flush.side_effect = lambda *args, **kwargs: calls.append("flush")

        analytics = Analytics(client)
        analytics.capture_and_flush("mcp_app_error", {"error": "media_load"})

        self.assertEqual(calls, ["capture", "flush"])
        client.capture.assert_called_once_with("mcp_app_error", properties={"error": "media_load"})
        client.flush.assert_called_once_with(timeout_seconds=POSTHOG_FLUSH_TIMEOUT_SECONDS)

    async def test_flush_async_runs_off_event_loop_thread(self):
        loop_thread_id = threading.get_ident()
        flush_thread_ids: list[int] = []

        def fake_flush(*, timeout_seconds: float) -> None:
            flush_thread_ids.append(threading.get_ident())
            time.sleep(0.05)

        client = MagicMock()
        client.flush.side_effect = fake_flush
        analytics = Analytics(client)

        concurrent_ticks = 0

        async def ticker() -> None:
            nonlocal concurrent_ticks
            for _ in range(3):
                await asyncio.sleep(0.01)
                concurrent_ticks += 1

        await asyncio.gather(analytics.flush_async(), ticker())

        self.assertEqual(len(flush_thread_ids), 1)
        self.assertNotEqual(flush_thread_ids[0], loop_thread_id)
        self.assertGreaterEqual(concurrent_ticks, 3)

    async def test_flush_async_times_out_and_logs_warning(self):
        release = threading.Event()

        def hanging_flush(*, timeout_seconds: float) -> None:
            release.wait(timeout=2.0)

        client = MagicMock()
        client.flush.side_effect = hanging_flush
        analytics = Analytics(client)

        try:
            with (
                patch.object(posthog_client, "POSTHOG_FLUSH_TIMEOUT_SECONDS", 0.05),
                self.assertLogs(posthog_client.__name__, level=logging.WARNING) as captured,
            ):
                start = time.perf_counter()
                await analytics.flush_async()
                elapsed = time.perf_counter() - start
        finally:
            release.set()

        self.assertLess(elapsed, 0.5)
        self.assertIn("Timed out flushing PostHog events", "\n".join(captured.output))

    async def test_flush_mcp_bounds_hanging_mcp_flush(self):
        client = MagicMock()
        analytics = Analytics(client)
        mcp_analytics = MagicMock()

        async def hanging_mcp_flush() -> None:
            await asyncio.sleep(5.0)

        mcp_analytics.flush = AsyncMock(side_effect=hanging_mcp_flush)
        analytics._mcp = mcp_analytics

        with (
            patch.object(posthog_client, "POSTHOG_FLUSH_TIMEOUT_SECONDS", 0.05),
            self.assertLogs(posthog_client.__name__, level=logging.WARNING) as captured,
        ):
            start = time.perf_counter()
            await analytics.flush_mcp()
            elapsed = time.perf_counter() - start

        self.assertLess(elapsed, 0.5)
        self.assertIn("Timed out flushing PostHog MCP events", "\n".join(captured.output))

    async def test_flush_mcp_logs_warning_on_error_without_raising(self):
        client = MagicMock()
        analytics = Analytics(client)
        mcp_analytics = MagicMock()
        mcp_analytics.flush = AsyncMock(side_effect=RuntimeError("mcp flush failed"))
        analytics._mcp = mcp_analytics

        with self.assertLogs(posthog_client.__name__, level=logging.WARNING) as captured:
            await analytics.flush_mcp()

        self.assertIn("Failed to flush PostHog MCP events", "\n".join(captured.output))

    async def test_flush_mcp_falls_back_to_flush_async_when_not_instrumented(self):
        client = MagicMock()
        analytics = Analytics(client)
        self.assertIsNone(analytics._mcp)

        with patch.object(analytics, "flush_async", new_callable=AsyncMock) as mock_flush_async:
            await analytics.flush_mcp()

        mock_flush_async.assert_awaited_once_with()

    async def test_real_client_batches_events_without_blocking_event_loop(self):
        posts: list[list[str]] = []

        def fake_post_v1(
            api_key,
            host,
            batch_body,
            *,
            attempt,
            request_id,
            compression,
            timeout,
            sdk_info,
            session,
            path,
        ):
            self.assertEqual(timeout, POSTHOG_REQUEST_TIMEOUT_SECONDS)
            posts.append([event.get("event") for event in batch_body.get("batch", [])])
            time.sleep(0.08)
            return _ok_v1_response(batch_body)

        with (
            patch.dict(
                os.environ,
                {"POSTHOG_PROJECT_TOKEN": "phc_test_batch_token"},
                clear=False,
            ),
            patch.object(capture_send, "_post_v1", side_effect=fake_post_v1),
        ):
            client = initialize_posthog()
            assert client is not None
            self.assertFalse(client.sync_mode)
            self.assertEqual(client.max_retries, 1)

            analytics = Analytics(client)
            analytics.instrument_mcp(FastMCP("test-batch"))
            try:
                ticks = 0
                stop = asyncio.Event()

                async def heartbeat() -> None:
                    nonlocal ticks
                    while not stop.is_set():
                        await asyncio.sleep(0.01)
                        ticks += 1

                hb_task = asyncio.create_task(heartbeat())
                await asyncio.sleep(0.02)
                ticks = 0

                client.capture("$mcp_tool_call", distinct_id="user_1")
                await analytics.capture_media_project_resolved(
                    distinct_id="user_1",
                    project_id="proj_1",
                    project_type="image",
                    status="complete",
                    download_count=1,
                )
                analytics.capture_exception(RuntimeError("boom"))
                await analytics.flush_mcp()

                stop.set()
                await hb_task
            finally:
                client.shutdown()

        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0], ["$mcp_tool_call", "media_project_resolved", "$exception"])
        self.assertGreaterEqual(ticks, 4)

    async def test_real_client_flush_mcp_bounds_hanging_ingest(self):
        release = threading.Event()

        def hanging_post_v1(*args, **kwargs):
            release.wait(timeout=2.0)
            return _ok_v1_response(args[2])

        with (
            patch.dict(
                os.environ,
                {"POSTHOG_PROJECT_TOKEN": "phc_test_hang_token"},
                clear=False,
            ),
            patch.object(capture_send, "_post_v1", side_effect=hanging_post_v1),
            patch.object(posthog_client, "POSTHOG_FLUSH_TIMEOUT_SECONDS", 0.05),
        ):
            client = initialize_posthog()
            assert client is not None
            analytics = Analytics(client)
            analytics.instrument_mcp(FastMCP("test-hang"))
            try:
                client.capture("$mcp_tool_call", distinct_id="user_1")
                with self.assertLogs(posthog_client.__name__, level=logging.WARNING) as captured:
                    start = time.perf_counter()
                    await analytics.flush_mcp()
                    elapsed = time.perf_counter() - start
            finally:
                release.set()
                client.shutdown()

        self.assertLess(elapsed, 0.5)
        self.assertIn("Timed out flushing PostHog MCP events", "\n".join(captured.output))


class PostHogFlushMiddlewareTests(unittest.IsolatedAsyncioTestCase):
    async def test_flushes_on_http_scope_including_on_error(self):
        async def ok_app(scope, receive, send):
            return None

        async def failing_app(scope, receive, send):
            raise RuntimeError("handler boom")

        with patch.object(posthog_client.analytics, "flush_mcp", new_callable=AsyncMock) as mock_flush:
            middleware = PostHogFlushMiddleware(ok_app)
            await middleware({"type": "http"}, AsyncMock(), AsyncMock())
            self.assertEqual(mock_flush.await_count, 1)

            failing_middleware = PostHogFlushMiddleware(failing_app)
            with self.assertRaisesRegex(RuntimeError, "handler boom"):
                await failing_middleware({"type": "http"}, AsyncMock(), AsyncMock())
            self.assertEqual(mock_flush.await_count, 2)

    async def test_skips_flush_on_non_http_scopes(self):
        called_scopes: list[str] = []

        async def app(scope, receive, send):
            called_scopes.append(scope["type"])

        middleware = PostHogFlushMiddleware(app)
        with patch.object(posthog_client.analytics, "flush_mcp", new_callable=AsyncMock) as mock_flush:
            await middleware({"type": "lifespan"}, AsyncMock(), AsyncMock())
            await middleware({"type": "websocket"}, AsyncMock(), AsyncMock())

        self.assertEqual(called_scopes, ["lifespan", "websocket"])
        mock_flush.assert_not_awaited()


class ServerlessEntrypointFlushTests(unittest.IsolatedAsyncioTestCase):
    async def test_app_events_uses_capture_and_flush_background_task(self):
        with patch.object(posthog_client.analytics, "capture_and_flush") as mock_capture_and_flush:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app_events),
                base_url="https://mcp.example",
            ) as client:
                response = await client.post("/app/events", json={"error": "media_load"})

        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.headers.get("cache-control"), "no-store")
        mock_capture_and_flush.assert_called_once_with("mcp_app_error", {"error": "media_load"})

    async def test_app_events_does_not_capture_invalid_payload(self):
        with patch.object(posthog_client.analytics, "capture_and_flush") as mock_capture_and_flush:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app_events),
                base_url="https://mcp.example",
            ) as client:
                response = await client.post("/app/events", json={"error": "unknown_error"})

        self.assertEqual(response.status_code, 400)
        mock_capture_and_flush.assert_not_called()

    async def test_capture_unhandled_exception_captures_and_flushes_async(self):
        calls: list[str] = []
        exc = RuntimeError("unhandled boom")

        def record_capture(captured_exc: BaseException) -> None:
            self.assertIs(captured_exc, exc)
            calls.append("capture_exception")

        async def record_flush() -> None:
            calls.append("flush_async")

        request = Request(
            {
                "type": "http",
                "method": "GET",
                "path": "/broken",
                "headers": [],
                "query_string": b"",
            }
        )

        with (
            patch.object(posthog_client.analytics, "capture_exception", side_effect=record_capture),
            patch.object(posthog_client.analytics, "flush_async", side_effect=record_flush),
        ):
            response = await capture_unhandled_exception(request, exc)

        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.body, b"Internal Server Error")
        self.assertEqual(calls, ["capture_exception", "flush_async"])


if __name__ == "__main__":
    unittest.main()
