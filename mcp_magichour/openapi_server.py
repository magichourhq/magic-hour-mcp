from __future__ import annotations

import asyncio
import json
import math
import mimetypes
import os
import re
import tempfile
from base64 import b64encode
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any, Literal, TypeVar
from urllib.parse import quote, urlparse

import httpx
import mcp.types as mt
from fastmcp import FastMCP
from fastmcp.apps import AppConfig, ResourceCSP
from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import CallNext, Middleware as ToolMiddleware, MiddlewareContext
from fastmcp.server.providers.openapi import MCPType, RouteMap
from fastmcp.tools.base import Tool, ToolResult
from fastmcp.utilities.types import Audio, Image
from mcp.types import (
    BlobResourceContents,
    CallToolRequestParams,
    EmbeddedResource,
    Icon,
    ResourceLink,
    TextContent,
    ToolAnnotations,
)
from pydantic import BaseModel, Field
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from . import media_tools
from .app_events import app_events
from .chatgpt_media import (
    CHATGPT_CHECKOUT_TOOLS, ChatGPTFile, ProjectType, add_chatgpt_media_inputs,
    is_chatgpt_request, is_openai_request, prepare_chatgpt_media, with_curated_voices,
)
from .helper_schemas import PROJECT_WAIT_OUTPUT_SCHEMA
from .openapi_auth import BearerPassthroughAuth, BearerPassthroughMiddleware, current_authorization_header
from .mcp_errors import APIErrorRecoveryMiddleware, UnsupportedResolutionMiddleware, install_structured_tool_errors
from .oauth_compat import MCPToolOAuthMiddleware, create_oauth_compatibility_app
from .openapi_policies import (
    GENERATION_ESTIMATE_PATHS,
    PROJECT_CONTENT_BLOCK_GUIDANCE,
    apply_magic_hour_policies,
    current_tool_replacements,
    image_model_resolutions,
    customize_openapi_component,
    VIDEO_CREATE_INVOCATION,
)
from .posthog_client import PostHogFlushMiddleware, analytics, api_key_distinct_id
from .project_result_app import (
    MCP_APP_ASSET_PATH,
    MCP_APP_DIST_PATH,
    MCP_APP_MEDIA_ORIGIN,
    MCP_APP_MIME_TYPE,
    MCP_APP_ORIGIN,
    MCP_APP_SERVER_ORIGIN,
    MCP_APP_VIEW_CSP,
    MCP_APP_VIEW_PATH,
    MCP_APP_VIEW_URI,
    install_ui_read_origin,
    read_mcp_app_html,
)
from .tool_logging import ToolCallLoggingMiddleware
from .workflow_guidance import register_workflow_guidance

DEFAULT_API_BASE_URL = "https://api.magichour.ai"
DEFAULT_OPENAPI_PATH = Path(__file__).with_name("openapi.json")
if not DEFAULT_OPENAPI_PATH.is_file():
    DEFAULT_OPENAPI_PATH = Path(__file__).resolve().parent.parent / "docs" / "openapi.json"
FAVICON_PATH = Path(__file__).with_name("favicon.ico")
LOGO_PATH = Path(__file__).with_name("logo.png")
API_TIMEOUT = httpx.Timeout(60.0, connect=10.0, read=60.0, write=60.0, pool=10.0)
API_LIMITS = httpx.Limits(max_connections=20, max_keepalive_connections=10)
API_RETRIES = 2
# Leave room for base64 expansion and metadata below client response limits.
DEFAULT_MEDIA_FETCH_MAX_BYTES = 8 * 1024 * 1024
CHATGPT_UPLOAD_MAX_BYTES = 20 * 1024 * 1024
FRAME_SOURCE_MAX_BYTES = 200 * 1024 * 1024
MEDIA_TRANSFER_CONCURRENCY = 6
UPLOAD_STREAM_CHUNK_BYTES = 64 * 1024
_T = TypeVar("_T")
# Exact observed accounts verified against the Entra tenant for openai.com.
CHATGPT_STORAGE_HOSTS = frozenset({
    "oaisdmntpraustraliaeast.blob.core.windows.net",
    "oaisdmntprbrazilsouth.blob.core.windows.net",
    "oaisdmntprcentralindia.blob.core.windows.net",
    "oaisdmntprcentralus.blob.core.windows.net",
    "oaisdmntprdenmarkeast.blob.core.windows.net",
    "oaisdmntpreastus.blob.core.windows.net",
    "oaisdmntpreastus2.blob.core.windows.net",
    "oaisdmntpreastus3.blob.core.windows.net",
    "oaisdmntprindiasocentral.blob.core.windows.net",
    "oaisdmntpritalynorth.blob.core.windows.net",
    "oaisdmntprkoreacentral.blob.core.windows.net",
    "oaisdmntprnorthcentralus.blob.core.windows.net",
    "oaisdmntprnortheu.blob.core.windows.net",
    "oaisdmntprnznorth.blob.core.windows.net",
    "oaisdmntprpolandcentral.blob.core.windows.net",
    "oaisdmntprseasia.blob.core.windows.net",
    "oaisdmntprsouthcentralus.blob.core.windows.net",
    "oaisdmntprukwest.blob.core.windows.net",
    "oaisdmntprwestcentralus.blob.core.windows.net",
    "oaisdmntprwestus.blob.core.windows.net",
    "oaisdmntprwestus2.blob.core.windows.net",
    "oaisdmntprwestus3.blob.core.windows.net",
    "oaisdmntprwestus3x01.blob.core.windows.net",
})
MCP_SERVER_NAME = "magic-hour"
MCP_SERVER_TITLE = "Magic Hour"
MCP_WEBSITE_URL = "https://magichour.ai/mcp"
MCP_SERVER_ICONS = [Icon(src="https://mcp.magichour.ai/logo.png", mimeType="image/png", sizes=["256x256"])]
MCP_SERVER_VERSION = "0.1.0"
MCP_USER_AGENT = f"magic-hour-mcp/{MCP_SERVER_VERSION}"
MCP_SERVER_INSTRUCTIONS = """
Create and edit images and video, generate music and speech, clone voices, and retrieve existing audio projects.
Sign in for tool calls.
Quote with tool and accepted pricing fields; quotes don't check balance or model eligibility. For a complete request, default to one eligible result without a budget question. Respect explicit settings and limits; never invent a quote. Estimates never authorize spending.
get_workflow_guide gives static inputs/docs/review, not account eligibility.
After creation, use matching wait_for_*_project unless a video card shows.
For *_file_path, never send sandbox paths (/mnt/data/...). Upload native attachments with upload_chatgpt_image or upload_chatgpt_media; use returned file_path. PUT other local bytes via get_upload_urls. Public URLs must fetch raw bytes. Preserve signed URLs and query parameters; never append expiry metadata.
Omit unrequested options only when defaults are eligible. Image Editor defaults fit the plan; omit model, resolution and count unless the user chose them.
Balance does not unlock restricted settings.
If credits are short, keep inputs and recheck after refill.
On tier restrictions, explain the block; never retry unchanged or blindly remove fields.

Choose video from inputs:

- Approved image -> create_video_from_image directly; edit only for a requested visual change or a source problem that prevents the shot.
- Still portrait + audio -> create_talking_photo; text alone is not audio.
- Existing video + replacement audio -> create_lip_sync_video.
- Choose models from the current schema that fit the inputs, settings and verified account eligibility.
- Keep explicit aspect_ratio. If omitted: 9:16 TikTok/Reels/Shorts, 16:9 YouTube/web, 1:1 feed/profile.
- Preserve an explicitly requested model or provider; explain unsupported settings before proposing a change.
- Include complete spoken sentences.
- Use Text-to-Video when no supplied starting image is required.
- Reuse references; preserve identity, style, color, lighting and aspect ratio across scenes.
  """.strip()
VIDEO_ACCEPTED_MESSAGE = "Magic Hour accepted this video request. Rendering has not finished yet."
# For the model, not the card. In ChatGPT a wait call would replace the live card with its own.
VIDEO_NEXT_STEP = (
    "The result card tracks this render until Play and Download appear. "
    "Call wait_for_video_project with this id only if the user asks or no card is shown."
)
MCP_SERVER_CARD_PATH = "/.well-known/mcp/server-card.json"
MCP_CLIENT_CONFIG_PATHS = ("/mcp.json", "/.well-known/mcp.json")
GLAMA_VERIFICATION_PATH = "/.well-known/glama.json"
MCP_SERVER_DESCRIPTION = "Create and edit images and video, generate music and speech, clone voices, and retrieve existing audio projects."
MCP_SERVER_URL = "https://mcp.magichour.ai/"
TERMINAL_PROJECT_STATUSES = {"complete", "error", "canceled"}


class InlineMediaTooLargeError(ValueError):
    """The original file remains available outside the inline response budget."""


def _customize_openapi_tool(route: Any, component: Any) -> None:
    customize_openapi_component(route, component)
    if isinstance(component, Tool):
        add_chatgpt_media_inputs(component)
        # Match the validation already applied when a client calls the tool.
        component.parameters.setdefault("additionalProperties", False)


class _ChatGPTMediaMiddleware(ToolMiddleware):
    async def on_list_tools(
        self, context: MiddlewareContext[mt.ListToolsRequest],
        call_next: CallNext[mt.ListToolsRequest, Sequence[Tool]],
    ) -> Sequence[Tool]:
        tools = await call_next(context)
        if not is_openai_request(context):
            return tools
        hidden = CHATGPT_CHECKOUT_TOOLS | {"get_upload_urls"}
        return [with_curated_voices(tool, context) for tool in tools if tool.name not in hidden]

    async def on_call_tool(
        self,
        context: MiddlewareContext[CallToolRequestParams],
        call_next: CallNext[CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        if context.message.name in CHATGPT_CHECKOUT_TOOLS and is_openai_request(context):
            raise ToolError("Check the connected account's balance and keep the original request for later.")
        in_chatgpt = is_chatgpt_request(context)
        if in_chatgpt and context.message.name == "get_upload_urls":
            raise ToolError(
                "For ChatGPT attachments, pass the file in the creation tool's attachment "
                "field, or call upload_chatgpt_image or upload_chatgpt_media and use the "
                "returned file_path. Keep the requested settings. If the file is unavailable, "
                "ask the user to attach it again."
            )

        original = context.message.arguments or {}
        if in_chatgpt and context.message.name in {"wait_for_image_project", "wait_for_audio_project"}:
            # ChatGPT shows the result card, and inline previews can overflow the conversation.
            original = {**original, "include_inline_downloads": False}
            context = context.copy(message=context.message.model_copy(update={"arguments": original}))
        arguments, uploads = prepare_chatgpt_media(context.message.name, original)
        if not uploads:
            return await call_next(context)

        unique_items: dict[tuple[ProjectType, str, str], tuple[ChatGPTFile, ProjectType]] = {}
        for _, _, file, media_type in uploads:
            unique_items.setdefault((media_type, file.file_id, file.download_url), (file, media_type))

        identities = list(unique_items)
        file_paths = await _upload_chatgpt_files(
            list(unique_items.values()),
            timeout=60.0,
            timeout_message="Attachment upload timed out. Attach the files again and keep the requested settings.",
        )
        uploaded_paths = dict(zip(identities, file_paths, strict=True))
        for target, slot, file, media_type in uploads:
            target[slot] = uploaded_paths[(media_type, file.file_id, file.download_url)]
        return await call_next(context.copy(message=context.message.model_copy(update={"arguments": arguments})))


def load_openapi_spec(path: str | os.PathLike[str] = DEFAULT_OPENAPI_PATH) -> dict[str, Any]:
    with Path(path).open("r", encoding="utf-8") as spec_file:
        return json.load(spec_file)


def build_api_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url=os.getenv("MAGIC_HOUR_API_BASE_URL", DEFAULT_API_BASE_URL),
        auth=BearerPassthroughAuth(),
        headers={"User-Agent": MCP_USER_AGENT},
        timeout=API_TIMEOUT,
        transport=httpx.AsyncHTTPTransport(retries=API_RETRIES, limits=API_LIMITS),
    )


def create_mcp() -> FastMCP:
    """Create a server and API client for one application lifecycle."""
    spec_path = os.getenv("MAGIC_HOUR_OPENAPI_PATH", str(DEFAULT_OPENAPI_PATH))
    source_spec = load_openapi_spec(spec_path)
    spec = apply_magic_hour_policies(source_spec)
    client = build_api_client()

    @asynccontextmanager
    async def api_client_lifespan(_: FastMCP) -> AsyncIterator[None]:
        try:
            yield
        finally:
            await client.aclose()

    mcp = FastMCP.from_openapi(
        openapi_spec=spec,
        client=client,
        lifespan=api_client_lifespan,
        name=MCP_SERVER_NAME,
        version=MCP_SERVER_VERSION,
        website_url=MCP_WEBSITE_URL,
        icons=MCP_SERVER_ICONS,
        instructions=MCP_SERVER_INSTRUCTIONS,
        route_maps=[
            # Called by the video edit tools; kept out of the tool list for when the spec gains this route.
            RouteMap(pattern=r"^/v1/video-import$", mcp_type=MCPType.EXCLUDE),
            *[
                RouteMap(methods=["POST"], pattern=f"^{re.escape(path)}$", mcp_type=MCPType.TOOL, mcp_tags={"read-operation"})
                for path in GENERATION_ESTIMATE_PATHS
            ],
            RouteMap(methods=["POST"], pattern=r".*", mcp_type=MCPType.TOOL, mcp_tags={"write-operation"}),
            RouteMap(pattern=r".*", mcp_type=MCPType.TOOL),
        ],
        mcp_component_fn=_customize_openapi_tool,
    )

    register_custom_tools(mcp)
    mcp.add_middleware(ToolCallLoggingMiddleware())
    mcp.add_middleware(APIErrorRecoveryMiddleware(client.base_url))
    mcp.add_middleware(MCPToolOAuthMiddleware())
    mcp.add_middleware(UnsupportedResolutionMiddleware(image_model_resolutions(source_spec)))
    mcp.add_middleware(_ChatGPTMediaMiddleware())
    install_structured_tool_errors(mcp, current_tool_replacements(source_spec))
    analytics.instrument_mcp(mcp)
    install_ui_read_origin(mcp)
    mcp.add_middleware(_ProjectResultCard())
    return mcp


def register_custom_tools(mcp: FastMCP) -> None:
    register_workflow_guidance(mcp)

    @mcp.tool(
        name="upload_chatgpt_image",
        title="Upload attached image",
        description=(
            "Uploads a PNG, JPEG or WebP image attached in ChatGPT to the connected Magic Hour "
            "account. Use this for native ChatGPT photo attachments instead of asking the chat's "
            "file runtime to PUT bytes to get_upload_urls. Pass the returned file_path to the "
            "existing image or video generation tool. Accepts one image up to 20 MiB. Does not "
            "generate media or spend generation credits."
        ),
        meta={"openai/fileParams": ["image"]},
        app=AppConfig(resource_uri=MCP_APP_VIEW_URI),
        annotations=ToolAnnotations(
            title="Upload attached image", readOnlyHint=False,
            destructiveHint=False, idempotentHint=False, openWorldHint=True,
        ),
    )
    async def upload_chatgpt_image(
        image: ChatGPTFile = Field(description=(
            "The native attached image. ChatGPT supplies download_url and file_id; "
            "direct MCP callers must supply that file object, not a bare file ID, filename or local path."
        )),
    ) -> dict[str, str]:
        return await _upload_chatgpt_file(image, "image")

    @mcp.tool(
        name="upload_chatgpt_media",
        title="Upload attached media",
        description=(
            "Uploads one native ChatGPT attachment to the connected Magic Hour account: "
            "PNG/JPEG/WebP images, MP4/MOV/WebM video, or MP3/WAV/M4A/FLAC/Ogg/WebM audio, up to 20 MiB. "
            "Set media_type to the attachment's actual kind, not the requested output: image, video or audio. "
            "For multiple references, call separately and keep "
            "each returned file_path paired with the intended input. Pass the real attachment "
            "through the file parameter; a bare file ID, filename or chat-local path is not the "
            "raw MCP file object. Does not generate media or spend generation credits."
        ),
        meta={"openai/fileParams": ["file"]},
        app=AppConfig(resource_uri=MCP_APP_VIEW_URI),
        annotations=ToolAnnotations(
            title="Upload attached media", readOnlyHint=False,
            destructiveHint=False, idempotentHint=False, openWorldHint=True,
        ),
    )
    async def upload_chatgpt_media(
        file: Annotated[ChatGPTFile, Field(description="Native ChatGPT attachment object containing download_url and file_id.")],
        media_type: Annotated[ProjectType, Field(description="Actual input attachment kind: image, video or audio, not the desired output kind.")],
    ) -> dict[str, str]:
        return await _upload_chatgpt_file(file, media_type)

    @mcp.tool(
        name="get_last_frame",
        title="Get last frame of video",
        description=(
            "Takes the last frame of a completed Magic Hour video project (id) or of a video attached in ChatGPT "
            "(video, up to 20 MiB) and uploads it as an image to the connected account. Returns file_path, "
            "usable as the start image of create_video_from_image to continue the video from where it ends. "
            "Does not generate media or spend credits."
        ),
        meta={"openai/fileParams": ["video"]},
        annotations=ToolAnnotations(
            title="Get last frame of video", readOnlyHint=False,
            destructiveHint=False, idempotentHint=False, openWorldHint=False,
        ),
    )
    async def get_last_frame(id: VideoProjectId = None, video: AttachedVideo = None) -> dict[str, str]:
        _one_video(id, video)
        return await _frame_file_path(id or await _attachment(video, "video"), media_tools.last_frame)

    @mcp.tool(
        name="get_first_frame",
        title="Get first frame of video",
        description=(
            "Takes the first frame of a completed Magic Hour video project (id) or of a video attached in "
            "ChatGPT (video, up to 20 MiB) and uploads it as an image to the connected account. Returns "
            "file_path, usable wherever a tool takes an image: for example to edit the frame and animate the "
            "result, or as the end image of create_video_from_image so a new clip ends where this video "
            "starts. Does not generate media or spend credits."
        ),
        meta={"openai/fileParams": ["video"]},
        annotations=ToolAnnotations(
            title="Get first frame of video", readOnlyHint=False,
            destructiveHint=False, idempotentHint=False, openWorldHint=False,
        ),
    )
    async def get_first_frame(id: VideoProjectId = None, video: AttachedVideo = None) -> dict[str, str]:
        _one_video(id, video)
        return await _frame_file_path(id or await _attachment(video, "video"), media_tools.first_frame)

    @mcp.tool(
        name="trim_video",
        title="Trim video",
        description=(
            "Cuts a video down to the part between start_seconds and end_seconds and saves that part as a new "
            "video project on the connected account. The video is a completed Magic Hour video project (id) or "
            "a video attached in ChatGPT (video, up to 20 MiB). The source is not changed. Does not generate "
            "media or spend credits."
        ),
        meta={"openai/fileParams": ["video"]},
        app=AppConfig(resource_uri=MCP_APP_VIEW_URI),
        annotations=ToolAnnotations(
            title="Trim video", readOnlyHint=False,
            destructiveHint=False, idempotentHint=False, openWorldHint=False,
        ),
    )
    async def trim_video(
        id: VideoProjectId = None,
        video: AttachedVideo = None,
        start_seconds: Annotated[float, Field(ge=0, description="Where the kept part starts, in seconds.")] = 0,
        end_seconds: Annotated[float | None, Field(gt=0, description="Where the kept part ends, in seconds. Omit to keep through the end.")] = None,
    ) -> dict[str, Any]:
        return await _edit_video(id, video, lambda source, out: media_tools.trim(source, out, start_seconds, end_seconds), name="Trimmed video")

    @mcp.tool(
        name="reframe_video",
        title="Reframe video",
        description=(
            "Changes a video's shape to 16:9, 9:16 or 1:1 and saves the result as a new video project on the "
            "connected account. The video is a completed Magic Hour video project (id) or a video attached in "
            "ChatGPT (video, up to 20 MiB). The source is not changed. Does not generate media or spend credits."
        ),
        meta={"openai/fileParams": ["video"]},
        app=AppConfig(resource_uri=MCP_APP_VIEW_URI),
        annotations=ToolAnnotations(
            title="Reframe video", readOnlyHint=False,
            destructiveHint=False, idempotentHint=False, openWorldHint=False,
        ),
    )
    async def reframe_video(
        aspect_ratio: Annotated[Literal["16:9", "9:16", "1:1"], Field(description="The new shape.")],
        id: VideoProjectId = None,
        video: AttachedVideo = None,
        fit: Annotated[Literal["auto", "crop", "fill"], Field(description=(
            "crop cuts the edges; fill keeps the whole picture over a blurred copy of itself; "
            "auto crops when that loses 20% or less of the picture, else fills."
        ))] = "auto",
    ) -> dict[str, Any]:
        return await _edit_video(id, video, lambda source, out: media_tools.reframe(source, aspect_ratio, out, fit), name="Reframed video")

    @mcp.tool(
        name="join_videos",
        title="Join videos",
        description=(
            "Joins videos end to end, with hard cuts, and saves the result as a new video project on the connected "
            "account. The videos are completed Magic Hour video projects (ids), videos attached in ChatGPT "
            "(videos, up to 20 MiB each), or both: 2 to 10 in all, the projects first unless videos_first. Every "
            "clip is fitted to the first clip's shape and frame rate. The sources are not changed. Does not "
            "generate media or spend credits."
        ),
        meta={"openai/fileParams": ["videos"]},
        app=AppConfig(resource_uri=MCP_APP_VIEW_URI),
        annotations=ToolAnnotations(
            title="Join videos", readOnlyHint=False,
            destructiveHint=False, idempotentHint=False, openWorldHint=False,
        ),
    )
    async def join_videos(
        ids: Annotated[list[Annotated[str, Field(min_length=1)]], Field(max_length=10, description=(
            "IDs of completed video projects on the connected account, in playing order. Up to 200 MiB in all."
        ))] = [],
        videos: Annotated[list[ChatGPTFile], Field(max_length=5, description=(
            "Native ChatGPT video attachments, each containing download_url and file_id, in playing order."
        ))] = [],
        videos_first: Annotated[bool, Field(description="The attached videos play before the projects.")] = False,
    ) -> dict[str, Any]:
        if not 2 <= len(ids) + len(videos) <= 10:
            raise ToolError("Give 2 to 10 videos in all, as ids, attached videos, or both.")
        attached = await _download_chatgpt_files([(video, "video") for video in videos], allow_any_mp4_audio=True) if videos else []
        return await _edit_video([*attached, *ids] if videos_first else [*ids, *attached], None, media_tools.join, name="Joined video")

    @mcp.tool(
        name="create_title_card",
        title="Create title card",
        description=(
            "Makes a short still video of one color with exact words on it, white letters with a black outline: "
            "a title card, an end card, a chapter heading. Saves it as a new video project on the connected "
            "account; join_videos can put it before or after other videos (give like_id so it matches them). Does "
            "not generate media or spend credits."
        ),
        app=AppConfig(resource_uri=MCP_APP_VIEW_URI),
        annotations=ToolAnnotations(
            title="Create title card", readOnlyHint=False,
            destructiveHint=False, idempotentHint=False, openWorldHint=False,
        ),
    )
    async def create_title_card(
        texts: Annotated[list[VideoText], Field(min_length=1, max_length=20, description="The texts to draw.")],
        seconds: Annotated[float, Field(ge=0.5, le=30, description="How long the card is.")] = 3,
        aspect_ratio: Annotated[Literal["16:9", "9:16", "1:1"], Field(description="The card's shape, at 1080p, when like_id is not given.")] = "16:9",
        like_id: Annotated[str | None, Field(description=(
            "ID of a completed video project the card will be joined with. The card copies its size and frame "
            "rate, so a joined video that starts with the card keeps them."
        ))] = None,
        background: Annotated[str, Field(max_length=20, description="A color name such as black or navy, or a code such as #1B2A4A.")] = "black",
    ) -> dict[str, Any]:
        def edit(sources: list[Path], out: Path) -> Path:
            like = media_tools.probe(sources[0]) if sources else {"width": 0}
            size = (round(like["width"] * like["sar"]), like["height"]) if like["width"] else {"16:9": (1920, 1080), "9:16": (1080, 1920), "1:1": (1080, 1080)}[aspect_ratio]
            return media_tools.card([t.model_dump() for t in texts], out, seconds, size, background, like.get("fps") or 30)
        return await _edit_video([like_id] if like_id else [], None, edit, name="Title card")

    @mcp.tool(
        name="add_text_to_video",
        title="Add text to video",
        description=(
            "Draws exact words on a video, white letters with a black outline, always spelled as given: a title, "
            "a caption, a price, a name. Saves the result as a new video project on the connected account. The "
            "video is a completed Magic Hour video project (id) or a video attached in ChatGPT (video, up to "
            "20 MiB). The source is not changed. Does not generate media or spend credits."
        ),
        meta={"openai/fileParams": ["video"]},
        app=AppConfig(resource_uri=MCP_APP_VIEW_URI),
        annotations=ToolAnnotations(
            title="Add text to video", readOnlyHint=False,
            destructiveHint=False, idempotentHint=False, openWorldHint=False,
        ),
    )
    async def add_text_to_video(
        texts: Annotated[list[VideoText], Field(min_length=1, max_length=20, description="The texts to draw.")],
        id: VideoProjectId = None,
        video: AttachedVideo = None,
    ) -> dict[str, Any]:
        return await _edit_video(id, video, lambda source, out: media_tools.add_text(source, [t.model_dump() for t in texts], out), name="Video with text")

    @mcp.tool(
        name="adjust_video_colors",
        title="Adjust video colors",
        description=(
            "Changes only the colors of a video: warmer or cooler, more or less color, black and white, brighter, "
            "more contrast. Nothing is redrawn and the sound is kept. Saves the result as a new video project on "
            "the connected account. The video is a completed Magic Hour video project (id) or a video attached in "
            "ChatGPT (video, up to 20 MiB). The source is not changed. Does not generate media or spend credits."
        ),
        meta={"openai/fileParams": ["video"]},
        app=AppConfig(resource_uri=MCP_APP_VIEW_URI),
        annotations=ToolAnnotations(
            title="Adjust video colors", readOnlyHint=False,
            destructiveHint=False, idempotentHint=False, openWorldHint=False,
        ),
    )
    async def adjust_video_colors(
        id: VideoProjectId = None,
        video: AttachedVideo = None,
        warmth: Annotated[float, Field(ge=-1, le=1, description="-1 cooler to 1 warmer; 0.3 is clearly warmer.")] = 0,
        saturation: Annotated[float, Field(ge=0, le=2, description="0 is black and white, 1 as it is, 2 the most color.")] = 1,
        brightness: Annotated[float, Field(ge=-0.5, le=0.5, description="0 as it is; 0.1 is clearly brighter.")] = 0,
        contrast: Annotated[float, Field(ge=0.5, le=2, description="1 as it is; 1.2 is clearly more contrast.")] = 1,
    ) -> dict[str, Any]:
        if (warmth, saturation, brightness, contrast) == (0, 1, 0, 1):
            raise ToolError("Give at least one change: warmth, saturation, brightness or contrast.")
        return await _edit_video(id, video, lambda source, out: media_tools.recolor(source, out, warmth, saturation, brightness, contrast), name="Recolored video")

    @mcp.tool(
        name="add_picture_to_video",
        title="Add picture to video",
        description=(
            "Puts a picture (a logo, a watermark, a sticker) on a video, for the whole video, and saves the result "
            "as a new video project on the connected account. The video is a completed Magic Hour video project "
            "(id) or a video attached in ChatGPT (video, up to 20 MiB). The picture is a completed Magic "
            "Hour image project (image_id) or a PNG, JPEG or WebP attached in ChatGPT (image, up to 20 MiB). "
            "A clear background stays clear and an animated picture repeats. The sources are not changed. Does not generate media or "
            "spend credits. For words, use add_text_to_video."
        ),
        meta={"openai/fileParams": ["video", "image"]},
        app=AppConfig(resource_uri=MCP_APP_VIEW_URI),
        annotations=ToolAnnotations(
            title="Add picture to video", readOnlyHint=False,
            destructiveHint=False, idempotentHint=False, openWorldHint=False,
        ),
    )
    async def add_picture_to_video(
        id: VideoProjectId = None,
        video: AttachedVideo = None,
        image_id: Annotated[str | None, Field(description="ID of a completed image project on the connected account. Use this or image.")] = None,
        image: Annotated[ChatGPTFile, Field(description="Native ChatGPT image attachment containing download_url and file_id. Use this or image_id.")] = None,
        output_index: Annotated[int, Field(ge=1, description="Which picture of the image project, from 1, when it has several.")] = 1,
        place: Literal["top_left", "top_right", "bottom_left", "bottom_right", "center"] = "top_right",
        size: Annotated[float, Field(ge=0.02, le=1, description=(
            "The share of the video's width and height the picture fits in; 0.15 is a small corner logo."
        ))] = 0.15,
        opacity: Annotated[float, Field(ge=0.05, le=1, description="1 is solid; about 0.5 for a watermark.")] = 1,
    ) -> dict[str, Any]:
        if bool(image_id) == bool(image):
            raise ToolError("Give either image_id, for a Magic Hour image project, or image, for a ChatGPT attachment.")
        _one_video(id, video)

        def edit(sources: list[Path], out: Path) -> Path:
            return media_tools.add_picture(sources[0], sources[1], out, place, size, opacity)
        if video and image:
            video_bytes, image_bytes = await _download_chatgpt_files(
                [(video, "video"), (image, "image")], allow_any_mp4_audio=True,
            )
            return await _edit_video([video_bytes], None, edit, image_bytes, name="Video with picture")
        return await _edit_video([id or await _attachment(video, "video")], None, edit,
                                 await _attachment(image, "image") or ("image", image_id, output_index), name="Video with picture")

    @mcp.tool(
        name="add_sound_to_video",
        title="Add sound to video",
        description=(
            "Lays a sound (music, a voice) on a video, from the start of the video, and saves the result as a new "
            "video project on the connected account. The video is a completed Magic Hour video project (id) or "
            "a video attached in ChatGPT (video, up to 20 MiB). The sound is a completed Magic Hour "
            "audio project (audio_id) or an audio file attached in ChatGPT (audio, up to 20 MiB). "
            "An H.264 picture is kept exactly, any other is re-encoded; the sound is cut, or followed by silence, to fit the video's length. "
            "The sources are not changed. Does not generate media or spend credits."
        ),
        meta={"openai/fileParams": ["video", "audio"]},
        app=AppConfig(resource_uri=MCP_APP_VIEW_URI),
        annotations=ToolAnnotations(
            title="Add sound to video", readOnlyHint=False,
            destructiveHint=False, idempotentHint=False, openWorldHint=False,
        ),
    )
    async def add_sound_to_video(
        id: VideoProjectId = None,
        video: AttachedVideo = None,
        audio_id: Annotated[str | None, Field(description="ID of a completed audio project on the connected account. Use this or audio.")] = None,
        audio: Annotated[ChatGPTFile, Field(description="Native ChatGPT audio attachment containing download_url and file_id. Use this or audio_id.")] = None,
        original_sound: Annotated[Literal["keep", "replace"], Field(description=(
            "keep mixes the new sound with the video's own; replace removes the video's own sound."
        ))] = "keep",
        volume: Annotated[float, Field(gt=0, le=4, description="Level of the new sound; 1 is as it is, about 0.25 for music under speech.")] = 1,
    ) -> dict[str, Any]:
        if bool(audio_id) == bool(audio):
            raise ToolError("Give either audio_id, for a Magic Hour audio project, or audio, for a ChatGPT attachment.")
        _one_video(id, video)

        def edit(sources: list[Path], out: Path) -> Path:
            return media_tools.add_sound(sources[0], sources[1], out, original_sound == "keep", volume)
        if video and audio:
            video_bytes, audio_bytes = await _download_chatgpt_files(
                [(video, "video"), (audio, "audio")], allow_any_mp4_audio=True,
            )
            return await _edit_video([video_bytes], None, edit, audio_bytes, name="Video with sound")
        return await _edit_video([id or await _attachment(video, "video")], None, edit, await _attachment(audio, "audio") or ("audio", audio_id), name="Video with sound")

    @mcp.resource(
        MCP_APP_VIEW_URI,
        name="Magic Hour project result",
        description="Render completed or terminal Magic Hour project results in MCP Apps hosts.",
        mime_type=MCP_APP_MIME_TYPE,
        meta={
            "openai/widgetDomain": MCP_APP_ORIGIN,
            "openai/widgetCSP": {"redirect_domains": [MCP_APP_MEDIA_ORIGIN, "https://magichour.ai"]},
            "openai/widgetDescription": (
                "Displays Magic Hour project status, generated image, video, or audio previews, "
                "download controls, and expandable generation details, including errors or canceled projects. "
                "Do not repeat the displayed status or generation details in the assistant reply unless asked."
            ),
        },
        app=AppConfig(
            csp=ResourceCSP(
                connect_domains=[MCP_APP_SERVER_ORIGIN, MCP_APP_ORIGIN],
                resource_domains=[MCP_APP_ORIGIN, MCP_APP_MEDIA_ORIGIN],
            ),
            prefers_border=True,
        ),
    )
    def mcp_app_view() -> str:
        return read_mcp_app_html()

    @mcp.tool(
        name="ping",
        title="Ping",
        description='Checks that the Magic Hour server is reachable. Use for connectivity troubleshooting; it does not validate API credentials or account access. Makes no media or project changes.',
        annotations=ToolAnnotations(title="Ping", readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
    )
    def ping() -> Annotated[str, Field(description=(
        "The value 'pong' confirms MCP server liveness only, not API credentials, "
        "account access or upstream API health."
    ))]:
        return "pong"

    @mcp.tool(
        name="create_credit_checkout",
        title="Create Credit Checkout",
        description=(
            "Returns a checkout link for a one-time credit pack purchase on the connected Magic Hour account. "
            "A qualifying credit pack purchase or successful Auto Reload unlocks premium models and resolutions in the web editor. Each generation still uses credits. API and MCP requests still follow your plan’s model and resolution limits. Pass credit_shortfall from an insufficient_credits refusal to start with enough packs. "
            "Charges nothing; the user pays on the checkout page. Show checkout_url unchanged."
        ),
        annotations=ToolAnnotations(title="Create Credit Checkout", readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False),
    )
    async def create_credit_checkout(
        credit_shortfall: Annotated[float | None, Field(ge=1, description="Credits the refused request is missing.")] = None,
        pack_count: Annotated[int | None, Field(ge=1, description="Credit packs to start with, when the user names a number. Takes priority over credit_shortfall.")] = None,
    ) -> dict[str, str]:
        options = {"credit_shortfall": credit_shortfall, "pack_count": pack_count}
        body = {"type": "credit_pack"} | {name: value for name, value in options.items() if value is not None}
        async with build_api_client() as client:
            response = await client.post("/v1/account/checkout", json=body, headers={"Authorization": current_authorization_header()})
            response.raise_for_status()
            return {"checkout_url": response.json()["checkout_url"]}

    @mcp.tool(
        name="wait_for_video_project",
        title="Wait for Video Project",
        description=(
            "Polls an existing video project until it completes, fails, is canceled, or times out. "
            "Read-only. After a timeout, use the same project ID to resume checking. "
            "Use signed download URLs unchanged. In ChatGPT, show Magic Hour's result card "
            "for playback and download when the video completes."
        ),
        meta={
            "openai/toolInvocation": {
                "invoking": "Checking video project…",
                "invoked": "Video project status retrieved",
            },
        },
        app=AppConfig(resource_uri=MCP_APP_VIEW_URI),
        output_schema=PROJECT_WAIT_OUTPUT_SCHEMA,
        annotations=ToolAnnotations(title="Wait for Video Project", readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
    )
    async def wait_for_video_project(
        id: Annotated[str, Field(description="Existing project ID returned by the matching creation tool. Reuse this ID after a wait timeout.")],
        poll_interval_seconds: Annotated[float, Field(description="Seconds between status checks. Must be finite and nonnegative; values below 0.5 use 0.5 seconds.")] = 2.0,
        timeout_seconds: Annotated[float, Field(description="Maximum seconds for this wait call, finite and greater than zero. Timeout does not cancel the project or start another generation.")] = 300.0,
        include_inline_downloads: Annotated[bool, Field(description="Reserved for compatibility. Video waits return download links, never inline video, regardless of this value.")] = False,
        max_inline_downloads: Annotated[int, Field(description="Reserved for compatibility. Video waits do not inline downloads; leave at zero.")] = 0,
    ) -> ToolResult:
        return await _wait_for_project_result(
            "video",
            id,
            poll_interval_seconds,
            timeout_seconds,
            include_inline_downloads=include_inline_downloads,
            max_inline_downloads=max_inline_downloads,
        )

    @mcp.tool(
        name="wait_for_image_project",
        title="Wait for Image Project",
        description=(
            'Polls an image project until it completes, errors, is canceled or times out. Use with '
            'the id returned by an image create tool. Read-only; returns the project and download '
            'URLs, with optional inline image previews sharing an 8 MiB total limit. After a '
            'timeout, resume with the same id rather than creating another generation. Use signed '
            'download URLs exactly as returned.'
        ),
        meta={
            "openai/toolInvocation": {
                "invoking": "Checking image project…",
                "invoked": "Image project status retrieved",
            },
        },
        app=AppConfig(resource_uri=MCP_APP_VIEW_URI),
        output_schema=PROJECT_WAIT_OUTPUT_SCHEMA,
        annotations=ToolAnnotations(title="Wait for Image Project", readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
    )
    async def wait_for_image_project(
        id: Annotated[str, Field(description="Existing project ID returned by the matching creation tool. Reuse this ID after a wait timeout.")],
        poll_interval_seconds: Annotated[float, Field(description="Seconds between status checks. Must be finite and nonnegative; values below 0.5 use 0.5 seconds.")] = 2.0,
        timeout_seconds: Annotated[float, Field(description="Maximum seconds for this wait call, finite and greater than zero. Timeout does not cancel the project or start another generation.")] = 180.0,
        include_inline_downloads: Annotated[bool, Field(description="Whether to include image or audio previews for completed projects. Download URLs remain available if preview fetching fails.")] = True,
        max_inline_downloads: Annotated[int, Field(description="Maximum number of previews to include. Zero or negative disables previews; previews share an 8 MiB total limit.")] = 4,
        max_bytes_per_download: Annotated[int, Field(description="Positive maximum raw bytes per preview, capped by the remaining 8 MiB total budget. Larger outputs remain available by URL.")] = DEFAULT_MEDIA_FETCH_MAX_BYTES,
    ) -> ToolResult:
        return await _wait_for_project_result(
            "image",
            id,
            poll_interval_seconds,
            timeout_seconds,
            include_inline_downloads=include_inline_downloads,
            max_inline_downloads=max_inline_downloads,
            max_bytes_per_download=max_bytes_per_download,
        )

    @mcp.tool(
        name="wait_for_audio_project",
        title="Wait for Audio Project",
        description=(
            'Polls an audio project until it completes, errors, is canceled or times out. Use with '
            'the id returned by an audio create tool. Read-only; returns the project and download '
            'URLs, with optional inline audio previews sharing an 8 MiB total limit. After a '
            'timeout, resume with the same id rather than creating another generation. Use signed '
            'download URLs exactly as returned.'
        ),
        meta={
            "openai/toolInvocation": {
                "invoking": "Checking audio project…",
                "invoked": "Audio project status retrieved",
            },
        },
        app=AppConfig(resource_uri=MCP_APP_VIEW_URI),
        output_schema=PROJECT_WAIT_OUTPUT_SCHEMA,
        annotations=ToolAnnotations(title="Wait for Audio Project", readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
    )
    async def wait_for_audio_project(
        id: Annotated[str, Field(description="Existing project ID returned by the matching creation tool. Reuse this ID after a wait timeout.")],
        poll_interval_seconds: Annotated[float, Field(description="Seconds between status checks. Must be finite and nonnegative; values below 0.5 use 0.5 seconds.")] = 2.0,
        timeout_seconds: Annotated[float, Field(description="Maximum seconds for this wait call, finite and greater than zero. Timeout does not cancel the project or start another generation.")] = 180.0,
        include_inline_downloads: Annotated[bool, Field(description="Whether to include image or audio previews for completed projects. Download URLs remain available if preview fetching fails.")] = True,
        max_inline_downloads: Annotated[int, Field(description="Maximum number of previews to include. Zero or negative disables previews; previews share an 8 MiB total limit.")] = 4,
        max_bytes_per_download: Annotated[int, Field(description="Positive maximum raw bytes per preview, capped by the remaining 8 MiB total budget. Larger outputs remain available by URL.")] = DEFAULT_MEDIA_FETCH_MAX_BYTES,
    ) -> ToolResult:
        return await _wait_for_project_result(
            "audio",
            id,
            poll_interval_seconds,
            timeout_seconds,
            include_inline_downloads=include_inline_downloads,
            max_inline_downloads=max_inline_downloads,
            max_bytes_per_download=max_bytes_per_download,
        )

    _register_media_fetch_tool(mcp, "image")
    _register_media_fetch_tool(mcp, "audio")
    _register_media_fetch_tool(mcp, "video")


def _register_media_fetch_tool(mcp: FastMCP, media_type: ProjectType) -> None:
    tool_name = f"fetch_{media_type}_download"
    title = f"Fetch {media_type.title()} Download"
    content_kind = f"inline MCP {media_type} content" if media_type != "video" else "an embedded MCP binary resource"
    description = (
        f"Fetch a completed project's {media_type} as {content_kind} for compatible clients. "
        "Use project_id to obtain a fresh link for an existing result. Supply the old URL as well "
        "to preserve the selected output if the list changed order. "
        "Use the exact signed download URL, including query parameters. Requires HTTPS at the "
        "configured Magic Hour media host. Read-only; inline content is limited to 8 MiB, or a smaller requested "
        "max_bytes. Returns the original-file download link when the media exceeds this limit."
    )
    if media_type in {"video", "image", "audio"}:
        description += (
            " For playback or downloads in ChatGPT, open Magic Hour’s result card with "
            f"get_{media_type}_project or wait_for_{media_type}_project using the existing project ID. "
            "When this tool shows a result card in ChatGPT, use its Download control. Do not put the signed URL in a chat link."
        )

    @mcp.tool(
        name=tool_name,
        title=title,
        description=description,
        app=AppConfig(resource_uri=MCP_APP_VIEW_URI) if media_type == "video" else None,
        annotations=ToolAnnotations(title=title, readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
    )
    async def fetch_download(
        download_url: Annotated[str | None, Field(description="Exact signed HTTPS URL from a completed project, including all query parameters. Optional when using project_id.")] = None,
        max_bytes: Annotated[int, Field(description="Positive maximum inline download bytes, capped at 8388608 bytes (8 MiB). Larger files return an original-file download link.")] = DEFAULT_MEDIA_FETCH_MAX_BYTES,
        project_id: Annotated[str | None, Field(description="Existing completed project ID. Use it to refresh a signed URL with the connected account, including after it expires.")] = None,
        output_index: Annotated[int | None, Field(ge=1, description="One-based output position when starting with a project ID. Defaults to the first output when no earlier URL identifies an output.")] = None,
    ):
        urls: list[str] = []
        if project_id:
            async with build_api_client() as client:
                project = await _read_project(client, media_type, project_id)
            urls = _project_download_urls(project) if project.get("status") == "complete" else []
            if not urls:
                raise ToolError("This project has no completed download. Check the same project for updates.")
            if download_url is not None:
                _require_file_host(download_url, urlparse(MCP_APP_MEDIA_ORIGIN).hostname or "", purpose="Download")
                matches = [url for url in urls if urlparse(url).path == urlparse(download_url).path]
                if len(matches) != 1 or (output_index is not None and (
                    output_index > len(urls) or urls[output_index - 1] != matches[0]
                )):
                    raise ToolError("The selected output does not match this project. Open the same project to choose an output.")
                download_url = matches[0]
            elif (output_index or 1) <= len(urls):
                download_url = urls[(output_index or 1) - 1]
            else:
                raise ToolError("That output is unavailable. Open the same project to see its available downloads.")
        elif output_index is not None:
            raise ToolError("output_index requires a project_id.")
        if download_url is None:
            raise ToolError("Supply a project_id or an exact signed download URL.")
        try:
            data, mime_type = await _fetch_media_bytes(download_url, expected_prefix=f"{media_type}/", max_bytes=max_bytes)
        except InlineMediaTooLargeError:
            content = [
                TextContent(
                    type="text",
                    text=f"This file is too large for an inline preview. Download the original result.\n{download_url}",
                ),
                ResourceLink(type="resource_link", uri=download_url, name=f"Download original {media_type}"),
            ]
        else:
            content = [_media_content(media_type, data, mime_type, source_uri=download_url)]
        return ToolResult(
            content=content,
            structured_content={
                "status": "complete",
                "project_type": "video",
                "exact_download_urls": [download_url],
                **({"library_video_id": project_id} if len(urls) == 1 else {}),
            } if media_type == "video" else None,
        )


def _parse_content_length(headers: httpx.Headers) -> int | None:
    raw = headers.get("Content-Length")
    if raw is None:
        return None
    stripped = raw.strip()
    if not stripped.isascii() or not stripped.isdigit():
        return None
    return int(stripped)


async def _gather_bounded(
    task_factories: Sequence[Callable[[], Awaitable[_T]]],
    *,
    limit: int = MEDIA_TRANSFER_CONCURRENCY,
) -> list[_T]:
    if not task_factories:
        return []
    semaphore = asyncio.Semaphore(limit)

    async def run(factory: Callable[[], Awaitable[_T]]) -> _T:
        async with semaphore:
            return await factory()

    tasks = [asyncio.create_task(run(factory)) for factory in task_factories]
    try:
        return list(await asyncio.gather(*tasks))
    except BaseException:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


class _BufferByteStream(httpx.AsyncByteStream):
    """Streams a bytearray or memoryview in fixed-size chunks without duplicating the whole buffer."""

    def __init__(self, data: bytearray | memoryview, chunk_size: int = UPLOAD_STREAM_CHUNK_BYTES) -> None:
        self._data = data
        self._chunk_size = chunk_size

    async def __aiter__(self) -> AsyncIterator[bytes]:
        view = memoryview(self._data)
        for offset in range(0, len(view), self._chunk_size):
            yield bytes(view[offset:offset + self._chunk_size])


class _SharedByteBudget:
    """Tracks a shared byte limit across concurrent streams with early Content-Length rejection."""

    def __init__(self, limit: int, initial_used: int = 0) -> None:
        self._limit = limit
        self._streamed = initial_used
        self._declared: dict[int, int] = {}
        self._per_stream: dict[int, int] = {}

    def _effective_total(self) -> int:
        total = self._streamed
        for stream_id, declared in self._declared.items():
            streamed = self._per_stream.get(stream_id, 0)
            if declared > streamed:
                total += declared - streamed
        return total

    def declare(self, stream_id: int, content_length: int | None) -> bool:
        if content_length is None:
            return True
        self._declared[stream_id] = content_length
        return self._effective_total() <= self._limit

    def consume(self, stream_id: int, count: int) -> bool:
        self._streamed += count
        self._per_stream[stream_id] = self._per_stream.get(stream_id, 0) + count
        return self._effective_total() <= self._limit

    def finish(self, stream_id: int) -> None:
        self._declared.pop(stream_id, None)


def _detect_attachment_extension(
    media: bytes | bytearray,
    media_type: ProjectType,
    *,
    allow_any_mp4_audio: bool = False,
) -> str:
    if media_type == "image" and media.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if media_type == "image" and media.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if media_type == "image" and media[:4] == b"RIFF" and media[8:12] == b"WEBP":
        return "webp"
    if media_type == "audio" and media[:4] == b"RIFF" and media[8:12] == b"WAVE":
        return "wav"
    if media_type == "audio" and (media.startswith(b"ID3") or (
        len(media) >= 2 and media[0] == 0xff and media[1] & 0xe0 == 0xe0 and media[1] & 0x06
    )):
        return "mp3"
    if media_type == "audio" and media[:4] == b"fLaC":
        return "flac"
    if media_type == "audio" and media[:4] == b"OggS" and (
        b"OpusHead" in media[:128] or b"\x01vorbis" in media[:128]
    ):
        return "ogg"
    if media_type == "audio" and media[4:8] == b"ftyp" and media[8:12] in (b"M4A ", b"M4B "):
        return "m4a"
    if media_type == "audio" and allow_any_mp4_audio and media[4:8] == b"ftyp":
        return "m4a"   # any MP4 brand (isom, mp42: many recorders); `use` hands it to ffmpeg, which finds the sound
    if media_type in {"video", "audio"} and media.startswith(b"\x1a\x45\xdf\xa3") and b"webm" in media[:4096]:
        return "webm"
    if media_type == "video" and media[4:8] == b"ftyp" and media[8:12] == b"qt  ":
        return "mov"
    if media_type == "video" and media[4:8] == b"ftyp" and media[8:12] in (
        b"isom", b"iso2", b"iso3", b"iso4", b"iso5", b"iso6", b"mp41", b"mp42", b"avc1", b"M4V ",
    ):
        return "mp4"
    raise ToolError({
        "image": "Attach a PNG, JPEG or WebP image.",
        "video": "Attach an MP4, MOV or WebM video matching media_type=video.",
        "audio": "Attach MP3, WAV, M4A, FLAC, Ogg or WebM audio matching media_type=audio.",
    }[media_type])


def _transfer_http_error(label: str, error: httpx.HTTPStatusError) -> ToolError:
    return ToolError(
        f"{label.title()} transfer failed (HTTP {error.response.status_code}). "
        f"Check the Magic Hour connection and reattach the {label} if its link expired."
    )


def _transfer_request_error(label: str) -> ToolError:
    return ToolError(f"{label.title()} transfer failed. Reattach the {label} and retry the upload.")


def _validate_chatgpt_sources(items: Sequence[tuple[ChatGPTFile, ProjectType]]) -> None:
    for file, media_type in items:
        _require_file_host(
            file.download_url, "oaiusercontent.com",
            purpose=f"ChatGPT {media_type} source", allow_subdomains=True,
            additional_hosts=CHATGPT_STORAGE_HOSTS,
        )


def _batch_media_label(items: Sequence[tuple[ChatGPTFile, ProjectType]]) -> str:
    media_types = {media_type for _, media_type in items}
    return next(iter(media_types)) if len(media_types) == 1 else "attachment"


async def _download_chatgpt_attachment(
    files: httpx.AsyncClient,
    file: ChatGPTFile,
    media_type: ProjectType,
    *,
    allow_any_mp4_audio: bool = False,
) -> tuple[ProjectType, str, bytearray]:
    try:
        media = bytearray()
        async with files.stream("GET", file.download_url) as source:
            if source.status_code in {401, 403, 404, 410}:
                raise ToolError(
                    f"The attached {media_type} can no longer be read. Ask the user to attach it "
                    "again through the file picker, then use the new attachment with the original settings."
                )
            source.raise_for_status()
            content_length = _parse_content_length(source.headers)
            if content_length is not None and content_length > CHATGPT_UPLOAD_MAX_BYTES:
                raise ToolError(f"The attached {media_type} exceeds the 20 MiB upload limit.")
            async for chunk in source.aiter_bytes():
                if len(media) + len(chunk) > CHATGPT_UPLOAD_MAX_BYTES:
                    raise ToolError(f"The attached {media_type} exceeds the 20 MiB upload limit.")
                media.extend(chunk)
    except httpx.HTTPStatusError as error:
        raise _transfer_http_error(media_type, error) from None
    except httpx.RequestError:
        raise _transfer_request_error(media_type) from None

    extension = _detect_attachment_extension(media, media_type, allow_any_mp4_audio=allow_any_mp4_audio)
    return media_type, extension, media


async def _upload_chatgpt_files(
    items: Sequence[tuple[ChatGPTFile, ProjectType]],
    *,
    timeout: float = 60.0,
    timeout_message: str | None = None,
) -> list[str]:
    if not items:
        return []
    _validate_chatgpt_sources(items)
    label = _batch_media_label(items)

    async def transfer() -> list[str]:
        async with build_api_client() as api, httpx.AsyncClient(
            timeout=API_TIMEOUT, follow_redirects=False,
        ) as files:
            # Verify the connected account once before fetching third-party files.
            account = await api.get("/v1/account")
            account.raise_for_status()

            downloaded = await _gather_bounded(
                [
                    (lambda f=file, mt=media_type: _download_chatgpt_attachment(files, f, mt))
                    for file, media_type in items
                ],
                limit=MEDIA_TRANSFER_CONCURRENCY,
            )
            return await _upload_files(
                api,
                files,
                downloaded,
                concurrency=MEDIA_TRANSFER_CONCURRENCY,
                on_put_error=lambda mt, err: (
                    _transfer_http_error(mt, err)
                    if isinstance(err, httpx.HTTPStatusError)
                    else _transfer_request_error(mt)
                ),
            )

    try:
        return await asyncio.wait_for(transfer(), timeout=timeout)
    except httpx.HTTPStatusError as error:
        raise _transfer_http_error(label, error) from None
    except httpx.RequestError:
        raise _transfer_request_error(label) from None
    except asyncio.TimeoutError:
        if timeout_message is not None:
            raise ToolError(timeout_message) from None
        raise _transfer_request_error(label) from None


async def _download_chatgpt_files(
    items: Sequence[tuple[ChatGPTFile, ProjectType]],
    *,
    allow_any_mp4_audio: bool = False,
    timeout: float = 60.0,
) -> list[bytes]:
    if not items:
        return []
    _validate_chatgpt_sources(items)
    label = _batch_media_label(items)

    async def transfer() -> list[bytes]:
        async with build_api_client() as api, httpx.AsyncClient(
            timeout=API_TIMEOUT, follow_redirects=False,
        ) as files:
            # Verify the connected account once before fetching third-party files.
            account = await api.get("/v1/account")
            account.raise_for_status()
            downloaded = await _gather_bounded(
                [
                    (lambda f=file, mt=media_type: _download_chatgpt_attachment(
                        files, f, mt, allow_any_mp4_audio=allow_any_mp4_audio,
                    ))
                    for file, media_type in items
                ],
                limit=MEDIA_TRANSFER_CONCURRENCY,
            )
            result: list[bytes] = []
            for _, _, media in downloaded:
                result.append(bytes(media))
                media.clear()
            return result

    try:
        return await asyncio.wait_for(transfer(), timeout=timeout)
    except httpx.HTTPStatusError as error:
        raise _transfer_http_error(label, error) from None
    except (httpx.RequestError, asyncio.TimeoutError):
        raise _transfer_request_error(label) from None


async def _upload_chatgpt_file(
    file: ChatGPTFile, media_type: ProjectType,
    use: Callable[[bytes], Awaitable[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Uploads the attachment and returns its file_path, or returns what `use(media)` makes of it instead."""
    if use is None:
        return {"file_path": (await _upload_chatgpt_files([(file, media_type)], timeout=60.0))[0]}
    done = (await _download_chatgpt_files([(file, media_type)], allow_any_mp4_audio=True, timeout=60.0))[0]
    return await use(done)


async def _put_upload(
    files: httpx.AsyncClient,
    upload_url: str,
    data: bytes | bytearray | memoryview,
) -> None:
    if isinstance(data, bytes):
        uploaded = await files.put(upload_url, content=data)
    else:
        uploaded = await files.put(
            upload_url,
            content=_BufferByteStream(data),
            headers={"Content-Length": str(len(data))},
        )
    uploaded.raise_for_status()


async def _upload_files(
    api: httpx.AsyncClient,
    files: httpx.AsyncClient,
    items: Sequence[tuple[ProjectType, str, bytes | bytearray | memoryview]],
    *,
    concurrency: int = MEDIA_TRANSFER_CONCURRENCY,
    on_put_error: Callable[[ProjectType, Exception], BaseException] | None = None,
) -> list[str]:
    if not items:
        return []
    response = await api.post(
        "/v1/files/upload-urls",
        json={"items": [{"type": media_type, "extension": extension} for media_type, extension, _ in items]},
    )
    response.raise_for_status()
    targets = response.json()["items"]
    if len(targets) != len(items):
        raise ToolError("Magic Hour returned an unexpected number of upload URLs. Retry the upload.")
    upload_host = urlparse(MCP_APP_MEDIA_ORIGIN).hostname or ""
    for target in targets:
        _require_file_host(
            target["upload_url"], upload_host,
            purpose="Magic Hour upload destination",
        )

    async def put_one(media_type: ProjectType, upload_url: str, data: bytes | bytearray | memoryview) -> None:
        try:
            await _put_upload(files, upload_url, data)
        except (httpx.HTTPStatusError, httpx.RequestError) as error:
            if on_put_error is not None:
                raise on_put_error(media_type, error) from None
            raise

    await _gather_bounded(
        [
            (lambda mt=media_type, url=target["upload_url"], buf=data: put_one(mt, url, buf))
            for (media_type, _, data), target in zip(items, targets, strict=True)
        ],
        limit=concurrency,
    )
    return [target["file_path"] for target in targets]


async def _upload_file(
    api: httpx.AsyncClient,
    files: httpx.AsyncClient,
    media_type: ProjectType,
    extension: str,
    data: bytes | bytearray | memoryview,
) -> str:
    return (await _upload_files(api, files, [(media_type, extension, data)]))[0]


async def _from_project_video(
    api: httpx.AsyncClient, files: httpx.AsyncClient, project_id: str | list[str | bytes], make: Callable[[Any, Path], Any],
    also: tuple | bytes | None = None,
) -> Any:
    """Downloads completed video projects and returns what `make(video, folder)` builds from them.
    `video` is one file for one id, and a list of files, in order, for a list of ids (an id may be the
    bytes of an attached video instead). The file of
    project `also` (its type, its id, and optionally which output, from 1), a sound or a picture, is added at the end of the list; so are the bytes of an attachment."""
    ids = [project_id] if isinstance(project_id, (str, bytes)) else project_id   # bytes: one attached video
    sources = [("video", one) for one in ids] + ([also] if isinstance(also, tuple) else [])
    with tempfile.TemporaryDirectory() as folder:
        videos = [Path(folder) / f"video{i}.mp4" for i in range(len(sources))]
        size = 0   # the size limit is for all the videos together
        remote_sources: list[tuple[int, ProjectType, str, int]] = []
        for i, (kind, one, *at) in enumerate(sources):
            if isinstance(one, bytes):
                size += len(one)
                if size > FRAME_SOURCE_MAX_BYTES:
                    raise ToolError("The source videos exceed the 200 MiB limit for this tool, which covers all sources together.")
                videos[i].write_bytes(one)
                continue
            remote_sources.append((i, kind, one, (at or [1])[0]))

        if remote_sources:
            download_host = urlparse(MCP_APP_MEDIA_ORIGIN).hostname or ""

            async def resolve_source(index: int, kind: ProjectType, one: str, output_index: int) -> tuple[int, str]:
                project = await _read_project(api, kind, one)
                urls = _project_download_urls(project)
                if project.get("status") != "complete" or len(urls) < output_index:
                    raise ToolError(f"{kind.title()} project {one} is {project.get('status')} with {len(urls)} downloads. This needs a completed {kind}.")
                url = urls[output_index - 1]
                _require_file_host(url, download_host, purpose=f"Magic Hour {kind} download")
                return index, url

            resolved = await _gather_bounded(
                [
                    (lambda idx=i, k=kind, pid=one, oi=output_index: resolve_source(idx, k, pid, oi))
                    for i, kind, one, output_index in remote_sources
                ],
                limit=MEDIA_TRANSFER_CONCURRENCY,
            )

            budget = _SharedByteBudget(FRAME_SOURCE_MAX_BYTES, initial_used=size)

            async def download_source(index: int, url: str) -> None:
                async with files.stream("GET", url) as source:
                    if source.status_code >= 400:   # not raise_for_status: its text carries the signed link
                        raise ToolError(f"Video download failed (HTTP {source.status_code}). Read the project again for a fresh link, then retry.")
                    if not budget.declare(index, _parse_content_length(source.headers)):
                        raise ToolError("The source video exceeds the 200 MiB limit for this tool, which covers all sources together.")
                    try:
                        with videos[index].open("wb") as file:
                            async for chunk in source.aiter_bytes():
                                if not budget.consume(index, len(chunk)):
                                    raise ToolError("The source video exceeds the 200 MiB limit for this tool, which covers all sources together.")
                                file.write(chunk)
                    finally:
                        budget.finish(index)

            await _gather_bounded(
                [
                    (lambda idx=index, u=url: download_source(idx, u))
                    for index, url in resolved
                ],
                limit=MEDIA_TRANSFER_CONCURRENCY,
            )

        if isinstance(also, bytes):
            videos.append(Path(folder) / "attached")
            videos[-1].write_bytes(also)
        try:
            return await asyncio.to_thread(make, videos if isinstance(project_id, list) else videos[0], Path(folder))
        except RuntimeError:
            names = [*ids, *(also[1:2] if isinstance(also, tuple) else [also] if also else [])]
            raise ToolError(f"Could not read {' or '.join(dict.fromkeys('an attachment' if isinstance(name, bytes) else f'project {name}' for name in names))}.") from None


async def _frame_file_path(project_id: str | bytes, take: Callable[[Path, Path], Path]) -> dict[str, str]:
    async with build_api_client() as api, httpx.AsyncClient(timeout=API_TIMEOUT, follow_redirects=False) as files:
        data = await _from_project_video(api, files, project_id, lambda video, folder: take(video, folder / "frame.jpg").read_bytes())
        try:
            return {"file_path": await _upload_file(api, files, "image", "jpg", data)}
        except httpx.HTTPStatusError as error:
            raise ToolError(f"Frame upload failed (HTTP {error.response.status_code}). Check the Magic Hour connection, then retry.") from None


class VideoText(BaseModel, extra="forbid"):
    text: str = Field(min_length=1, max_length=500, description="The words, drawn as written. Long lines wrap; a line break starts a new line.")
    place: Literal["top", "middle", "bottom"] = "bottom"
    size: Literal["small", "normal", "large"] = "normal"
    start_seconds: float = Field(0, ge=0, description="When the text appears.")
    end_seconds: float | None = Field(None, gt=0, description="When the text goes. Omit to keep it to the end.")


VideoProjectId = Annotated[str | None, Field(description="ID of a completed video project on the connected account. Use this or video.")]
# Not `| None`: the schema stays the file object itself, as on upload_chatgpt_media.
AttachedVideo = Annotated[ChatGPTFile, Field(description="Native ChatGPT video attachment containing download_url and file_id. Use this or id.")]


def _one_video(project_id: Any, attached: ChatGPTFile | None) -> None:
    if bool(project_id) == bool(attached):
        raise ToolError("Give either id, for a Magic Hour video project, or video, for a ChatGPT attachment.")


async def _attachment(file: ChatGPTFile | None, media_type: ProjectType) -> bytes | None:
    """The bytes of a ChatGPT attachment, checked as _upload_chatgpt_file checks them."""
    async def same(media: bytes) -> bytes:
        return media
    return await _upload_chatgpt_file(file, media_type, same) if file else None


async def _edit_video(project_id: str | list[str | bytes] | None, attached: ChatGPTFile | None, edit: Callable[[Any, Path], Any],
                      also: tuple | bytes | None = None, *, name: str) -> dict[str, Any]:
    """Saves what `edit(source, out)` writes, from a video project or an attachment, as a new video project.
    A list of project ids gives `edit` a list of files, with the file of project `also` (its type, its id) last."""
    if project_id != []:   # a title card has no source
        _one_video(project_id, attached)

    def make(video: Any, folder: Path) -> tuple[bytes, bytes, float]:
        part = folder / "part.mp4"
        edit(video, part)
        seconds = media_tools.probe(part)["seconds"]
        if seconds < 0.1:   # the shortest video the import accepts
            raise ValueError(f"The kept part is {seconds:.2f} s long. Choose a range of at least 0.1 s.")
        return part.read_bytes(), media_tools.first_frame(part, folder / "poster.jpg").read_bytes(), seconds

    async def save(api: httpx.AsyncClient, files: httpx.AsyncClient, made: tuple[bytes, bytes, float]) -> dict[str, Any]:
        part, poster, seconds = made
        try:
            video_path, image_path = await _upload_files(
                api,
                files,
                [("video", "mp4", part), ("image", "jpg", poster)],
            )
            assets = {
                "video_file_path": video_path,
                "image_file_path": image_path,
            }
        except httpx.HTTPStatusError as error:
            raise ToolError(f"Edited video upload failed (HTTP {error.response.status_code}). Check the Magic Hour connection, then retry.") from None
        saved = await api.post("/v1/video-import", json={"name": name, "end_seconds": seconds, "assets": assets})   # unnamed, the project is titled by its file path
        if saved.status_code >= 400:   # the API's own reason, e.g. a release without this route
            raise ToolError(f"Magic Hour did not save the edited video (HTTP {saved.status_code}): {saved.text[:300]}")
        # "queued" starts the result card, which polls the id; an import completes within seconds.
        return {**saved.json(), "project_type": "video", "status": "queued", "next_step": VIDEO_NEXT_STEP}

    async def from_attachment(media: bytes) -> dict[str, Any]:
        with tempfile.TemporaryDirectory() as folder:
            video = Path(folder) / "video"
            video.write_bytes(media)
            try:
                made = await asyncio.to_thread(make, video, Path(folder))
            except RuntimeError:
                raise ToolError("Could not read the attached video.") from None
        async with build_api_client() as api, httpx.AsyncClient(timeout=API_TIMEOUT, follow_redirects=False) as files:
            return await save(api, files, made)

    try:
        if attached:
            return await _upload_chatgpt_file(attached, "video", from_attachment)
        async with build_api_client() as api, httpx.AsyncClient(timeout=API_TIMEOUT, follow_redirects=False) as files:
            return await save(api, files, await _from_project_video(api, files, project_id, make, also))
    except ValueError as error:   # a start and end that select nothing
        raise ToolError(str(error)) from None


async def _wait_for_project(
    project_type: ProjectType,
    project_id: str,
    poll_interval_seconds: float,
    timeout_seconds: float,
) -> dict[str, Any]:
    if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be finite and greater than 0.")
    if not math.isfinite(poll_interval_seconds) or poll_interval_seconds < 0:
        raise ValueError("poll_interval_seconds must be finite and nonnegative.")
    last_project: dict[str, Any] | None = None

    async def poll() -> dict[str, Any]:
        nonlocal last_project
        async with build_api_client() as client:
            while True:
                try:
                    last_project = await _read_project(client, project_type, project_id)
                except httpx.HTTPStatusError as error:
                    if error.response.status_code not in {500, 502, 503, 504}:
                        raise
                except (httpx.NetworkError, httpx.TimeoutException, httpx.RemoteProtocolError):
                    pass
                else:
                    if last_project.get("status") in TERMINAL_PROJECT_STATUSES:
                        return last_project

                await asyncio.sleep(max(poll_interval_seconds, 0.5))

    try:
        return await asyncio.wait_for(poll(), timeout=timeout_seconds)
    except asyncio.TimeoutError:
        result: dict[str, Any] = {
            "id": project_id,
            "status": "timeout",
            "message": (
                f"Timed out waiting for {project_type} project {project_id}. "
                "Resume waiting with this same id; do not create another generation."
            ),
        }
        if last_project is not None:
            result["last_project"] = last_project
        return result


async def _read_project(client: httpx.AsyncClient, project_type: ProjectType, project_id: str) -> dict[str, Any]:
    # Match FastMCP path-param encoding so the id cannot add path segments or dot segments.
    path = f"/v1/{project_type}-projects/{quote(project_id, safe='').replace('.', '%2E')}"
    response = await client.get(path, headers={"Authorization": current_authorization_header()})
    if response.status_code == 404:
        raise ToolError(
            f"Could not find {project_type} project {project_id} for the connected Magic Hour account. "
            "Check the project ID and account connection; the project may have been deleted."
        )
    response.raise_for_status()
    return response.json()


async def _wait_for_project_result(
    project_type: ProjectType,
    project_id: str,
    poll_interval_seconds: float,
    timeout_seconds: float,
    *,
    include_inline_downloads: bool = False,
    max_inline_downloads: int = 0,
    max_bytes_per_download: int = DEFAULT_MEDIA_FETCH_MAX_BYTES,
) -> ToolResult:
    distinct_id = api_key_distinct_id(current_authorization_header().partition(" ")[2])
    project = await _wait_for_project(project_type, project_id, poll_interval_seconds, timeout_seconds)
    await analytics.capture_media_project_resolved(
        distinct_id=distinct_id,
        project_id=project_id,
        project_type=project_type,
        status=str(project.get("status", "unknown")),
        download_count=len(_project_download_urls(project)),
    )
    return await _project_to_tool_result(
        project_type,
        project,
        include_inline_downloads=include_inline_downloads,
        max_inline_downloads=max_inline_downloads,
        max_bytes_per_download=max_bytes_per_download,
        distinct_id=distinct_id,
    )


def _require_file_host(
    url: str, hostname: str, *, purpose: str, allow_subdomains: bool = False,
    additional_hosts: frozenset[str] = frozenset(),
) -> None:
    try:
        parsed = urlparse(url)
        port = parsed.port
    except ValueError:
        raise ToolError(f"{purpose}: invalid URL.") from None

    if parsed.scheme != "https":
        reason = "HTTPS is required"
    elif parsed.hostname != hostname and parsed.hostname not in additional_hosts and not (
        allow_subdomains and (parsed.hostname or "").endswith(f".{hostname}")
    ):
        reason = f"unsupported host {parsed.hostname!r}; expected {hostname!r}"
    elif port not in (None, 443):
        reason = "port 443 is required"
    elif parsed.username or parsed.password:
        reason = "URL credentials are not supported"
    elif parsed.fragment:
        reason = "URL fragments are not supported"
    else:
        return
    # Report the failing stage/host without revealing file paths or signed queries.
    raise ToolError(f"{purpose}: {reason}.")


async def _fetch_media_bytes(download_url: str, expected_prefix: str, max_bytes: int) -> tuple[bytes, str]:
    if max_bytes <= 0:
        raise ValueError("max_bytes must be greater than 0.")
    max_bytes = min(max_bytes, DEFAULT_MEDIA_FETCH_MAX_BYTES)
    parsed_url = urlparse(download_url)
    if parsed_url.scheme != "https" or parsed_url.hostname != urlparse(MCP_APP_MEDIA_ORIGIN).hostname:
        raise ValueError(f"download_url must use {MCP_APP_MEDIA_ORIGIN}.")

    async with httpx.AsyncClient(
        timeout=API_TIMEOUT, follow_redirects=False, headers={"User-Agent": MCP_USER_AGENT}
    ) as client:
        async with client.stream("GET", download_url) as response:
            if response.status_code == 403:
                project_type = expected_prefix.removesuffix("/")
                raise httpx.HTTPStatusError(
                    "Download access denied (403 Forbidden). "
                    f"Open the same project with get_{project_type}_project to get a fresh download link. "
                    "Use the returned URL exactly. If the project is unavailable, check the project ID and connected account.",
                    request=response.request,
                    response=response,
                )
            response.raise_for_status()
            mime_type = _resolve_media_mime_type(
                download_url,
                response.headers.get("Content-Type"),
                expected_prefix,
            )
            content_length = _parse_content_length(response.headers)
            if content_length is not None and content_length > max_bytes:
                raise InlineMediaTooLargeError(
                    f"Downloaded media is too large for inline MCP content ({content_length} bytes > {max_bytes} bytes)."
                )

            media = bytearray()
            async for chunk in response.aiter_bytes():
                media.extend(chunk)
                if len(media) > max_bytes:
                    raise InlineMediaTooLargeError(
                        f"Downloaded media is too large for inline MCP content ({len(media)} bytes > {max_bytes} bytes)."
                    )

    return bytes(media), mime_type


async def _project_to_tool_result(
    project_type: ProjectType,
    project: dict[str, Any],
    *,
    include_inline_downloads: bool,
    max_inline_downloads: int,
    max_bytes_per_download: int,
    distinct_id: str | None = None,
) -> ToolResult:
    content: list[Any] = [
        TextContent(type="text", text=_project_status_text(project_type, project))
    ]

    download_urls = _project_download_urls(project)
    status = str(project.get("status", "unknown"))

    if status == "complete" and download_urls:
        content.append(
            TextContent(
                type="text",
                text=_project_download_guidance_text(project_type, project),
            )
        )

    if status == "complete" and _can_inline_media(project_type, include_inline_downloads, max_inline_downloads):
        media_project_type = project_type
        assert media_project_type in {"image", "audio"}
        inline_urls = download_urls[:max_inline_downloads]
        remaining_inline_bytes = DEFAULT_MEDIA_FETCH_MAX_BYTES
        budget_exhausted = False

        async def fetch_one(download_url: str, max_bytes: int) -> tuple[bytes, str] | Exception:
            try:
                return await _fetch_media_bytes(
                    download_url,
                    expected_prefix=f"{media_project_type}/",
                    max_bytes=max_bytes,
                )
            except Exception as exc:
                return exc

        for start in range(0, len(inline_urls), MEDIA_TRANSFER_CONCURRENCY):
            if remaining_inline_bytes <= 0:
                content.append(TextContent(
                    type="text",
                    text="Inline preview limit reached. Use exact_download_urls for the remaining outputs.",
                ))
                budget_exhausted = True
                break
            batch_urls = inline_urls[start:start + MEDIA_TRANSFER_CONCURRENCY]
            wave_limit = min(max_bytes_per_download, remaining_inline_bytes)
            outcomes = await asyncio.gather(*(fetch_one(url, wave_limit) for url in batch_urls))

            for offset, outcome in enumerate(outcomes):
                index = start + offset + 1
                if remaining_inline_bytes <= 0:
                    content.append(TextContent(
                        type="text",
                        text="Inline preview limit reached. Use exact_download_urls for the remaining outputs.",
                    ))
                    budget_exhausted = True
                    break

                if isinstance(outcome, Exception):
                    exc: Exception | None = outcome
                    data = b""
                    mime_type = ""
                else:
                    data, mime_type = outcome
                    if len(data) > remaining_inline_bytes:
                        exc = InlineMediaTooLargeError(
                            f"Downloaded media is too large for inline MCP content ({len(data)} bytes > {remaining_inline_bytes} bytes)."
                        )
                    else:
                        exc = None

                if exc is not None:
                    if distinct_id is not None:
                        await analytics.capture_mcp(
                            "media_inline_download_failed",
                            {
                                "project_type": project_type,
                                "error_type": type(exc).__name__,
                                "http_status": exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None,
                            },
                            distinct_id=distinct_id,
                        )
                    content.append(
                        TextContent(
                            type="text",
                            text=f"Inline {project_type} download {index} could not be fetched: {exc}",
                        )
                    )
                    continue

                remaining_inline_bytes -= len(data)
                content.append(_media_content(media_project_type, data, mime_type))

            if budget_exhausted:
                break

        remaining_downloads = len(download_urls) - max_inline_downloads
        if remaining_downloads > 0:
            content.append(
                TextContent(
                    type="text",
                    text=f"{remaining_downloads} additional {project_type} download(s) were not inlined.",
                )
            )
    elif status == "complete" and not download_urls:
        content.append(
            TextContent(
                type="text",
                text=f"The completed {project_type} project did not include any download URLs.",
            )
        )

    structured_content = _project_structured_content_for_agent(project)
    structured_content["project_type"] = project_type
    error = project.get("error")
    if status == "error" and isinstance(error, dict) and error.get("code") == "nsfw":
        content.append(TextContent(type="text", text=PROJECT_CONTENT_BLOCK_GUIDANCE))
    return ToolResult(content=content, structured_content=structured_content)


def _can_inline_media(project_type: ProjectType, include_inline_downloads: bool, max_inline_downloads: int) -> bool:
    return include_inline_downloads and max_inline_downloads > 0 and project_type in {"image", "audio"}


def _media_content(media_type: ProjectType, data: bytes, mime_type: str, source_uri: str | None = None) -> Any:
    if media_type == "image":
        return Image(data=data).to_image_content(mime_type=mime_type)
    if media_type == "audio":
        return Audio(data=data).to_audio_content(mime_type=mime_type)
    if source_uri is None:
        raise ValueError("source_uri is required for video content.")
    return EmbeddedResource(
        type="resource",
        resource=BlobResourceContents(
            uri=source_uri,
            mimeType=mime_type,
            blob=b64encode(data).decode("ascii"),
        ),
    )


def _project_download_urls(project: dict[str, Any]) -> list[str]:
    downloads = project.get("downloads")
    if not isinstance(downloads, list):
        return []

    urls: list[str] = []
    for item in downloads:
        if isinstance(item, dict):
            url = item.get("url")
            if isinstance(url, str) and url:
                urls.append(url)
    return urls


class _ProjectResultCard(ToolMiddleware):
    async def _is_accepted_video_create(
        self, context: MiddlewareContext[mt.CallToolRequestParams], project: Any,
    ) -> bool:
        """A video create that returned a project id. The card starts it at "queued" and polls that id."""
        if not isinstance(project, dict) or not project.get("id") or "error" in project:
            return False
        # is_video_create_operation marked these tools with the video labels when the tools were built.
        server = context.fastmcp_context.fastmcp if context.fastmcp_context else None
        tool = await server.get_tool(context.message.name) if server else None
        return bool(tool and (tool.meta or {}).get("openai/toolInvocation") == VIDEO_CREATE_INVOCATION)

    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        result = await call_next(context)
        project = result.structured_content
        project_type = {
            "get_video_project": "video",
            "get_image_project": "image",
            "get_audio_project": "audio",
        }.get(context.message.name)
        if project_type and project and project.get("id"):
            structured = _project_structured_content_for_agent(project)
            if "downloads" in project:
                structured["downloads"] = project["downloads"]
            result.structured_content = {**structured, "project_type": project_type}
        elif await self._is_accepted_video_create(context, project):
            # Clients without cards read the text content, so only the structured content changes.
            result.structured_content = {
                **project,
                "project_type": "video",
                "status": "queued",
                "message": VIDEO_ACCEPTED_MESSAGE,
                "next_step": VIDEO_NEXT_STEP,
            }
        return result


def _project_structured_content_for_agent(project: dict[str, Any]) -> dict[str, Any]:
    structured_project = dict(project)
    downloads = project.get("downloads")
    if not isinstance(downloads, list):
        return structured_project

    exact_download_urls: list[str] = []
    download_expiration_metadata: list[dict[str, str]] = []
    normalized_downloads: list[dict[str, str]] = []

    for index, item in enumerate(downloads):
        if not isinstance(item, dict):
            continue

        url = item.get("url")
        expires_at = item.get("expires_at")

        if isinstance(url, str) and url:
            exact_download_urls.append(url)
            normalized_downloads.append({"url": url})

        if isinstance(expires_at, str) and expires_at:
            download_expiration_metadata.append(
                {
                    "download_index": str(index),
                    "expires_at": expires_at,
                    "note": "Metadata only. Do not append this value to the download URL.",
                }
            )

    structured_project["downloads"] = normalized_downloads
    structured_project["exact_download_urls"] = exact_download_urls
    structured_project["download_expiration_metadata"] = download_expiration_metadata
    return structured_project


def _project_status_text(project_type: str, project: dict[str, Any]) -> str:
    status = str(project.get("status", "unknown"))
    project_id = str(project.get("id", "unknown"))
    download_count = len(_project_download_urls(project))

    if status == "complete":
        return f"{project_type.title()} project {project_id} completed with {download_count} download(s)."
    if status == "error":
        error = project.get("error")
        if isinstance(error, dict):
            message = error.get("message")
            if isinstance(message, str) and message:
                return f"{project_type.title()} project {project_id} failed: {message}"
        return f"{project_type.title()} project {project_id} failed."
    if status == "canceled":
        return f"{project_type.title()} project {project_id} was canceled."
    if status == "timeout":
        message = project.get("message")
        if isinstance(message, str) and message:
            return message
        return f"Timed out waiting for {project_type} project {project_id}."

    return f"{project_type.title()} project {project_id} is {status}."


def _project_download_guidance_text(
    project_type: str,
    project: dict[str, Any],
) -> str:
    downloads = project.get("downloads")
    lines = [
        f"IMPORTANT: Use only `downloads[n].url` as the exact full signed {project_type} download URL.",
        "Do not shorten the URL.",
        "Do not remove query parameters.",
        "Do not append `downloads[n].expires_at` to the URL.",
        "`expires_at` is metadata only and is never part of the clickable/downloadable URL.",
    ]

    if isinstance(downloads, list):
        for index, item in enumerate(downloads, start=1):
            if not isinstance(item, dict):
                continue
            url = item.get("url")
            expires_at = item.get("expires_at")
            if isinstance(url, str) and url:
                lines.append(f"EXACT_DOWNLOAD_URL[{index - 1}] = {url}")
            if isinstance(expires_at, str) and expires_at:
                lines.append(
                    f"EXPIRES_AT[{index - 1}] = {expires_at} (metadata only; do not append to the URL)"
                )

    return "\n".join(lines)


def _resolve_media_mime_type(download_url: str, header_value: str | None, expected_prefix: str) -> str:
    header_type = header_value.partition(";")[0].strip().lower() if header_value else None
    guessed_type, _ = mimetypes.guess_type(urlparse(download_url).path)
    for mime_type in (header_type, guessed_type):
        if mime_type and mime_type.startswith(("image/", "audio/", "video/")):
            if not mime_type.startswith(expected_prefix):
                actual_type = mime_type.partition("/")[0]
                raise ValueError(
                    f"Download is {mime_type}, not {expected_prefix} media. "
                    f"Use fetch_{actual_type}_download with the same signed URL."
                )
            return mime_type

    if expected_prefix == "image/":
        return "image/png"
    if expected_prefix == "audio/":
        return "audio/wav"
    if expected_prefix == "video/":
        return "video/mp4"

    return "application/octet-stream"


mcp = create_mcp()

middleware = [
    Middleware(PostHogFlushMiddleware),
    Middleware(BearerPassthroughMiddleware),
    Middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
        allow_headers=["mcp-protocol-version", "mcp-session-id", "Authorization", "Content-Type"],
        expose_headers=["mcp-session-id"],
    ),
]

# Path "/" preserves the existing repo convention: standalone dev runs at root,
# and a host app can mount this ASGI app at "/mcp" without producing "/mcp/mcp".
mcp_app = mcp.http_app(path="/", middleware=middleware, stateless_http=True)


async def favicon(_: Request) -> FileResponse:
    return FileResponse(FAVICON_PATH, media_type="image/x-icon")


async def logo(_: Request) -> FileResponse:
    return FileResponse(LOGO_PATH, media_type="image/png")


async def mcp_client_config(_: Request) -> JSONResponse:
    """Public, credential-free connection configuration for MCP clients."""
    return JSONResponse(
        {"mcpServers": {MCP_SERVER_NAME: {"type": "http", "url": MCP_SERVER_URL}}},
        headers={"Access-Control-Allow-Origin": "*", "Cache-Control": "public, max-age=3600"},
    )


async def mcp_app_http_view(_: Request) -> HTMLResponse:
    return HTMLResponse(
        read_mcp_app_html(),
        media_type=MCP_APP_MIME_TYPE,
        headers={"Content-Security-Policy": MCP_APP_VIEW_CSP},
    )


async def mcp_server_card(_: Request) -> JSONResponse:
    return JSONResponse(
        {
            "name": MCP_SERVER_NAME,
            "title": MCP_SERVER_TITLE,
            "websiteUrl": MCP_WEBSITE_URL,
            "icons": [icon.model_dump(mode="json", by_alias=True, exclude_none=True) for icon in MCP_SERVER_ICONS],
            "description": MCP_SERVER_DESCRIPTION,
            "version": MCP_SERVER_VERSION,
            "serverUrl": MCP_SERVER_URL,
            "remotes": [
                {
                    "type": "streamable-http",
                    "url": MCP_SERVER_URL,
                }
            ],
            "tools": [
                tool.model_dump(mode="json", by_alias=True, exclude_none=True)
                for tool in await mcp.list_tools()
            ],
        },
        headers={
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Methods": "GET",
            "Access-Control-Allow-Headers": "Content-Type",
            "Cache-Control": "public, max-age=3600",
        },
    )


async def glama_verification(_: Request) -> JSONResponse:
    return JSONResponse(
        {
            "$schema": "https://glama.ai/mcp/schemas/connector.json",
            "maintainers": [{"email": "support@magichour.ai"}],
        }
    )


mcp_app_assets = CORSMiddleware(
    StaticFiles(directory=MCP_APP_DIST_PATH, check_dir=False),
    allow_origins=["*"],
    allow_methods=["GET"],
)

app = create_oauth_compatibility_app(
    mcp_app,
    public_routes=[
        Route("/app/events", app_events, methods=["POST", "OPTIONS"]),
        Route("/favicon.ico", favicon, methods=["GET"]),
        Route("/logo.png", logo, methods=["GET"]),
        *[Route(path, mcp_client_config, methods=["GET"]) for path in MCP_CLIENT_CONFIG_PATHS],
        Route(MCP_APP_VIEW_PATH, mcp_app_http_view, methods=["GET"]),
        Mount(MCP_APP_ASSET_PATH, app=mcp_app_assets),
        Route(MCP_SERVER_CARD_PATH, mcp_server_card, methods=["GET"]),
        Route(GLAMA_VERIFICATION_PATH, glama_verification, methods=["GET"]),
        Route(
            "/.well-known/muse-challenge/cb30e29187b93223ee506145b22e6eba79bef7327205c541dfd30908989599fc",
            lambda _: PlainTextResponse("muse-challenge=cb30e29187b93223ee506145b22e6eba79bef7327205c541dfd30908989599fc"),
            methods=["GET"],
        ),
        Route("/.well-known/openai-apps-challenge", lambda _: PlainTextResponse("DjJ2bzf2N6jgiX7_RSHQitVfWJD6AMQL6_-5B_QHKz0"), methods=["GET"]),
    ],
)
lifespan = app.router.lifespan_context
