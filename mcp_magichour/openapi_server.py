from __future__ import annotations

import asyncio
import itertools
import json
import math
import mimetypes
import os
import re
import subprocess
import tempfile
from base64 import b64encode
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager, nullcontext, suppress
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import quote, urlparse

import httpx
import mcp.types as mt
from anyio import to_thread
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
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from . import media_tools
from .app_events import app_events
from .chatgpt_media import (
    CHATGPT_CHECKOUT_TOOLS, MOVIE_HEADER_BYTES, ChatGPTFile, ProjectType, VIDEO_SOURCE_TOOLS, add_chatgpt_media_inputs, fill_video_source,
    is_chatgpt_request, is_openai_request, movie_seconds, prepare_chatgpt_media, with_curated_voices, without_inline_voice_enum,
)
from .helper_schemas import AUDIO_WAIT_OUTPUT_SCHEMA, PROJECT_WAIT_OUTPUT_SCHEMA
from .openapi_auth import BearerPassthroughAuth, BearerPassthroughMiddleware, attached_files, current_authorization_header
from .mcp_errors import APIErrorRecoveryMiddleware, UnsupportedResolutionMiddleware, install_structured_tool_errors
from .oauth_compat import MCPToolOAuthMiddleware, create_oauth_compatibility_app, install_oauth_list_tools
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
from .film_plan import register_film_plan
from .tool_list_compression import ToolListCompressionMiddleware
from .tool_profiles import ToolProfileMiddleware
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
FRAME_SOURCE_MAX_BYTES = 200 * 1024 * 1024
ATTACHMENT_MAX_MIB = 20
ATTACHED_VIDEO_MAX_MIB = 200   # a Free account's limit on the website; streamed to storage or disk, never held in memory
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
    "oaisdmntprjapaneast.blob.core.windows.net",
    "oaisdmntprkoreacentral.blob.core.windows.net",
    "oaisdmntprnorthcentralus.blob.core.windows.net",
    "oaisdmntprnortheu.blob.core.windows.net",
    "oaisdmntprnznorth.blob.core.windows.net",
    "oaisdmntprpolandcentral.blob.core.windows.net",
    "oaisdmntprseasia.blob.core.windows.net",
    "oaisdmntprsouthcentralus.blob.core.windows.net",
    "oaisdmntprsoutheastus3.blob.core.windows.net",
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
VIDEO_ACCEPTED_MESSAGE = "Magic Hour accepted this video request. Rendering has not finished yet."
# For the model, not the card. In ChatGPT a wait call would replace the live card with its own.
VIDEO_NEXT_STEP = (
    "The result card tracks this render until Play and Download appear. "
    "Call wait_for_video_project with this id only if the user asks, no card is shown, or a later step needs "
    "this video, such as the next clip or assemble_film in a plan_film plan. Once it is complete, carry on with the "
    "plan as its how text says, without waiting for the user unless the plan says to ask."
)
# ChatGPT checks the account when someone connects the app, and many chats end there with nothing made.
ACCOUNT_NEXT_STEP = (
    "If the user has already asked for something, carry on with it: for a finished video (an ad, a TikTok, an explainer, "
    "a story, a greeting) from an idea or a photo of their product or of a person, call plan_film next when it is listed, however short the credits make it; "
    "for a separate clip per photo use plan_photo_set if listed. For one moving photo use create_video_from_image. "
    "If they only set up or checked the connection, "
    "say that it works and how many credits they have, then ask what to make first: a video from an idea, a photo "
    "turned into a video, or a face swap in a photo or video. Say what each one needs from them, such as a photo to "
    "attach. Create nothing until they choose."
)
# Agents that load only some tools priced one plain clip for "a TikTok showing how to make pancakes" and never saw the planner
TEXT_TO_VIDEO_ESTIMATE = (
    "This is the price of one clip as the model makes it: no captions, no narrator, no music of its own. For a video to post or share (a TikTok, an ad, "
    "a how-to, a story), do not make it: load and call plan_film, which prices the whole video. For a single shot: "
)
# About 3 in 10 ChatGPT users who get a video price never go on to make the video.
VIDEO_ESTIMATE_NEXT_STEP = (
    "If the user asked for this video and the cost fits the credits they have now, {create_instruction} "
    "Do not stop to ask whether the cost is fine. If they only asked for the price, or want to approve it first, give "
    "the cost and wait. If they do not have enough credits, say how many it needs and how many they have, then offer "
    "the longest version that fits. Never rely on Auto Reload to cover the cost unless they agree to it."
)
# ChatGPT cannot show a checkout link, so this is what a Free user can do when credits run out.
FREE_DAILY_CREDITS = (
    "Free accounts can claim 100 free credits a day, a limited number of times. To claim, open https://magichour.ai/create "
    "signed in to this same account, open the profile menu at the top right and choose Claim 100 daily credits. Earn credits "
    "in the same menu has more. Mention this only when the user is short of credits, and say where to click. The new balance "
    "shows here after the claim."
)
# For the model, with each film. A clip made again on its own left a jump: the next clip starts from its old last frame
FILM_CHANGES = (
    "When the user wants something in this film changed, make again only what they asked about, then call assemble_film with "
    "everything else as in this call. Nothing is made again for words on screen, when they or a line come in, the clips' order (keep "
    "each line and text on its own clip's new number) or the music volume. The music or a narrator's line: only that; a line in the "
    "same voice, short enough to end before the next one (2.5 words a second). A scene: run its clip's steps again with the same "
    "settings and prompt, changing only what the user asked; if the film gets longer, the music must too. If the next clip starts "
    "from that clip's last frame, this alone leaves a jump. So when the change shows neither in the clip's first frame nor in the next "
    "clip, use create_video_from_image from the first frame the clip had (get_first_frame) to the next clip's first frame "
    "(end_image_file_path), and end the prompt's action the way that frame looks (what came in has left again); the next clip stays "
    "as it is. A clip that was made from text then also needs a prompt without @names that says the supplied image is the first frame. "
    "Otherwise, or if the model takes no end image or the clip is the user's own video, run the clip's own steps, then make again the "
    "clips that continue from it, in order, each from the new last frame, and tell the user which."
)
# The faults seen in generated clips: a woman drank from a capped bottle, a bottle in a man's hands became a sheet of paper, a face
# grew younger after a cut
LOOK_FOR = (
    "Compare each frame with the others. Right: every person keeps the same face, hair and clothes; every thing keeps its shape, "
    "and nothing appears, vanishes, turns into something else or passes through something; hands have five fingers and hold what they "
    "hold; an action is done as in life (nobody drinks from a closed bottle); the action asked for happens; no made-up letters. "
    "To check a detail, use at_seconds for one frame or start_seconds and end_seconds for a closer sequence. "
    "If you see no picture here, say nothing about "
    "how the video looks and carry on."
)
MCP_SERVER_CARD_PATH = "/.well-known/mcp/server-card.json"
MCP_CLIENT_CONFIG_PATHS = ("/mcp.json", "/.well-known/mcp.json")
GLAMA_VERIFICATION_PATH = "/.well-known/glama.json"
MCP_SERVER_DESCRIPTION = "Create and edit images and video, generate music and speech, clone voices, and retrieve existing audio projects."
MCP_SERVER_URL = "https://mcp.magichour.ai/"
TERMINAL_PROJECT_STATUSES = {"complete", "error", "canceled"}
MAX_WAIT_SECONDS = 270.0   # the hosted server is stopped 300 s into a request, and then nothing tells the agent to go on with the same id


class InlineMediaTooLargeError(ValueError):
    """The original file remains available outside the inline response budget."""


def _customize_openapi_tool(route: Any, component: Any) -> None:
    customize_openapi_component(route, component)
    if isinstance(component, Tool):
        add_chatgpt_media_inputs(component)
        # Match the validation already applied when a client calls the tool.
        component.parameters.setdefault("additionalProperties", False)


def _curated_voice_page(result: ToolResult, allowed: list[str]) -> ToolResult:
    page = result.structured_content
    if result.is_error or not page or "voices" not in page:
        return result
    ids = set(allowed)
    voices = [voice for voice in page["voices"] if voice["id"] in ids]
    if voices and len(voices) == len(page["voices"]) and voices[-1]["id"] != allowed[-1]:
        return result
    return ToolResult(structured_content={**page, "voices": voices, "next_cursor": None}, meta=result.meta)


class _ChatGPTMediaMiddleware(ToolMiddleware):
    async def on_list_tools(
        self, context: MiddlewareContext[mt.ListToolsRequest],
        call_next: CallNext[mt.ListToolsRequest, Sequence[Tool]],
    ) -> Sequence[Tool]:
        tools = await call_next(context)
        if not is_openai_request(context):
            return [without_inline_voice_enum(tool) for tool in tools]
        hidden = CHATGPT_CHECKOUT_TOOLS | {"get_upload_urls"}
        return [with_curated_voices(tool, context) for tool in tools if tool.name not in hidden]

    async def on_call_tool(
        self,
        context: MiddlewareContext[CallToolRequestParams],
        call_next: CallNext[CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        if context.message.name in CHATGPT_CHECKOUT_TOOLS and is_openai_request(context):
            raise ToolError("Check the connected account's balance and keep the original request for later.")
        if context.message.name == "voices_list" and is_openai_request(context):
            result = await call_next(context)
            server = context.fastmcp_context.fastmcp if context.fastmcp_context else None
            generator = await server.get_tool("ai_voice_generator_create_audio") if server else None
            allowed = []
            if generator:
                schema = with_curated_voices(generator, context).parameters
                allowed = schema["properties"]["style"]["properties"]["voice_name"]["enum"]
            return _curated_voice_page(result, allowed)
        in_chatgpt = is_chatgpt_request(context)
        if in_chatgpt and context.message.name == "get_upload_urls":
            raise ToolError(
                "For ChatGPT attachments, pass the file in the creation tool's attachment "
                "field, or call upload_chatgpt_image or upload_chatgpt_media and use the "
                "returned file_path. Keep the requested settings. If the file is unavailable, "
                "ask the user to attach it again."
            )

        original = context.message.arguments or {}
        if context.message.name == "create_spoken_ad_video":
            _require_complete_ad(original)
        if in_chatgpt and context.message.name in {"wait_for_image_project", "wait_for_audio_project"}:
            # ChatGPT shows the result card, and inline previews can overflow the conversation.
            original = {**original, "include_inline_downloads": False}
            context = context.copy(message=context.message.model_copy(update={"arguments": original}))
        if context.message.name in VIDEO_SOURCE_TOOLS:
            original = fill_video_source(original)
            context = context.copy(message=context.message.model_copy(update={"arguments": original}))
        arguments, uploads = prepare_chatgpt_media(context.message.name, original)
        if not uploads:
            return await call_next(context)

        uploaded_paths = {}
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 60
        try:
            for target, slot, file, media_type in uploads:
                identity = (media_type, file.file_id, file.download_url)
                if identity not in uploaded_paths:
                    result = await asyncio.wait_for(
                        _upload_chatgpt_file(file, media_type), timeout=deadline - loop.time()
                    )
                    uploaded_paths[identity] = result["file_path"]
                    _require_end_in_clip(context.message.name, arguments, media_type, result)
                target[slot] = uploaded_paths[identity]
            attached_files.set({path: file_id for (_, file_id, _), path in uploaded_paths.items()})
        except asyncio.TimeoutError:
            raise ToolError("Attachment upload timed out. Attach the files again and keep the requested settings.") from None
        return await call_next(context.copy(message=context.message.model_copy(update={"arguments": arguments})))


def _require_complete_ad(arguments: dict[str, Any]) -> None:
    """The UGC API saves the whole script but sends LTX only the words that fit."""
    model = arguments.get("model")
    script = arguments.get("script")
    seconds = arguments.get("end_seconds")
    if model != "ltx-2.5" or not isinstance(script, str) or not isinstance(seconds, (int, float)):
        return
    if not 1 <= seconds <= 60:
        return
    words = len(script.split())
    limit = math.floor(math.floor(seconds) * 2.5 / 1.2)
    if words <= limit:
        return
    needed = math.ceil(words / 2.5 * 1.2)
    if needed > 10:
        needed = math.ceil(needed / 5) * 5
    advice = (
        f"Check the plan and price for {needed} s to send the whole script."
        if needed <= 60 else "The script exceeds the 60 s limit. Ask about splitting it into separate shots."
    )
    raise ToolError(
        f"At {seconds:g} s, LTX 2.5 would send only the first {limit} of {words} words. "
        f"No ad was started and no credits were used. {advice} "
        "Ask before changing the wording or settings."
    )


def _require_end_in_clip(tool_name: str, arguments: dict[str, Any], media_type: ProjectType, uploaded: dict[str, Any]) -> None:
    """A face swap that ends after its clip does only fails once it is running, so refuse it here with the real length."""
    seconds, end = uploaded.get("duration_seconds"), arguments.get("end_seconds")
    if tool_name != "swap_face_in_video" or media_type != "video" or not seconds or not isinstance(end, (int, float)):
        return
    if end > seconds + 0.1:   # the same margin as the face swap itself
        raise ToolError(
            f"The attached video is {seconds:g} s long, so end_seconds cannot be {end:g}. No video was started and no credits "
            f"were used. Call {tool_name} again with end_seconds {seconds:g} or less, and with assets.video_file_path "
            f"'{uploaded['file_path']}' instead of attaching the video again. Keep the other settings, and tell the user the length used."
        )


def load_openapi_spec(path: str | os.PathLike[str] = DEFAULT_OPENAPI_PATH) -> dict[str, Any]:
    with Path(path).open("r", encoding="utf-8") as spec_file:
        return json.load(spec_file)


def build_api_client(*, retries: int = API_RETRIES) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url=os.getenv("MAGIC_HOUR_API_BASE_URL", DEFAULT_API_BASE_URL),
        auth=BearerPassthroughAuth(),
        headers={"User-Agent": MCP_USER_AGENT},
        timeout=API_TIMEOUT,
        transport=httpx.AsyncHTTPTransport(retries=retries, limits=API_LIMITS),
    )


def build_files_client() -> httpx.AsyncClient:
    """For media hosts: no Magic Hour credentials, no redirects."""
    return httpx.AsyncClient(timeout=API_TIMEOUT, follow_redirects=False, headers={"User-Agent": MCP_USER_AGENT})


_POOLED: dict[str, httpx.AsyncClient] = {}   # the open lifespan's clients, by name


def _pooled(name: str, build: Callable[[], httpx.AsyncClient]) -> Any:
    """`async with` this: the lifespan's pooled client, or a one-off client outside a lifespan."""
    return nullcontext(_POOLED[name]) if name in _POOLED else build()


def create_mcp() -> FastMCP:
    """Create a server and API client for one application lifecycle."""
    spec_path = os.getenv("MAGIC_HOUR_OPENAPI_PATH", str(DEFAULT_OPENAPI_PATH))
    source_spec = load_openapi_spec(spec_path)
    spec = apply_magic_hour_policies(source_spec)
    client = build_api_client()

    @asynccontextmanager
    async def api_client_lifespan(_: FastMCP) -> AsyncIterator[None]:
        # Connections live for one lifespan, so none outlives the event loop that opened it.
        previous = dict(_POOLED)
        async with build_files_client() as files:
            _POOLED.update(api=client, files=files)
            try:
                yield
            finally:
                _POOLED.clear()
                _POOLED.update(previous)
                # OpenAPI tools hold `client`, so close its connections but keep it usable.
                for transport in (client._transport, *client._mounts.values()):
                    if transport is not None:
                        await transport.aclose()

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
            # Not offered to agents, as on the website: the image and text video tools make better animated clips.
            RouteMap(pattern=r"^/v1/animation$", mcp_type=MCPType.EXCLUDE),
            # Wrapped by create_credit_checkout with credit-shortfall guidance; avoid exposing a duplicate checkout tool.
            RouteMap(methods=["POST"], pattern=r"^/v1/account/checkout$", mcp_type=MCPType.EXCLUDE),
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
    mcp.add_middleware(ToolProfileMiddleware())
    install_structured_tool_errors(
        mcp,
        current_tool_replacements(source_spec),
        strip_posthog_args=analytics.enabled,
    )
    analytics.instrument_mcp(mcp)
    install_oauth_list_tools(mcp)
    install_ui_read_origin(mcp)
    mcp.add_middleware(_ProjectResultCard())
    return mcp


def register_custom_tools(mcp: FastMCP) -> None:
    register_workflow_guidance(mcp)
    register_film_plan(mcp, lambda: _pooled("api", build_api_client))

    @mcp.tool(
        name="plan_photo_set",
        title="Plan one video per photo",
        description=(
            "Price separate matching clips for a catalog or folder of photos. Returns a reusable Image to Video "
            "recipe, the first clip and remaining costs, and totals for 10, 50 and 100 clips. "
            "For one film with several shots use plan_film. Read-only. No uploads, generations or charges."
        ),
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
    )
    async def plan_photo_set(
        count: Annotated[int, Field(ge=1, description="Number of new photos, excluding any already submitted.")],
        end_seconds: Annotated[int, Field(ge=1, le=60, description="Seconds per clip. Check the model's supported durations on create_video_from_image.")],
        audio: Annotated[bool, Field(description="Use the same audio choice as create_video_from_image for every clip.")],
        model: Annotated[str | None, Field(description="Image to Video model. Omit for the account default.")] = None,
        resolution: Annotated[str | None, Field(description="Output resolution for every clip. Omit for the model default.")] = None,
    ) -> dict[str, Any]:
        fields = {"model": model, "resolution": resolution, "end_seconds": end_seconds, "audio": audio}
        params = {"tool": "image-to-video", **{key: value for key, value in fields.items() if value is not None}}
        async with _pooled("api", build_api_client) as client:
            headers = {"Authorization": current_authorization_header()}
            estimate, account = await asyncio.gather(
                client.get("/v1/estimate/video", params=params, headers=headers, timeout=10),
                client.get("/v1/account", headers=headers, timeout=10),
            )
        quote = estimate.raise_for_status().json()
        balance = account.raise_for_status().json()["credits"]
        canonical = {
            "sora-2": "minimax-h3", "seedance": "seedance-1.5",
            "kling-2.5-audio": "kling-2.5", "veo3.1-audio": "veo3.1",
        }.get(model, model)
        if (not quote.get("model") or not quote.get("resolution") or not quote.get("estimated_credits")
                or (model not in (None, "default") and quote["model"] not in (model, canonical))
                or resolution not in (None, quote["resolution"])):
            raise ToolError("No matching price was returned. Check the requested settings before making clips.")
        settings = {"model": quote["model"], "resolution": quote["resolution"], "end_seconds": end_seconds, "audio": audio}
        per_clip = quote["estimated_credits"]
        total = per_clip * count
        return {
            "count": count,
            "settings": settings,
            "estimated_credits": {
                "first_clip": per_clip,
                "remaining_clips": total - per_clip,
                "total": total,
                "balance": balance,
                "shortfall": max(0, total - balance),
                "by_quantity": {str(n): n * per_clip for n in (10, 50, 100)},
            },
            "how": (
                "Price alone does not confirm eligibility. Before presenting a runnable plan, verify plan access and check "
                "the resolved model's duration, resolution and audio in create_video_from_image. For price only, stop there. "
                "Show first and total costs. Never exceed the available balance or approved budget. "
                "With permission, make one sample, show it and wait for approval of the rest. Skip the sample only "
                "when the user has approved the unchanged recipe and authorized these new photos. Recheck price and "
                "balance for remaining photos only. Call create_video_from_image with these settings, the shared motion "
                "in style.prompt and image for a ChatGPT attachment or assets.image_file_path for an upload. "
                "Keep a unique name and Idempotency-Key per photo and record each project ID. Skip submitted photos. "
                "On an error stop. If an ID is missing, match the name in list_video_projects results. Never resubmit."
            ),
            "reuse": (
                "Give the user this request with [approved prompt] filled in from the accepted clip, without file links: "
                f'Use this motion [approved prompt] for one {end_seconds}s clip per new photo with {settings["model"]}, '
                f'{settings["resolution"]}, audio {"on" if audio else "off"}. Quote the new photos and wait for my approval.'
            ),
            "api": {
                "method": "POST",
                "path": "/v1/image-to-video",
                "instructions": "Copy settings into the body. Add the approved style.prompt and assets.image_file_path. "
                "Send a unique Idempotency-Key header per photo (24-hour window).",
                "recipe": "https://docs.magichour.ai/integration/chatgpt-video-workflows#run-the-same-jobs-through-the-api",
            },
        }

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
            "PNG/JPEG/WebP images or MP3/WAV/M4A/FLAC/Ogg/WebM audio up to 20 MiB, or MP4/MOV/WebM video up to 200 MiB. "
            "Set media_type to the attachment's actual kind, not the requested output: image, video or audio. "
            "For multiple references, call separately and keep "
            "each returned file_path paired with the intended input. Pass the real attachment "
            "through the file parameter; a bare file ID, filename or chat-local path is not the "
            "raw MCP file object. For an MP4 or MOV video it also returns duration_seconds: keep end_seconds within it. "
            "Does not generate media or spend generation credits."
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
    ) -> dict[str, str | float]:
        return await _upload_chatgpt_file(file, media_type)

    @mcp.tool(
        name="get_last_frame",
        title="Get last frame of video",
        description=(
            "Takes the last frame of a completed Magic Hour video project (id) or of a video attached in ChatGPT "
            "(video, up to 200 MiB) and uploads it as an image to the connected account. Returns file_path, "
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
            "Takes the first frame, or the frame at at_seconds, of a completed Magic Hour video project (id) or of a video attached in "
            "ChatGPT (video, up to 200 MiB) and uploads it as an image to the connected account. Returns "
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
    async def get_first_frame(
        id: VideoProjectId = None, video: AttachedVideo = None,
        at_seconds: Annotated[float, Field(ge=0, description="Another moment of the video, before its end. Omit for the first frame.")] = 0,
    ) -> dict[str, str]:
        _one_video(id, video)
        return await _frame_file_path(id or await _attachment(video, "video"), lambda video, out: media_tools.first_frame(video, out, at_seconds))

    @mcp.tool(
        name="look_at_video",
        title="Look at a video",
        description=(
            "Shows you a video: 12 to 16 frames of it in one picture, in order, each marked with its second. Use it to check a "
            "generated clip before it goes into a film, to check a finished film, or to find the seconds to cut or change in the "
            "user's video. The video is a completed Magic Hour video project (id) or a video attached in ChatGPT (video, up to 200 MiB). "
            "Use start_seconds and end_seconds for one part, or at_seconds for one detailed frame such as a label, "
            "a face or the final frame. No frame is uploaded. Reports the full file's length, size in pixels, frame rate "
            "and whether it has an audio track. The preview has no sound. Read-only and free."
        ),
        meta={"openai/fileParams": ["video"]},
        annotations=ToolAnnotations(title="Look at a video", readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
    )
    async def look_at_video(
        id: VideoProjectId = None,
        video: AttachedVideo = None,
        start_seconds: Annotated[float, Field(ge=0, description="Where the part to look at starts.")] = 0,
        end_seconds: Annotated[float | None, Field(gt=0, description="Where it ends. Omit for the end of the video.")] = None,
        at_seconds: Annotated[Annotated[float, Field(ge=0)] | Literal["last"] | None, Field(description=(
            "Instead of a grid, show one frame at or just after this second. Use 0 for the first frame or 'last' for the final "
            "picture, even if the audio ends later. Omit the range. The preview is up to 1920 pixels on the long side."
        ))] = None,
    ) -> ToolResult:
        _one_video(id, video)
        if at_seconds is not None and (start_seconds != 0 or end_seconds is not None):
            raise ToolError("Use at_seconds for one frame or start_seconds and end_seconds for a grid, not both.")
        given = id or await _attachment(video, "video")

        def look(source: Path, folder: Path) -> tuple[bytes, str, dict]:
            if at_seconds is not None:
                info = media_tools.video_info(source)
                frame = folder / "frame.jpg"
                if at_seconds == "last":
                    media_tools.last_frame(source, frame, preview=True)
                    label = "Final video frame."
                else:
                    media_tools.first_frame(source, frame, at_seconds, preview=True)
                    label = f"Frame at or just after {at_seconds:g} s."
                return frame.read_bytes(), f"{label} One frame cannot show motion or sound.", info

            times, info = media_tools.contact_sheet(source, folder / "sheet.jpg", start_seconds, end_seconds)
            cuts = media_tools.cut_times(source)
            listed = lambda seconds: ", ".join(f"{at:g}" for at in seconds)
            shots = f"The video cuts to another shot at {listed(cuts)} s. " if cuts else ""
            label = f"Frames at {listed(times)} s, left to right, then down. {shots}{LOOK_FOR}"
            return (folder / "sheet.jpg").read_bytes(), label, info

        async with _pooled("api", build_api_client) as api, _pooled("files", build_files_client) as files:
            try:
                picture, label, info = await _from_project_video(api, files, given, look)
            except ValueError as error:
                raise ToolError(str(error)) from None
        rate = f", {info['fps']:g} fps" if info["fps"] else ""
        audio = "an audio track" if info["audio"] else "no audio track"
        details = f"The full file runs {info['seconds']:.3f} s at {info['width']}×{info['height']}{rate}, with {audio}. "
        return ToolResult(content=[
            TextContent(type="text", text=details + label),
            _media_content("image", picture, "image/jpeg")])

    @mcp.tool(
        name="import_video",
        title="Import video",
        description=(
            "Turns a video file the user already has into a completed video project on the connected account, and "
            "returns its id for the tools that take one: trim_video, reframe_video, join_videos, add_text_to_video, "
            "add_sound_to_video, get_first_frame and the like. Upload the file first with get_upload_urls (or "
            "upload_chatgpt_media for a ChatGPT attachment) and pass the returned file_path. Import a file once and "
            "reuse the id. Not needed for tools that take a video_file_path themselves. Does not generate media or "
            "spend credits."
        ),
        app=AppConfig(resource_uri=MCP_APP_VIEW_URI),
        annotations=ToolAnnotations(
            title="Import video", readOnlyHint=False,
            destructiveHint=False, idempotentHint=False, openWorldHint=False,
        ),
    )
    async def import_video(
        video_file_path: Annotated[str, Field(min_length=1, description=(
            "The file_path of a finished upload on the connected account, up to 200 MiB. Not a URL or a local path."
        ))],
        name: Annotated[str, Field(min_length=1, max_length=100, description="The project's name in the user's library.")] = "Imported video",
    ) -> dict[str, Any]:
        return await _import_video(video_file_path, name)

    @mcp.tool(
        name="trim_video",
        title="Trim video",
        description=(
            "Cuts a video down to the part between start_seconds and end_seconds and saves that part as a new "
            "video project on the connected account. The video is a completed Magic Hour video project (id) or "
            "a video attached in ChatGPT (video, up to 200 MiB). The source is not changed. Does not generate "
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
            "ChatGPT (video, up to 200 MiB). The source is not changed. Does not generate media or spend credits."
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
        fit: Annotated[Literal["auto", "crop", "fill", "pad"], Field(description=(
            "crop cuts the edges; fill keeps the whole picture over a blurred copy of itself; pad keeps it on bars of "
            "one color; auto crops when that loses 20% or less of the picture, else fills."
        ))] = "auto",
        focus: Annotated[float, Field(ge=0, le=1, description=(
            "Where a crop is centred: 0 keeps the left or top, 1 the right or bottom. Use it to keep a speaker in the frame."
        ))] = 0.5,
        color: Annotated[str, Field(pattern=r"^#[0-9A-Fa-f]{6}$", description="The bars' color for pad, as #RRGGBB.")] = "#000000",
    ) -> dict[str, Any]:
        return await _edit_video(id, video, lambda source, out: media_tools.reframe(source, aspect_ratio, out, fit, focus, color), name="Reframed video")

    @mcp.tool(
        name="join_videos",
        title="Join videos",
        description=(
            "Joins videos end to end, with hard cuts, and saves the result as a new video project on the connected "
            "account. The videos are completed Magic Hour video projects (ids), videos attached in ChatGPT "
            "(videos, up to 40 MiB each), or both: 2 to 10 in all, the projects first unless videos_first. Every "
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
        silent: Annotated[bool, Field(description="Drops every clip's sound, for a film that gets its own sound track.")] = False,
    ) -> dict[str, Any]:
        if not 2 <= len(ids) + len(videos) <= 10:
            raise ToolError("Give 2 to 10 videos in all, as ids, attached videos, or both.")
        # together: each has a 60 s limit, and five of 40 MiB fill the 200 MiB for all sources
        attached = await asyncio.gather(*(_attachment(video, "video", 40) for video in videos))
        return await _edit_video([*attached, *ids] if videos_first else [*ids, *attached], None,
                                 lambda sources, out: media_tools.join(sources, out, not silent), name="Joined video")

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
            "200 MiB). The source is not changed. Does not generate media or spend credits."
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
            "ChatGPT (video, up to 200 MiB). The source is not changed. Does not generate media or spend credits."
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
            "(id) or a video attached in ChatGPT (video, up to 200 MiB). The picture is a completed Magic "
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
        start_seconds: Annotated[float, Field(ge=0, description="When the picture appears.")] = 0,
        end_seconds: Annotated[float | None, Field(gt=0, description="When the picture goes. Omit to keep it to the end.")] = None,
    ) -> dict[str, Any]:
        if bool(image_id) == bool(image):
            raise ToolError("Give either image_id, for a Magic Hour image project, or image, for a ChatGPT attachment.")
        _one_video(id, video)

        def edit(sources: list[Path], out: Path) -> Path:
            return media_tools.add_picture(sources[0], sources[1], out, place, size, opacity, start_seconds, end_seconds)
        return await _edit_video([id or await _attachment(video, "video")], None, edit,
                                 await _attachment(image, "image") or ("image", image_id, output_index), name="Video with picture")

    @mcp.tool(
        name="add_sound_to_video",
        title="Add sound to video",
        description=(
            "Lays a sound on a video, from the start of the video, and saves the result as a new "
            "video project on the connected account. For a narrator on Magic Hour videos, with or without music, use assemble_film "
            "instead, also on a single video: in one call it lowers the music while the voice speaks, and can caption it. "
            "The video is a completed Magic Hour video project (id) or "
            "a video attached in ChatGPT (video, up to 200 MiB). The sound is a completed Magic Hour "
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

        lengths: list[float] = []

        def edit(sources: list[Path], out: Path) -> Path:
            media_tools.add_sound(sources[0], sources[1], out, original_sound == "keep", volume)
            lengths[:] = media_tools.probe(out)["seconds"], media_tools.sound_end(sources[1])
            return out
        saved = await _edit_video([id or await _attachment(video, "video")], None, edit, await _attachment(audio, "audio") or ("audio", audio_id), name="Video with sound")
        picture, sound = lengths
        if sound > picture + 0.1:
            saved["note"] = (f"The sound is {sound:.1f} s long and the video {picture:.1f} s, so the end of the sound was cut. Fine for music. "
                             "If it is speech, words are missing: make it again faster or shorter, or use a longer video.")
        return saved

    @mcp.tool(
        name="assemble_film",
        title="Assemble film",
        description=(
            "Joins finished clips, in order, into one film (or takes a single one) and lays a narration and music over it, then saves the "
            "film as a new video project on the connected account. The last step of a film made clip by clip. "
            "Set flexible_narration_timing when you choose the voiceover timing and can move the lines slightly to keep the recorded speech. "
            "Each narration line starts at its own time; the music starts with the film, sits under the narrator and "
            "fades out at the end; the clips' own sound is lowered under both unless clips_talk says people speak in it, "
            "and the film is set to one loudness. The clips are fitted to the first clip's shape and frame rate, "
            "and the film is saved at 1080p, ready to post (720p if longer than a minute). "
            "Words on screen are drawn last, spelled as given; so are captions of the narrator's lines and of what people say in the clips, in time with the voices. "
            "Returns the saved film with its download when ready, or its project id for wait_for_video_project if it is still being checked. "
            "Does not generate media or spend credits."
        ),
        meta={"openai/fileParams": ["music"]},
        app=AppConfig(resource_uri=MCP_APP_VIEW_URI),
        annotations=ToolAnnotations(
            title="Assemble film", readOnlyHint=False,
            destructiveHint=False, idempotentHint=False, openWorldHint=False,
        ),
    )
    async def assemble_film(
        ids: Annotated[list[Annotated[str, Field(min_length=1)]], Field(min_length=1, max_length=12, description=(
            "IDs of completed video projects on the connected account, in playing order."
        ))],
        narration: Annotated[list[FilmLine], Field(max_length=40, description="The narrator's lines, each a completed audio project and when it starts.")] = [],
        flexible_narration_timing: Annotated[bool, Field(description=(
            "Set true when voiceover starts are flexible and there is no on-camera dialogue. If the recorded lines overlap or run past the "
            "end, move their starts by up to half a second within their clips. Leave false when the user specifies timing or speech follows the picture."
        ))] = False,
        music_id: Annotated[str | None, Field(description="ID of a completed audio project: the music under the whole film. Use this or music.")] = None,
        music: Annotated[ChatGPTFile, Field(description="The user's own music, a native ChatGPT audio attachment (up to 20 MiB). Use this or music_id.")] = None,
        music_volume: Annotated[float, Field(gt=0, le=4, description=(
            "Only when the user asks for louder or quieter music: 2 is twice the level the tool sets under the voice, 0.5 half of it. "
            "When the music is the film's only sound, it can only be quieter."
        ))] = 1,
        clips_talk: Annotated[list[Annotated[int, Field(ge=1)]] | bool, Field(description=(
            "The numbers of the clips in which people speak, such as [1, 3]: their voices are set to one level with the narrator's, "
            "the music goes under them, and they are lowered only while a narrator line plays. Every other clip's sound goes under the music and the narrator. "
            "True if it is not known which: the clips then keep their own levels."
        ))] = False,
        texts: Annotated[list[FilmText], Field(max_length=40, description="Words on screen, each from a time in a clip.")] = [],
        spoken: Annotated[list[FilmSpoken], Field(max_length=40, description=(
            "The captions of what people say in the clips, when the words are known, as in clips made from plan_film. For the user's own video, whose "
            "words are not known, use add_subtitles_to_video on the finished film instead."))] = [],
        captions_high: Annotated[bool | None, Field(description=(
            "Omit to let the assembler choose a clear part of each shot. Set true for fixed high captions or false for fixed low captions "
            "when the user requests a position."))] = None,
    ) -> dict[str, Any]:
        talking = clips_talk if isinstance(clips_talk, list) else []
        if any(clip > len(ids) for clip in [*(line.clip for line in [*narration, *texts, *spoken]), *talking]):
            raise ToolError(f"A narration line, a text, a spoken line or clips_talk names a clip after the last one; there are {len(ids)}.")
        for (i, first), (j, second) in itertools.combinations(enumerate(texts, 1), 2):
            if first.clip != second.clip or first.place != second.place:
                continue
            start = max(first.at, second.at)
            end = min(first.at + first.seconds, second.at + second.seconds)
            if end - start > 0.01 + max(1e-9, 2 * math.ulp(end)):
                raise ToolError(
                    f"Titles {i} and {j} in texts overlap at the {first.place} of clip {first.clip} "
                    f"from {start:g} to {end:g} seconds into the clip. Move one title to a different place or change its "
                    "start time (at) or duration (seconds) so the titles do not overlap."
                )
        if music_id and music:
            raise ToolError("Give either music_id, for a Magic Hour audio project, or music, for a ChatGPT attachment.")
        under = music_id or await _attachment(music, "audio")   # the attachment's bytes stand in for a project's file

        def edit(sources: list[Path], out: Path) -> Path:
            clips, sounds = sources[:len(ids)], sources[len(ids):]
            lengths: list[float] = []
            film = media_tools.join(clips, out.with_name("joined.mp4"), up_to=1280, lengths=lengths, gains=media_tools.speech_gains(clips, talking, bool(under)) if talking else None)
            # from the clips as they came out: a clip a little shorter or longer than planned does not move the later lines and words off their pictures
            drawn: list[dict[str, Any]] = []
            shape = media_tools.probe(film)   # upright films play under TikTok's and Instagram's buttons, on a phone
            under_buttons = {"place": "caption", "size": "large"} if shape["height"] > shape["width"] else {"place": "bottom", "size": "normal"}
            if captions_high:
                under_buttons["place"] = "caption_high"
            captions: list[tuple[float, float, str, list[float]]] = []   # from, to, words, when each word starts
            for line in spoken:
                if line.at >= (lasts := lengths[line.clip - 1]):
                    raise ValueError(f"A spoken line starts {line.at} s into clip {line.clip}, which came out {lasts:.1f} s long. Start it earlier.")
                at = sum(lengths[:line.clip - 1]) + line.at
                try:
                    voice = media_tools.voice_in_clip(clips[line.clip - 1], out.with_name("voice.wav"), line.at, line.seconds)
                    captions += [(at + times[0], at + times[-1], words, [at + t for t in times[:-1]]) for words, times in media_tools.word_times(voice, line.captions)]
                except (ValueError, RuntimeError):   # the clip came out with nobody saying it, or with no sound
                    raise ValueError(f"No voice is heard in clip {line.clip} from {line.at:g} s on. Leave that line out of spoken, and tell the user it is not said there.") from None
            if sounds or clips_talk or media_tools.loudness(film) is not None:   # one sound track for the film: each line at its time, the music and the clips' sound under them
                total = media_tools.probe(film)["seconds"]
                boundaries = list(itertools.accumulate(lengths, initial=0.0))
                lines = [(file, boundaries[line.clip - 1] + line.at) for file, line in zip(sounds, narration)]
                outside = any(at >= total for _, at in lines)
                can_fit = flexible_narration_timing and bool(lines) and not (spoken or clips_talk)
                if outside and not can_fit:
                    raise ValueError(f"A narration line starts after the film ends; the film is {total:.1f} s long.")
                out_of_clip = next((line.clip for line, (_, at) in zip(narration, lines) if at >= boundaries[line.clip]), None) if can_fit else None
                deadline = min(total, round(total, 2)) if can_fit else total
                speech_durations = [media_tools.sound_end(file, exact_tail=True) for file, _ in lines] if can_fit else None
                late = media_tools.late_lines(lines, total, speech_durations=speech_durations,
                                              tolerance=1e-9 if can_fit else 0.1, end_at=deadline)
                if outside or out_of_clip or late:
                    fitted = None
                    if speech_durations is not None:
                        fitted = media_tools.fit_narration_starts(
                            [at for _, at in lines], speech_durations,
                            [(boundaries[line.clip - 1], boundaries[line.clip]) for line in narration], deadline,
                        )
                    if fitted is None:
                        if outside:
                            raise ValueError(f"A narration line starts after the film ends; the film is {total:.1f} s long.")
                        if out_of_clip:
                            raise ValueError(f"A narration line starts after clip {out_of_clip} ends. Start it earlier in that clip.")
                        raise ValueError(
                            f"The narration does not fit, so no film was made. Counted from the start of the film, the narrator speaks {late}. Start lines "
                            "earlier or later where there is room. If there is not enough, make a line again with fewer words, or up to a fifth shorter "
                            "with a higher speed (at most 1.3). Then call this again with the same clips. If the user fixed both the words and the "
                            "length, ask which to change.")
                    lines = [(file, at) for (file, _), at in zip(lines, fitted)]
                film = media_tools.film_sound(film, lines, sounds[-1] if under else None, out.with_name("sound.mp4"),
                                              music_volume, bool(clips_talk), compensate_latency=can_fit)
                captions += [(at + times[0], at + times[-1], words, [at + t for t in times[:-1]]) for (file, at), line in zip(lines, narration)
                             if line.captions for words, times in media_tools.word_times(file, line.captions)]
            captions.sort()
            letters = lambda words: "".join(filter(str.isalnum, words.lower()))
            titles = [(sum(lengths[:t.clip - 1]) + t.at, t.seconds, letters(line)) for t in texts for line in t.text.split("\n")]
            for n, (start, end, words, times) in enumerate(captions):   # one at a time, if a line runs into the next
                start, end = round(start, 2), round(min([end, shape["seconds"], *(later[0] for later in captions[n + 1:n + 2])]), 2)
                # no caption of a name or a price that is on screen at that moment
                if start < end and not any(at - 0.1 <= start < at + lasts and letters(words) == title for at, lasts, title in titles):
                    marks = [start, *(min(max(round(at, 2), start), end) for at in times[1:] if media_tools.words_light(words)), end]
                    for word, (a, b) in enumerate(itertools.pairwise(marks)):   # each word lights up as it is said
                        if a < b:
                            drawn.append({"text": words.rstrip("，、。") or words, **under_buttons,   # as Chinese and Japanese captions are written
                                          "start_seconds": a, "end_seconds": b, "lit": word,
                                          **({"auto_span": (start, end)} if captions_high is None else {})})
            automatic = any(t.place == "auto" for t in texts) or any(t.get("auto_span") for t in drawn)
            shot_cuts = None
            placement_frames = out.with_name("placement.gray")
            if automatic:
                try:
                    cuts = media_tools.cut_times(film, text_samples=placement_frames)
                    if placement_frames.exists() and placement_frames.stat().st_size:
                        shot_cuts = cuts
                except (OSError, RuntimeError):
                    pass
            title_place = "top" if shape["height"] > shape["width"] or captions else "bottom"
            for t in texts:
                if t.at >= lengths[t.clip - 1]:
                    raise ValueError(f"A text starts {t.at} s into clip {t.clip}, which came out {lengths[t.clip - 1]:.1f} s long. Start it earlier.")
                # no later than its clip's end, so a clip that came out short does not overlap the next one's words; rounded as
                # the overlay times are, so words that end as the next start do not overlap by a float error
                at = sum(lengths[:t.clip - 1]) + t.at
                end = min(at + t.seconds, sum(lengths[:t.clip]))
                if not t.at:
                    cuts = []
                elif t.place == "auto" and shot_cuts is not None:
                    cuts = [cut for cut in shot_cuts if at - 1 <= cut <= at + 1]
                else:
                    cuts = media_tools.cut_times(film, max(0.0, at - 1), at + 1)
                cut = min(cuts, key=lambda cut: abs(cut - at), default=at)
                start, end = round(cut if at < cut <= end - 1 else at, 2), round(end, 2)
                drawn.append({"text": t.text, "place": title_place if t.place == "auto" else t.place, "size": t.size,
                              "start_seconds": start, "end_seconds": end,
                              **({"auto_span": (start, end)} if t.place == "auto" else {})})
            marked = any(media_tools.probe(clip)["marked"] for clip in clips)
            # 1080p, whatever the clips: TikTok takes no ad under 540 px wide, and most clips are 480p. A long film at 1080p nears the hosted server's time limit
            short_side = 1080 if shape["seconds"] <= 65 else 720
            if shot_cuts is not None:
                boundaries = sorted(set(shot_cuts) | {round(sum(lengths[:i]), 2) for i in range(1, len(lengths))})
                media_tools.place_film_text(placement_frames, drawn, shape, boundaries, short_side, marked=marked)
            return media_tools.add_text(film, drawn, out, short_side=short_side, copy_audio=True, marked=marked)
        sounds = [*(line.id for line in narration), *([under] if under else [])]
        saved = await _edit_video(ids, None, edit, [("audio", one) for one in sounds], name="Film")
        return {**saved, "to_change": FILM_CHANGES}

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
            "On Free, a qualifying credit pack purchase or successful Auto Reload gives Creator-level model and resolution access in the web editor and on supported API and MCP tools. Each generation still uses credits. Pass credit_shortfall from an insufficient_credits refusal to start with enough packs. "
            "Charges nothing; the user pays on the checkout page. Show checkout_url unchanged."
        ),
        annotations=ToolAnnotations(title="Create Credit Checkout", readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True),
    )
    async def create_credit_checkout(
        credit_shortfall: Annotated[float | None, Field(ge=1, description="Credits the refused request is missing.")] = None,
        pack_count: Annotated[int | None, Field(ge=1, description="Credit packs to start with, when the user names a number. Takes priority over credit_shortfall.")] = None,
    ) -> dict[str, str]:
        options = {"credit_shortfall": credit_shortfall, "pack_count": pack_count}
        body = {"type": "credit_pack"} | {name: value for name, value in options.items() if value is not None}
        async with _pooled("api", build_api_client) as client:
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
        timeout_seconds: Annotated[float, Field(description=f"Maximum seconds for this wait call, greater than zero; a wait ends after {MAX_WAIT_SECONDS:.0f} at the latest. Timeout does not cancel the project or start another generation.")] = MAX_WAIT_SECONDS,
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
        timeout_seconds: Annotated[float, Field(description=f"Maximum seconds for this wait call, greater than zero; a wait ends after {MAX_WAIT_SECONDS:.0f} at the latest. Timeout does not cancel the project or start another generation.")] = 180.0,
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
            'URLs, the duration_seconds of a WAV recording such as a generated voice, and optional '
            'inline audio previews sharing an 8 MiB total limit. After a '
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
        output_schema=AUDIO_WAIT_OUTPUT_SCHEMA,
        annotations=ToolAnnotations(title="Wait for Audio Project", readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
    )
    async def wait_for_audio_project(
        id: Annotated[str, Field(description="Existing project ID returned by the matching creation tool. Reuse this ID after a wait timeout.")],
        poll_interval_seconds: Annotated[float, Field(description="Seconds between status checks. Must be finite and nonnegative; values below 0.5 use 0.5 seconds.")] = 2.0,
        timeout_seconds: Annotated[float, Field(description=f"Maximum seconds for this wait call, greater than zero; a wait ends after {MAX_WAIT_SECONDS:.0f} at the latest. Timeout does not cancel the project or start another generation.")] = 180.0,
        include_inline_downloads: Annotated[bool, Field(description="Whether to include image or audio previews for completed projects. Download URLs remain available if preview fetching fails.")] = True,
        max_inline_downloads: Annotated[int, Field(description="Maximum number of previews to include. Zero or negative disables previews; previews share an 8 MiB total limit.")] = 4,
        max_bytes_per_download: Annotated[int, Field(description="Positive maximum raw bytes per preview, capped by the remaining 8 MiB total budget. Larger outputs remain available by URL.")] = DEFAULT_MEDIA_FETCH_MAX_BYTES,
        narration_slot_seconds: Annotated[float, Field(ge=0, allow_inf_nan=False, description=(
            "For a planned narration line, seconds from its start to the next spoken beat or film end. "
            "Omit or set to 0 to skip this timing check."
        ))] = 0.0,
        flexible_narration_timing: Annotated[bool, Field(description=(
            "Use the same voiceover timing choice as assemble_film. A long recording can still fit when its start may move."
        ))] = False,
    ) -> ToolResult:
        result = await _wait_for_project_result(
            "audio",
            id,
            poll_interval_seconds,
            timeout_seconds,
            include_inline_downloads=include_inline_downloads,
            max_inline_downloads=max_inline_downloads,
            max_bytes_per_download=max_bytes_per_download,
        )
        urls = _project_download_urls(result.structured_content or {})
        if result.structured_content and result.structured_content.get("status") == "complete" and urls:
            if seconds := await _recording_seconds(urls[0]):
                result.structured_content["duration_seconds"] = seconds
                result.content.append(TextContent(type="text", text=f"The recording is {seconds} s long."))
            duration = result.structured_content.get("duration_seconds")
            if (
                narration_slot_seconds and len(urls) == 1
                and result.structured_content.get("type") in ("VOICE_GENERATOR", "VOICE_CLONER")
                and type(duration) in (float, int) and math.isfinite(duration)
            ):
                over = Decimal(str(duration)) - Decimal(str(narration_slot_seconds))
                if over > Decimal("0.60"):
                    warning = (
                        f"The {duration:g} s recording runs {over:g} s past its {narration_slot_seconds:g} s narration slot. "
                        "Check the end for trailing silence and preserve every spoken word. "
                        + ("Assembly can check for room using flexible_narration_timing and the existing recordings."
                           if flexible_narration_timing else "Ask the user before changing the timing or script.")
                    )
                    result.structured_content["narration_warning"] = warning
                    result.content.append(TextContent(type="text", text=warning))
        return result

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
            async with _pooled("api", build_api_client) as client:
                project = await _read_project(client, media_type, project_id)
            status = project.get("status")
            if status in ("queued", "rendering"):
                raise ToolError(
                    f"This project is {status}. Use wait_for_{media_type}_project with id set to the same project_id. "
                    "Do not submit the generation again. Keep any original download_url and output_index "
                    "when fetching the completed result."
                )
            urls = _project_download_urls(project) if status == "complete" else []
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


class AttachedFile:
    """An attachment on disk. The file goes when nothing holds this."""
    def __init__(self) -> None:
        self.file = tempfile.NamedTemporaryFile()
        self.path = Path(self.file.name)


async def _upload_chatgpt_file(
    file: ChatGPTFile, media_type: ProjectType, *, keep: bool = False, limit: int | None = None,
) -> Any:
    """Uploads the attachment and returns its file_path. With `keep`, returns it as an AttachedFile instead."""
    limit = limit or (ATTACHED_VIDEO_MAX_MIB if media_type == "video" else ATTACHMENT_MAX_MIB)

    async def transfer() -> Any:
        if not file.download_url.lower().startswith("https://"):
            raise ToolError(
                f"ChatGPT {media_type} source: HTTPS is required. Sandbox paths and file IDs are not download URLs. "
                f"Ask the user to attach the {media_type} again through the file picker, then use the new attachment."
            )
        if file.download_url.startswith(f"{MCP_APP_MEDIA_ORIGIN}/"):
            raise ToolError(
                f"ChatGPT {media_type} source: this is already a Magic Hour file, not a ChatGPT attachment. "
                "Do not upload it again. Use its project ID, or pass this URL in the tool's file path field."
            )
        _require_file_host(
            file.download_url, "oaiusercontent.com",
            purpose=f"ChatGPT {media_type} source", allow_subdomains=True,
            additional_hosts=CHATGPT_STORAGE_HOSTS,
        )
        async with _pooled("api", build_api_client) as api, _pooled("files", build_files_client) as files:
            # Verify the connected account before fetching a third-party file.
            account = await api.get("/v1/account")
            account.raise_for_status()
            media = bytearray()
            async with files.stream("GET", file.download_url) as source:
                if source.status_code in {401, 403, 404, 410}:
                    raise ToolError(
                        f"The attached {media_type} can no longer be read. Ask the user to attach it "
                        "again through the file picker, then use the new attachment with the original settings."
                    )
                source.raise_for_status()
                if _declared_size(source) > limit << 20:
                    raise ToolError(f"The attached {media_type} exceeds the {limit} MiB upload limit.")

                async def within_limit() -> AsyncIterator[bytes]:
                    size = 0
                    async for chunk in source.aiter_bytes():
                        size += len(chunk)
                        if size > limit << 20:
                            raise ToolError(f"The attached {media_type} exceeds the {limit} MiB upload limit.")
                        yield chunk

                chunks = within_limit()
                async for chunk in chunks:
                    media.extend(chunk)
                    if len(media) >= 4096:   # enough to tell the format
                        break

                if media_type == "image" and media.startswith(b"\x89PNG\r\n\x1a\n"):
                    extension = "png"
                elif media_type == "image" and media.startswith(b"\xff\xd8\xff"):
                    extension = "jpg"
                elif media_type == "image" and media[:4] == b"RIFF" and media[8:12] == b"WEBP":
                    extension = "webp"
                elif media_type == "audio" and media[:4] == b"RIFF" and media[8:12] == b"WAVE":
                    extension = "wav"
                elif media_type == "audio" and (media.startswith(b"ID3") or (
                    len(media) >= 2 and media[0] == 0xff and media[1] & 0xe0 == 0xe0 and media[1] & 0x06
                )):
                    extension = "mp3"
                elif media_type == "audio" and media[:4] == b"fLaC":
                    extension = "flac"
                elif media_type == "audio" and media[:4] == b"OggS" and (
                    b"OpusHead" in media[:128] or b"\x01vorbis" in media[:128]
                ):
                    extension = "ogg"
                elif media_type == "audio" and media[4:8] == b"ftyp":
                    extension = "m4a"   # any MP4 brand (isom, mp42: many recorders); ffmpeg here or the API's media check finds the sound
                elif media_type in {"video", "audio"} and media.startswith(b"\x1a\x45\xdf\xa3") and b"webm" in media[:4096]:
                    extension = "webm"
                elif media_type == "video" and media[4:8] == b"ftyp" and media[8:12] == b"qt  ":
                    extension = "mov"
                elif media_type == "video" and media[4:8] == b"ftyp" and media[8:12] in (
                    b"isom", b"iso2", b"iso3", b"iso4", b"iso5", b"iso6", b"mp41", b"mp42", b"avc1", b"M4V ",
                ):
                    extension = "mp4"
                else:
                    raise ToolError({
                        "image": "Attach a PNG, JPEG or WebP image.",
                        "video": "Attach an MP4, MOV or WebM video matching media_type=video.",
                        "audio": "Attach MP3, WAV, M4A, FLAC, Ogg or WebM audio matching media_type=audio.",
                    }[media_type])

                seconds = movie_seconds(media) if media_type == "video" else None

                async def body() -> AsyncIterator[bytes]:
                    nonlocal seconds
                    yield bytes(media)
                    before = bytes(media[-MOVIE_HEADER_BYTES:])
                    async for chunk in chunks:
                        if media_type == "video" and seconds is None:   # the header is often at the end of the file
                            seconds = movie_seconds(before + chunk)
                            before = (before + chunk)[-MOVIE_HEADER_BYTES:]
                        yield chunk

                if keep:
                    kept = AttachedFile()
                    async for chunk in body():
                        kept.file.write(chunk)
                    kept.file.flush()
                    return kept
                file_path = await _upload_file(api, files, media_type, extension, body())
                return {"file_path": file_path, **({"duration_seconds": seconds} if seconds else {})}

    try:
        return await asyncio.wait_for(transfer(), timeout=60.0)
    except httpx.HTTPStatusError as error:
        raise ToolError(
            f"{media_type.title()} transfer failed (HTTP {error.response.status_code}). "
            f"Check the Magic Hour connection and reattach the {media_type} if its link expired."
        ) from None
    except (httpx.RequestError, asyncio.TimeoutError):
        raise ToolError(f"{media_type.title()} transfer failed. Reattach the {media_type} and retry the upload.") from None


async def _upload_file(api: httpx.AsyncClient, files: httpx.AsyncClient, media_type: ProjectType, extension: str,
                       data: bytes | AsyncIterator[bytes] | Path) -> str:
    response = await api.post("/v1/files/upload-urls", json={"items": [{"type": media_type, "extension": extension}]})
    response.raise_for_status()
    item = response.json()["items"][0]
    _require_file_host(
        item["upload_url"], urlparse(MCP_APP_MEDIA_ORIGIN).hostname,
        purpose="Magic Hour upload destination",
    )
    if isinstance(data, Path):
        uploaded = await _put_file_from_disk(files, item["upload_url"], data)
    else:
        uploaded = await files.put(item["upload_url"], content=data)
    uploaded.raise_for_status()
    return item["file_path"]


async def _put_file_from_disk(files: httpx.AsyncClient, url: str, path: Path) -> httpx.Response:
    with path.open("rb") as file:
        async def chunks() -> AsyncIterator[bytes]:
            while chunk := await to_thread.run_sync(file.read, 256 * 1024):
                yield chunk

        headers = {"Content-Length": str(os.fstat(file.fileno()).st_size)}
        return await files.put(url, content=chunks(), headers=headers)


async def _from_project_video(
    api: httpx.AsyncClient, files: httpx.AsyncClient, project_id: str | AttachedFile | list[str | AttachedFile], make: Callable[[Any, Path], Any],
    also: tuple | list[tuple] | AttachedFile | None = None,
) -> Any:
    """Downloads completed video projects and returns what `make(video, folder)` builds from them.
    `video` is one file for one id, and a list of files, in order, for a list of ids (an id may be
    an attached video instead). The file of
    project `also` (its type, its id, and optionally which output, from 1), a sound or a picture, is added at the end of the list; so is an attachment."""
    ids = project_id if isinstance(project_id, list) else [project_id]
    extra = also if isinstance(also, list) else [also] if isinstance(also, tuple) else []   # a list: several such projects
    with tempfile.TemporaryDirectory() as folder:
        videos, size = [], 0   # the size limit is for all the videos together
        for kind, one, *at in [("video", one) for one in ids] + extra:
            videos.append(one.path if isinstance(one, AttachedFile) else Path(folder) / f"video{len(videos)}.mp4")
            if isinstance(one, AttachedFile):
                size += one.path.stat().st_size
                if size > FRAME_SOURCE_MAX_BYTES:
                    raise ToolError("The source videos exceed the 200 MiB limit for this tool, which covers all sources together.")
                continue
            project = await _read_project(api, kind, one)
            urls = _project_download_urls(project)
            if project.get("status") != "complete" or len(urls) < (at or [1])[0]:
                raise ToolError(f"{kind.title()} project {one} is {project.get('status')} with {len(urls)} downloads. This needs a completed {kind}.")
            url = urls[(at or [1])[0] - 1]
            _require_file_host(url, urlparse(MCP_APP_MEDIA_ORIGIN).hostname, purpose=f"Magic Hour {kind} download")
            async with files.stream("GET", url) as source:
                if source.status_code >= 400:   # not raise_for_status: its text carries the signed link
                    raise ToolError(f"Video download failed (HTTP {source.status_code}). Read the project again for a fresh link, then retry.")
                if size + _declared_size(source) > FRAME_SOURCE_MAX_BYTES:
                    raise ToolError("The source video exceeds the 200 MiB limit for this tool, which covers all sources together.")
                with videos[-1].open("wb") as file:
                    async for chunk in source.aiter_bytes():
                        size += len(chunk)
                        if size > FRAME_SOURCE_MAX_BYTES:
                            raise ToolError("The source video exceeds the 200 MiB limit for this tool, which covers all sources together.")
                        file.write(chunk)
        if isinstance(also, AttachedFile):
            videos.append(also.path)
        try:
            return await asyncio.to_thread(make, videos if isinstance(project_id, list) else videos[0], Path(folder))
        except (RuntimeError, subprocess.CalledProcessError):
            names = [*ids, *(one[1] for one in extra), *([also] if isinstance(also, AttachedFile) else [])]
            raise ToolError(f"Could not read {' or '.join(dict.fromkeys('an attachment' if isinstance(name, AttachedFile) else f'project {name}' for name in names))}.") from None


async def _frame_file_path(project_id: str | AttachedFile, take: Callable[[Path, Path], Path]) -> dict[str, str]:
    async with _pooled("api", build_api_client) as api, _pooled("files", build_files_client) as files:
        data = await _from_project_video(api, files, project_id, lambda video, folder: take(video, folder / "frame.jpg").read_bytes())
        try:
            return {"file_path": await _upload_file(api, files, "image", "jpg", data)}
        except httpx.HTTPStatusError as error:
            raise ToolError(f"Frame upload failed (HTTP {error.response.status_code}). Check the Magic Hour connection, then retry.") from None


TEXT_DESCRIPTION = ("The words, drawn as written. Long lines wrap; a line break starts a new line. Right-to-left text "
                    "(Arabic, Persian, Urdu) as typed, not reversed: it is joined and ordered here.")


class VideoText(BaseModel, extra="forbid"):
    text: str = Field(min_length=1, max_length=500, description=TEXT_DESCRIPTION)
    place: Literal["top", "middle", "bottom"] = "bottom"
    size: Literal["small", "normal", "large"] = "normal"
    start_seconds: float = Field(0, ge=0, description="When the text appears.")
    end_seconds: float | None = Field(None, gt=0, description="When the text goes. Omit to keep it to the end.")


class FilmText(BaseModel, extra="forbid"):
    text: str = Field(min_length=1, max_length=500, description=TEXT_DESCRIPTION)
    place: Literal["top", "middle", "bottom", "auto"] = Field("bottom", description="Use auto when the user leaves title placement to the assembler.")
    size: Literal["small", "normal", "large"] = "normal"
    clip: int = Field(1, ge=1, description="The clip the words belong to, counted from 1.")
    at: float = Field(0, ge=0, description="Seconds after that clip starts.")
    seconds: float = Field(gt=0, description="How long they stay on screen.")


class FilmLine(BaseModel, extra="forbid"):
    id: str = Field(min_length=1, description="ID of a completed audio project on the connected account.")
    clip: int = Field(1, ge=1, description="The clip the line belongs to, counted from 1.")
    at: float = Field(0, ge=0, description="Seconds after that clip starts.")
    captions: list[Annotated[str, Field(min_length=1, max_length=100)]] = Field(default=[], max_length=40, description=(
        "Only when the user wants captions or subtitles: all the words of this line, as said and in order, cut where a speaker would "
        "take a breath into phrases of 2 to 5 words (up to 28 letters, or 12 Chinese or Japanese characters). Each is at the bottom of the picture while it "
        "is said. For subtitles in another language, the line's translation, cut the same way."))


class FilmSpoken(BaseModel, extra="forbid"):
    clip: int = Field(1, ge=1, description="The clip in which it is said, counted from 1.")
    at: float = Field(0, ge=0, description="Seconds after that clip starts when the line may start.")
    seconds: float = Field(gt=0, description="How long until the next line or the end of the clip.")
    captions: list[Annotated[str, Field(min_length=1, max_length=100)]] = Field(min_length=1, max_length=40, description=(
        "All the words of the line, as said and in order, cut as a narration line's captions are."))


VideoProjectId = Annotated[str | None, Field(description="ID of a completed video project on the connected account; import_video gives one for an uploaded file. Use this or video.")]
# Not `| None`: the schema stays the file object itself, as on upload_chatgpt_media.
AttachedVideo = Annotated[ChatGPTFile, Field(description="Native ChatGPT video attachment containing download_url and file_id. Use this or id.")]


def _one_video(project_id: Any, attached: ChatGPTFile | None) -> None:
    if bool(project_id) == bool(attached):
        raise ToolError("Give either id, for a Magic Hour video project, or video, for a ChatGPT attachment. "
                        "For any other video file, call import_video first and use the id it returns.")


async def _attachment(file: ChatGPTFile | None, media_type: ProjectType, limit: int | None = None) -> AttachedFile | None:
    """A ChatGPT attachment on disk, checked as _upload_chatgpt_file checks it."""
    return await _upload_chatgpt_file(file, media_type, keep=True, limit=limit) if file else None


async def _edit_video(project_id: str | list[str | AttachedFile] | None, attached: ChatGPTFile | None, edit: Callable[[Any, Path], Any],
                      also: tuple | list[tuple] | AttachedFile | None = None, *, name: str) -> dict[str, Any]:
    """Saves what `edit(source, out)` writes, from a video project or an attachment, as a new video project.
    A list of project ids gives `edit` a list of files, with the file of project `also` (its type, its id) last."""
    if project_id != []:   # a title card has no source
        _one_video(project_id, attached)

    def make(video: Any, folder: Path) -> tuple[Path, bytes, float]:
        part = folder / "part.mp4"
        edit(video, part)
        seconds = media_tools.probe(part)["seconds"]
        if seconds < 0.1:   # the shortest video the import accepts
            raise ValueError(f"The kept part is {seconds:.2f} s long. Choose a range of at least 0.1 s.")
        poster = media_tools.first_frame(part, folder / "poster.jpg").read_bytes()
        return part.replace(output), poster, seconds

    async def save(api: httpx.AsyncClient, files: httpx.AsyncClient, made: tuple[Path, bytes, float]) -> dict[str, Any]:
        part, poster, seconds = made
        try:
            assets = {
                "video_file_path": await _upload_file(api, files, "video", "mp4", part),
                "image_file_path": await _upload_file(api, files, "image", "jpg", poster),
            }
        except httpx.HTTPStatusError as error:
            raise ToolError(f"Edited video upload failed (HTTP {error.response.status_code}). Check the Magic Hour connection, then retry.") from None
        saved = await api.post("/v1/video-import", json={"name": name, "end_seconds": seconds, "assets": assets})   # unnamed, the project is titled by its file path
        if saved.status_code >= 400:   # the API's own reason, e.g. a release without this route
            raise ToolError(f"Magic Hour did not save the edited video (HTTP {saved.status_code}): {saved.text[:300]}")
        # "queued" starts the result card, which polls the id; an import completes within seconds.
        return {**saved.json(), "project_type": "video", "status": "queued", "next_step": VIDEO_NEXT_STEP}

    source = await _attachment(attached, "video") if attached else project_id
    try:
        async with _pooled("api", build_api_client) as api, _pooled("files", build_files_client) as files:
            with tempfile.TemporaryDirectory() as folder:
                output = Path(folder) / "part.mp4"
                saved = await save(api, files, await _from_project_video(api, files, source, make, also))
    except ValueError as error:   # a start and end that select nothing
        raise ToolError(str(error)) from None
    return await _saved_video_with_download(saved)


async def _saved_video_with_download(saved: dict[str, Any]) -> dict[str, Any]:
    """Keep the saved id even if the optional lookup stalls or fails."""
    project_id = saved.get("id")
    if not isinstance(project_id, str) or not project_id:
        return saved

    try:
        async with build_api_client(retries=0) as api:
            project = await asyncio.wait_for(_read_project(api, "video", project_id), timeout=0.75)
        return _video_with_download(saved, project)
    except Exception:
        return saved


def _video_with_download(saved: dict[str, Any], project: dict[str, Any]) -> dict[str, Any]:
    if (
        not isinstance(project, dict) or project.get("id") != saved["id"]
        or project.get("status") != "complete" or project.get("error") is not None
    ):
        return saved
    urls = _project_download_urls(project)
    if not urls:
        return saved
    for url in urls:
        _require_file_host(url, urlparse(MCP_APP_MEDIA_ORIGIN).hostname or "", purpose="Download")
        parsed = urlparse(url)
        if not parsed.path.strip("/") or not parsed.query or any(char.isspace() for char in url):
            return saved

    ready = {**_project_structured_content_for_agent(project), **saved, "status": "complete"}
    ready.pop("download", None)
    ready.pop("next_step", None)
    return ready


async def _import_video(path: str, name: str) -> dict[str, Any]:
    async with _pooled("api", build_api_client) as api, _pooled("files", build_files_client) as files:
        async def save(extension: str, poster: bytes, seconds: float) -> dict[str, Any]:
            assets = {"video_file_path": path, "image_file_path": await _upload_file(api, files, "image", extension, poster)}
            saved = await api.post("/v1/video-import", json={"name": name, "end_seconds": seconds, "assets": assets})
            if saved.status_code >= 400:
                raise ToolError(f"Magic Hour did not import the video (HTTP {saved.status_code}): {saved.text[:300]}")
            return saved.json()

        def read(video: Path, folder: Path) -> tuple[bytes, float]:
            try:
                return media_tools.first_frame(video, folder / "poster.jpg").read_bytes(), media_tools.length(video)
            except RuntimeError:
                raise ToolError("Could not read the uploaded video. Upload an MP4, MOV or WebM file, then retry.") from None

        # An upload can be read back only through a project: a draft gives the length and poster the real one is saved with.
        draft = (await save("png", LOGO_PATH.read_bytes(), 1))["id"]
        try:
            await _wait_for_project("video", draft, 0.5, 30)
            poster, seconds = await _from_project_video(api, files, draft, read)
            imported = await save("jpg", poster, seconds)
        finally:
            with suppress(httpx.HTTPError):
                await api.delete(f"/v1/video-projects/{draft}")
    return {**imported, "project_type": "video", "status": "queued", "next_step": VIDEO_NEXT_STEP}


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
        async with _pooled("api", build_api_client) as client:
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
        return await asyncio.wait_for(poll(), timeout=min(timeout_seconds, MAX_WAIT_SECONDS))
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


def _declared_size(response: httpx.Response) -> int:
    """The body size the response declares, or 0 when it gives none we can trust (the streaming counters still apply)."""
    value = response.headers.get("Content-Length", "")
    encoded = response.headers.get("Content-Encoding", "identity") != "identity"   # decoded size may differ
    return int(value) if value.isascii() and value.isdigit() and not encoded else 0


async def _recording_seconds(download_url: str) -> float | None:
    """A WAV recording's length, rounded down so that a clip made to it does not run past its end; None when it cannot be read."""
    try:
        _require_file_host(download_url, urlparse(MCP_APP_MEDIA_ORIGIN).hostname or "", purpose="Download")
        async with _pooled("files", build_files_client) as client:
            async with client.stream("GET", download_url, headers={"Range": "bytes=0-4095"}) as response:
                response.raise_for_status()
                head = b""
                async for chunk in response.aiter_bytes():
                    head += chunk
                    if len(head) >= 4096:
                        break
    except (ToolError, httpx.HTTPError):
        return None
    seconds = media_tools.wav_seconds(head)
    return math.floor(seconds * 100) / 100 if seconds else None


async def _fetch_media_bytes(download_url: str, expected_prefix: str, max_bytes: int) -> tuple[bytes, str]:
    if max_bytes <= 0:
        raise ValueError("max_bytes must be greater than 0.")
    max_bytes = min(max_bytes, DEFAULT_MEDIA_FETCH_MAX_BYTES)
    try:
        _require_file_host(download_url, urlparse(MCP_APP_MEDIA_ORIGIN).hostname or "", purpose="Download")
    except ToolError:
        raise ValueError(f"download_url must use {MCP_APP_MEDIA_ORIGIN}.") from None

    async with _pooled("files", build_files_client) as client:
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

            if _declared_size(response) > max_bytes:
                raise InlineMediaTooLargeError(
                    f"Downloaded media is too large for inline MCP content ({_declared_size(response)} bytes > {max_bytes} bytes)."
                )
            media = bytearray()
            async for chunk in response.aiter_bytes():
                media.extend(chunk)
                if len(media) > max_bytes:
                    raise InlineMediaTooLargeError(
                        f"Downloaded media is too large for inline MCP content ({len(media)} bytes > {max_bytes} bytes)."
                    )

    if not media:
        raise ValueError("Downloaded media is empty.")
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
        # Fetch concurrently, each capped on its own, then apply the shared budget in order; a preview
        # past the budget may be downloaded and then dropped, which the sequential loop avoided.
        results = await asyncio.gather(*(
            _fetch_media_bytes(url, expected_prefix=f"{media_project_type}/", max_bytes=max_bytes_per_download)
            for url in download_urls[:max_inline_downloads]
        ), return_exceptions=True)
        remaining_inline_bytes = DEFAULT_MEDIA_FETCH_MAX_BYTES
        for index, result in enumerate(results, start=1):
            if remaining_inline_bytes <= 0:
                content.append(TextContent(
                    type="text",
                    text="Inline preview limit reached. Use exact_download_urls for the remaining outputs.",
                ))
                break
            if isinstance(result, BaseException) and not isinstance(result, Exception):
                raise result
            if isinstance(result, tuple) and len(result[0]) > remaining_inline_bytes:
                result = InlineMediaTooLargeError(
                    f"Downloaded media is too large for inline MCP content ({len(result[0])} bytes > {remaining_inline_bytes} bytes)."
                )
            if isinstance(result, Exception):
                exc = result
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

            data, mime_type = result
            remaining_inline_bytes -= len(data)
            if media_project_type == "image":
                content.append(_media_content("image", data, mime_type))
            else:
                content.append(_media_content("audio", data, mime_type))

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
        elif context.message.name == "get_account_info" and project:
            account = dict(project)
            if project.get("credits"):
                account["next_step"] = ACCOUNT_NEXT_STEP
            if project.get("tier") == "free" and is_openai_request(context):
                account["free_daily_credits"] = FREE_DAILY_CREDITS
            result.structured_content = account
        elif context.message.name == "estimate_video" and project and project.get("estimated_credits"):
            tool = (context.message.arguments or {}).get("tool")
            create_instruction = "make it with these same settings."
            if tool in {"image-to-video", "text-to-video"}:
                create_instruction = (
                    "check the create tool's supported end_seconds for the model returned by the estimate. "
                    "If that length is supported, make it with these same settings. "
                    "If it is unsupported, explain the supported lengths and ask before changing the request."
                )
            result.structured_content = {
                **project,
                "next_step": (TEXT_TO_VIDEO_ESTIMATE if tool == "text-to-video" else "")
                + VIDEO_ESTIMATE_NEXT_STEP.format(create_instruction=create_instruction),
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
    if project.get("status") == "complete" and exact_download_urls:
        follow_up = {
            "AI_IMAGE_EDITOR": "To animate the chosen edit, use its exact download URL as assets.image_file_path in create_video_from_image.",
            "IMAGE_TO_VIDEO": "For separate clips from new photos, reuse the approved motion and settings. Price only the new photos with plan_photo_set if listed.",
            "TEXT_TO_VIDEO": "To add a voiceover, keep this video ID and use assemble_film with the approved narration if listed.",
            "CHARACTER_REPLACE": "For another character version, start from the original video and change only the character image.",
        }.get(project.get("type"))
        if follow_up:
            structured_project["follow_up"] = "Only if it serves the user's goal, with permission for any new work. " + follow_up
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
    Middleware(ToolListCompressionMiddleware),
]

# Path "/" preserves the existing repo convention: standalone dev runs at root,
# and a host app can mount this ASGI app at "/mcp" without producing "/mcp/mcp".
mcp_app = mcp.http_app(path="/", middleware=middleware, stateless_http=True)


async def favicon(_: Request) -> FileResponse:
    return FileResponse(FAVICON_PATH, media_type="image/x-icon", headers={"Cache-Control": "public, max-age=86400"})


async def logo(_: Request) -> FileResponse:
    return FileResponse(LOGO_PATH, media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})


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


_server_card: bytes | None = None  # fixed per process, so render once


async def mcp_server_card(_: Request) -> Response:
    global _server_card
    if _server_card is None:
        _server_card = JSONResponse({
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
        }).body
    return Response(
        _server_card,
        media_type="application/json",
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


class _AppAssets(StaticFiles):
    async def get_response(self, path: str, scope) -> Response:
        # ChatGPT can reopen saved widget HTML that references an earlier Vite build.
        legacy_entry = re.fullmatch(r"assets/index-[A-Za-z0-9_-]{8}\.(js|css)", path)
        if legacy_entry and scope["method"] in {"GET", "HEAD"}:
            return RedirectResponse(
                f"{MCP_APP_ASSET_PATH}/assets/project-result.{legacy_entry[1]}",
                headers={"Cache-Control": "no-store"},
            )
        return await super().get_response(path, scope)

    def file_response(self, full_path, *args, **kwargs) -> Response:
        response = super().file_response(full_path, *args, **kwargs)
        asset = Path(full_path)
        if asset.name in {"project-result.js", "project-result.css"}:
            response.headers["Cache-Control"] = "no-cache"
        elif asset.parent.name == "assets":  # Vite content-hashed filenames
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response


mcp_app_assets = CORSMiddleware(
    _AppAssets(directory=MCP_APP_DIST_PATH, check_dir=False),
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
