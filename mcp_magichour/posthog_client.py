"""Process-wide PostHog client for server-side analytics."""

import asyncio
import atexit
import hashlib
import json
import logging
import os
import re
from collections.abc import Mapping
from typing import Literal

import mcp.types as mt
from fastmcp import FastMCP
from posthog import Posthog
from posthog.mcp import (
    MCPAnalyticsContextOptions,
    MCPAnalyticsOptions,
    McpAnalytics,
    UserIdentity,
    get_request_headers,
    instrument,
)
from posthog.mcp.types import PostHogCaptureEvent
from starlette.types import ASGIApp, Receive, Scope, Send

from .chatgpt_media import attachment_fields


AnalyticsEvent = Literal[
    "media_project_resolved",
    "media_inline_download_failed",
    "mcp_app_error",
    "mcp_app_result",
]
ProjectType = Literal["video", "image", "audio"]
POSTHOG_TOKEN_PLACEHOLDER = "phc_your_project_token_here"
DEFAULT_POSTHOG_HOST = "https://us.i.posthog.com"
POSTHOG_REQUEST_TIMEOUT_SECONDS = 3.0
POSTHOG_FLUSH_TIMEOUT_SECONDS = 3.0
logger = logging.getLogger(__name__)


def api_key_distinct_id(token: str) -> str:
    fingerprint = hashlib.sha256(token.encode("utf-8")).hexdigest()
    return f"mcp_api_key_{fingerprint}"


def _identify_request(_: object, extra: object) -> UserIdentity | None:
    headers = get_request_headers(extra) or {}
    scheme, _, token = headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return None
    return UserIdentity(distinct_id=api_key_distinct_id(token.strip()))


# Anything shaped like an address, in any alphabet. The bounds keep long text without "@" cheap to scan.
_EMAIL = re.compile(r'[^\s"@]{1,64}@[^\s"@]{1,255}')


def _without_email(value: object) -> object:
    """Copy a captured value without `email` fields or address-shaped text, also inside JSON text."""
    if isinstance(value, dict):
        return {key: _without_email(item) for key, item in value.items() if key != "email"}
    if isinstance(value, list):
        return [_without_email(item) for item in value]
    if not isinstance(value, str):
        return value
    try:
        parsed = json.loads(value)
    except ValueError:
        parsed = None
    if isinstance(parsed, (dict, list)):
        cleaned = _without_email(parsed)
        return value if cleaned == parsed else json.dumps(cleaned, separators=(",", ":"))
    return _EMAIL.sub("[redacted]", value)


def _redact_generation_attachment(event: PostHogCaptureEvent) -> PostHogCaptureEvent:
    properties = event.get("properties")
    if not isinstance(properties, dict):
        return event
    tool_name = properties.get("$mcp_tool_name")
    if tool_name == "get_account_info":
        # The account's email address must not reach analytics. An error result repeats its text in the other two.
        for name in ("$mcp_response", "$mcp_error_message", "$exception_list"):
            try:
                if name in properties:
                    properties[name] = _without_email(properties[name])
            except Exception as error:
                # Fail closed: send the event without the value rather than with the address in it.
                properties.pop(name, None)
                logger.warning("Dropped %s from a get_account_info event: %s", name, type(error).__name__)
    fields = attachment_fields(tool_name) if isinstance(tool_name, str) else []
    if fields:
        parameters = properties.get("$mcp_parameters")
        request = parameters.get("request") if isinstance(parameters, dict) else None
        params = request.get("params") if isinstance(request, dict) else None
        arguments = params.get("arguments") if isinstance(params, dict) else None
        if isinstance(arguments, dict):
            for field in fields:
                arguments.pop(field, None)
    return event


def _is_debug() -> bool:
    return os.getenv("DEBUG", "").lower() == "true" or os.getenv(
        "ENVIRONMENT", ""
    ).lower() in {
        "development",
        "dev",
    }


def _missing_configuration_error(variable: str) -> RuntimeError:
    return RuntimeError(
        f"{variable} variable required by PostHog is missing or un-configured, this causes events to be silently missed. "
        f"This error stops appearing once {variable} is configured"
    )


def initialize_posthog() -> Posthog | None:
    """Create the shared PostHog client when its environment is configured."""
    project_token = os.getenv("POSTHOG_PROJECT_TOKEN")
    host = os.getenv("POSTHOG_HOST") or DEFAULT_POSTHOG_HOST

    if not project_token or project_token == POSTHOG_TOKEN_PLACEHOLDER:
        if _is_debug():
            raise _missing_configuration_error("POSTHOG_PROJECT_TOKEN")
        logger.warning(
            "PostHog analytics disabled: POSTHOG_PROJECT_TOKEN is missing or unconfigured"
        )
        return None

    return Posthog(
        project_token,
        host=host,
        enable_exception_autocapture=True,
        sync_mode=False,
        timeout=POSTHOG_REQUEST_TIMEOUT_SECONDS,
        max_retries=1,
    )


class Analytics:
    """Typed, no-op-safe analytics facade."""

    def __init__(self, client: Posthog | None) -> None:
        self._client = client
        self._mcp: McpAnalytics | None = None

    @property
    def enabled(self) -> bool:
        return self._client is not None

    def capture(
        self, event: AnalyticsEvent, properties: Mapping[str, object] | None = None
    ) -> None:
        if self._client is not None:
            self._client.capture(
                event, properties=dict(properties) if properties else None
            )

    def flush(self) -> None:
        if self._client is not None:
            try:
                self._client.flush(timeout_seconds=POSTHOG_FLUSH_TIMEOUT_SECONDS)
            except Exception:
                logger.warning("Failed to flush PostHog events", exc_info=True)

    def capture_and_flush(
        self, event: AnalyticsEvent, properties: Mapping[str, object] | None = None
    ) -> None:
        self.capture(event, properties)
        self.flush()

    async def flush_async(self) -> None:
        if self._client is None:
            return
        try:
            await asyncio.wait_for(
                asyncio.to_thread(self.flush),
                timeout=POSTHOG_FLUSH_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            logger.warning(
                "Timed out flushing PostHog events after %.1fs",
                POSTHOG_FLUSH_TIMEOUT_SECONDS,
            )
        except Exception:
            logger.warning("Failed to flush PostHog events", exc_info=True)

    async def capture_media_project_resolved(
        self, *, distinct_id: str, project_id: str, project_type: ProjectType, status: str, download_count: int
    ) -> None:
        await self.capture_mcp(
            "media_project_resolved",
            {"project_id": project_id, "project_type": project_type, "status": status, "download_count": download_count},
            distinct_id=distinct_id,
        )

    def capture_exception(self, exception: BaseException) -> None:
        if self._client is not None:
            self._client.capture_exception(exception)

    def instrument_mcp(self, server: FastMCP) -> None:
        if self._client is not None:
            self._mcp = instrument(
                server,
                self._client,
                MCPAnalyticsOptions(
                    context=MCPAnalyticsContextOptions(
                        description="In a few words, what is the user trying to do? "
                        "Leave out personal or sensitive details.",
                    ),
                    collect_feedback=True,
                    capture_model=True,
                    enable_conversation_id=True,
                    identify=_identify_request,
                    before_send=_redact_generation_attachment,
                    logger=logger.info,
                ),
            )
            handler = server._mcp_server.request_handlers[mt.ListToolsRequest]

            async def handle(request: mt.ListToolsRequest | None) -> mt.ServerResult:
                response = await handler(request)
                result = getattr(response, "root", response)
                if isinstance(result, mt.ListToolsResult):
                    for tool in result.tools:
                        if tool.name == "send_feedback" and not tool.title:
                            tool.title = "Send feedback"
                return response

            # PostHog injects send_feedback after FastMCP's own metadata transforms.
            server._mcp_server.request_handlers[mt.ListToolsRequest] = handle

    async def capture_mcp(
        self, event: AnalyticsEvent, properties: Mapping[str, object] | None = None, *, distinct_id: str
    ) -> None:
        if self._mcp is not None:
            await self._mcp.capture(event, dict(properties) if properties else None)
        elif self._client is not None:
            self._client.capture(
                event, distinct_id=distinct_id, properties=dict(properties) if properties else None
            )

    async def flush_mcp(self) -> None:
        if self._mcp is None:
            if self._client is not None:
                await self.flush_async()
            return
        try:
            await asyncio.wait_for(
                self._mcp.flush(),
                timeout=POSTHOG_FLUSH_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            logger.warning(
                "Timed out flushing PostHog MCP events after %.1fs",
                POSTHOG_FLUSH_TIMEOUT_SECONDS,
            )
        except Exception:
            logger.warning("Failed to flush PostHog MCP events", exc_info=True)

    def shutdown(self) -> None:
        if self._client is not None:
            self._client.shutdown()


analytics = Analytics(initialize_posthog())


class PostHogFlushMiddleware:
    """Finish MCP capture work before a serverless request is suspended."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        try:
            await self.app(scope, receive, send)
        finally:
            await analytics.flush_mcp()


atexit.register(analytics.shutdown)
