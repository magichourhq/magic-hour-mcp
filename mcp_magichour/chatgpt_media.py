from __future__ import annotations

import re
import weakref
from collections.abc import MutableMapping, MutableSequence
from copy import deepcopy
from typing import Any, Literal

from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_http_headers
from fastmcp.server.middleware import MiddlewareContext
from fastmcp.tools.base import Tool
from mcp.types import CallToolRequestParams
from pydantic import BaseModel, Field

ProjectType = Literal["video", "image", "audio"]
CHATGPT_CHECKOUT_TOOLS = frozenset({"checkout_create", "create_credit_checkout"})

# Each native attachment fills the corresponding field in the existing API request.
IMAGE_ASSET_FIELDS = {
    "detect_faces": {"image": "target_file_path"},
    "create_talking_photo": {"image": "image_file_path"},
    "create_spoken_ad_video": {"image": "image_file_path"},
    "create_video_from_audio": {"image": "image_file_path"},
    "replace_character_in_video": {"character_image": "image_file_path"},
    "swap_face_in_video": {"source_face": "image_file_path"},
    "create_video_from_image": {"image": "image_file_path", "last_frame": "end_image_file_path"},
    "restyle_video": {"first_frame": "initial_image_path"},
    "change_clothes_in_photo": {"person_image": "person_file_path", "garment_image": "garment_file_path"},
    "edit_face_in_photo": {"image": "image_file_path"},
    "edit_image": {"images": "image_file_paths"},
    "generate_headshot": {"image": "image_file_path"},
    "upscale_image": {"image": "image_file_path"},
    "place_person_in_scene": {"person_image": "person_file_path", "scene_image": "scene_file_path"},
    "swap_face_in_photo": {"source_face": "source_file_path", "target_image": "target_file_path"},
    "swap_head_in_photo": {"head_image": "head_file_path", "body_image": "body_file_path"},
    "remove_image_background": {"image": "image_file_path", "background_image": "background_image_file_path"},
    "colorize_photo": {"image": "image_file_path"},
}

VIDEO_ASSET_FIELDS = {
    "detect_faces": {"video": "target_file_path"},
    "edit_video": {"video": "video_file_path"},
    "translate_video": {"video": "video_file_path"},
    "upscale_video": {"video": "video_file_path"},
    "add_subtitles_to_video": {"video": "video_file_path"},
    "replace_character_in_video": {"video": "video_file_path"},
    "swap_face_in_video": {"video": "video_file_path"},
    "create_lip_sync_video": {"video": "video_file_path"},
    "restyle_video": {"video": "video_file_path"},
}
AUDIO_ASSET_FIELDS = {
    "create_talking_photo": {"audio": "audio_file_path"},
    "create_video_from_audio": {"audio": "audio_file_path"},
    "create_lip_sync_video": {"audio": "audio_file_path"},
    "ai_voice_cloner_create_audio": {"audio": "audio_file_path"},
}

ASSET_FIELDS: dict[ProjectType, dict[str, dict[str, str]]] = {
    "image": IMAGE_ASSET_FIELDS,
    "video": VIDEO_ASSET_FIELDS,
    "audio": AUDIO_ASSET_FIELDS,
}

# Reference indices are one-based within each media list. Existing file paths can
# appear alongside attachments without changing the order of named references.
REFERENCE_GROUPS: dict[str, tuple[tuple[str, ...], str, dict[ProjectType, tuple[str, int]]]] = {
    "edit_video": (("references",), "file_path", {"image": ("reference_images", 10)}),
    "create_video_from_text": (
        ("references",),
        "file_path",
        {"image": ("reference_images", 30), "video": ("reference_videos", 10), "audio": ("reference_audio", 10)},
    ),
    "swap_face_in_video": (("assets", "face_mappings"), "new_face", {"image": ("replacement_faces", 5)}),
    "swap_face_in_photo": (("assets", "face_mappings"), "new_face", {"image": ("replacement_faces", 5)}),
}

ATTACHMENT_GUIDANCE = (
    " Use the named attachment fields first for ChatGPT files. Ask which file goes where "
    "if their roles are unclear. If a file fails, ask the user to attach it again "
    "and keep the requested settings."
)

# The API needs start_seconds and video_source here. The rest of the call already says both.
VIDEO_SOURCE_TOOLS = frozenset({"swap_face_in_video", "create_lip_sync_video", "restyle_video"})


# Version 0 of an MP4 or MOV movie header has 4-byte dates and length, version 1 has 8-byte ones.
_MOVIE_HEADER = re.compile(rb"moov.{4}mvhd(?:\x00.{11}(.{4})(.{4})|\x01.{19}(.{4})(.{8}))", re.DOTALL)
MOVIE_HEADER_BYTES = 44


def movie_seconds(data: bytes) -> float | None:
    """The length an MP4 or MOV states, if `data` holds its movie header. Rounded down, so it is safe as an end time."""
    if not (header := _MOVIE_HEADER.search(data)):
        return None
    scale, length = (int.from_bytes(part, "big") for part in header.groups() if part is not None)
    return length * 100 // scale / 100 if scale and length else None


class ChatGPTFile(BaseModel):
    download_url: str = Field(min_length=1, description="Exact HTTPS download URL supplied for the native ChatGPT attachment, including its signed query.")
    file_id: str = Field(min_length=1, description="Native ChatGPT file identifier paired with download_url; not a local filesystem path.")
    mime_type: str = Field(default="", description="Attachment MIME type, when supplied by ChatGPT.")
    file_name: str = Field(default="", description="Original attachment filename, when supplied by ChatGPT.")


def is_chatgpt_request(context: MiddlewareContext[Any] | CallToolRequestParams) -> bool:
    if isinstance(context, CallToolRequestParams):
        request = context
    else:
        request = context.fastmcp_context.request_context if context.fastmcp_context else None
    meta = request.meta.model_dump() if request and request.meta else {}
    return isinstance(meta.get("openai/session"), str) and bool(meta["openai/session"])


def is_openai_request(context: MiddlewareContext[Any] | CallToolRequestParams) -> bool:
    # The shared OpenAI proxy can omit ChatGPT session metadata during discovery.
    return is_chatgpt_request(context) or bool(re.fullmatch(r"openai-mcp/\S+", get_http_headers().get("user-agent", "")))


# voices_list gives names only, 20 at a time, so a small shop's film was read by the voice of a commercial. Of the first 96 voices, a
# listener who knew nothing about them heard these twice as a person talking and the ones in the last sentence twice as an announcer.
VOICES = (
    "Voices that sound like a person talking: American women cv-0076, cv-0028, cv-0042, cv-0084 (20s), cv-0063 (30); American men cv-0077, cv-0006, "
    "cv-0008 (30); Northern English man cv-0096; Australian women cv-0067, cv-0082, Australian men cv-0012, cv-0039; Nigerian man cv-0020, "
    "Nigerian woman cv-0059; Indian woman cv-0011; for Spanish, women cv-0058 (Spain), cv-0078, cv-0046 (Latin America), man cv-0092 (Spain). "
    "Announcers, only for a trailer or a commercial that must sound like one: cv-0002, cv-0014, cv-0031, cv-0038, cv-0090, cv-0098.")


def takes_no_attachments() -> bool:
    # Every other client keeps the fields. Codex lists tools under its own name and does send files.
    return get_http_headers().get("user-agent", "").startswith(("Claude-User", "claude-code/", "Cursor/"))


_CURATED_VOICE_TOOLS: dict[int, tuple[weakref.ref[Tool], dict[str, Any], Tool]] = {}


_COMPACT_VOICE_TOOLS: dict[int, tuple[weakref.ref[Tool], dict[str, Any], Tool]] = {}


def _evict_compact_voice_tool(ref: weakref.ref[Tool], tool_id: int) -> None:
    cached = _COMPACT_VOICE_TOOLS.get(tool_id)
    if cached is not None and cached[0] is ref:
        _COMPACT_VOICE_TOOLS.pop(tool_id, None)


def without_inline_voice_enum(tool: Tool) -> Tool:
    if tool.name != "ai_voice_generator_create_audio":
        return tool
    tool_id = id(tool)
    cached = _COMPACT_VOICE_TOOLS.get(tool_id)
    if cached is not None and cached[0]() is tool and cached[1] is tool.parameters:
        return cached[2]
    parameters = deepcopy(tool.parameters)
    voice = parameters.get("properties", {}).get("style", {}).get("properties", {}).get("voice_name")
    if not isinstance(voice, dict) or "enum" not in voice:
        return tool
    voice.pop("enum", None)
    # Hosts mostly took the first voice listed for every speaker.
    voice["description"] = (
        "Voice ID for speech synthesis. Call voices_list to discover available voice IDs and previews. Pick the voice that best "
        "matches the person or character who speaks. Do not take the first voice listed as a default. " + VOICES)
    compact = tool.model_copy(update={"parameters": parameters})
    try:
        ref = weakref.ref(tool, lambda r, key=tool_id: _evict_compact_voice_tool(r, key))
    except TypeError:
        return compact
    _COMPACT_VOICE_TOOLS[tool_id] = (ref, tool.parameters, compact)
    return compact


def _evict_curated_voice_tool(ref: weakref.ref[Tool], tool_id: int) -> None:
    cached = _CURATED_VOICE_TOOLS.get(tool_id)
    if cached is not None and cached[0] is ref:
        _CURATED_VOICE_TOOLS.pop(tool_id, None)


def with_curated_voices(tool: Tool, context: MiddlewareContext[Any] | CallToolRequestParams) -> Tool:
    if tool.name != "ai_voice_generator_create_audio" or not is_openai_request(context):
        return tool
    tool_id = id(tool)
    cached = _CURATED_VOICE_TOOLS.get(tool_id)
    if cached is not None and cached[0]() is tool and cached[1] is tool.parameters:
        return cached[2]
    # Discovery and call validation share the schema. Keep the original for other clients.
    parameters = deepcopy(tool.parameters)
    style = parameters["properties"]["style"]
    voice = style["properties"]["voice_name"]
    voice["enum"] = [name for name in voice["enum"] if name.startswith("cv-")]
    voice["description"] = (
        "Choose a curated voice ID from the listed cv- presets: the one that best matches who speaks "
        "(voices_list gives each voice's name and a preview). Do not take the first voice listed as a default. " + VOICES)
    if voice["enum"]:
        voice["example"] = voice["enum"][0]
        if "example" in style:
            style["example"]["voice_name"] = voice["example"]
    else:
        voice.pop("example", None)
        style.pop("example", None)
    curated = tool.model_copy(update={"parameters": parameters})
    try:
        ref = weakref.ref(tool, lambda r, key=tool_id: _evict_curated_voice_tool(r, key))
    except TypeError:
        return curated
    _CURATED_VOICE_TOOLS[tool_id] = (ref, tool.parameters, curated)
    return curated


def attachment_fields(tool_name: str) -> list[str]:
    if tool_name == "upload_chatgpt_image":
        return ["image"]
    if tool_name == "add_picture_to_video":
        return ["video", "image"]
    if tool_name == "upload_chatgpt_media":
        return ["file"]
    if tool_name == "add_sound_to_video":
        return ["video", "audio"]
    if tool_name == "join_videos":
        return ["videos"]
    if tool_name == "assemble_film":
        return ["music"]
    if tool_name in {"trim_video", "reframe_video", "add_text_to_video", "adjust_video_colors", "get_first_frame", "get_last_frame", "look_at_video"}:
        return ["video"]
    names = [name for tools in ASSET_FIELDS.values() for name in tools.get(tool_name, {})]
    if reference := REFERENCE_GROUPS.get(tool_name):
        names.extend(name for name, _ in reference[2].values())
    return names


_SAVED_PATH = re.compile(r"(api-assets|user-assets|saved-items)/|https://[a-z]+\.magichour\.ai/")


def is_saved_path(value: object) -> bool:
    return isinstance(value, str) and _SAVED_PATH.match(value) is not None


def _is_readable(value: object) -> bool:
    paths = value if isinstance(value, list) else [value]
    return any(is_saved_path(path) or isinstance(path, str) and path.startswith(("https://", "http://")) for path in paths)


def use_saved_paths(tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Moves Magic Hour paths sent in attachment fields to the path fields for the same input."""
    args = deepcopy(arguments)
    assets = args.get("assets", {})
    if not isinstance(assets, dict):
        return arguments
    for tools in ASSET_FIELDS.values():
        for name, field in tools.get(tool_name, {}).items():
            value = args.get(name)
            if value is None or _is_readable(assets.get(field)):
                continue
            if value and all(is_saved_path(item) for item in (value if isinstance(value, list) else [value])):
                assets[field] = args.pop(name)
                args["assets"] = assets
            else:
                assets.pop(field, None)   # a chat path or file name for the attached file

    if reference := REFERENCE_GROUPS.get(tool_name):
        group_path, file_field, reference_fields = reference
        entries = (args if len(group_path) == 1 else assets).get(group_path[-1])
        if not isinstance(entries, list) or not all(isinstance(entry, dict) for entry in entries):
            return args
        for media_type, (name, _) in reference_fields.items():
            files, index = args.get(name), f"{media_type}_index"
            if not isinstance(files, list) or not any(is_saved_path(file) for file in files):
                continue
            if {entry[index] for entry in entries if type(entry.get(index)) is int} != set(range(1, len(files) + 1)):
                continue
            attached = [i for i, file in enumerate(files, 1) if not is_saved_path(file)]
            for entry in entries:
                position = entry.get(index)
                if position in attached:
                    entry[index] = attached.index(position) + 1
                elif position is not None and file_field not in entry:
                    entry[file_field] = files[entry.pop(index) - 1]
            args[name] = [files[i - 1] for i in attached]
            if not attached:
                del args[name]
    return args


def upload_first(tool_name: str, name: str) -> str | None:
    """The upload call that takes this attachment, for a tool that accepts the path it returns."""
    media_types = [media_type for media_type, tools in ASSET_FIELDS.items() if name in tools.get(tool_name, {})]
    if reference := REFERENCE_GROUPS.get(tool_name):
        media_types += [media_type for media_type, (field, _) in reference[2].items() if field == name]
    if not media_types:
        return None
    if media_types[0] == "image":
        return "upload_chatgpt_image(image=<the attachment>)"
    return f"upload_chatgpt_media(file=<the attachment>, media_type='{media_types[0]}')"


def _file_schema(description: str, max_items: int | None = None) -> dict[str, Any]:
    file = {**ChatGPTFile.model_json_schema(), "additionalProperties": False}
    if max_items is None:
        return {**file, "description": description}
    return {"type": "array", "items": file, "minItems": 1, "maxItems": max_items, "description": description}


def _apply_file_rules(schema: dict[str, Any], rules: dict[str, Any]) -> None:
    # Some clients render only the branches of anyOf, allOf or oneOf and lose
    # sibling fields. Tool arguments and reference entries already require
    # objects, so this condition keeps the same checks and the fields visible.
    if "anyOf" in rules or "allOf" in rules or "oneOf" in rules:
        rules = {"if": {"type": "object"}, "then": rules}
    schema.update(rules)


def add_chatgpt_media_inputs(tool: Tool) -> None:
    schema = tool.parameters
    properties = schema.get("properties", {})
    assets = properties.get("assets", {})
    asset_properties = assets.get("properties", {})
    attachment_names = []
    asset_alternatives: dict[str, list[str]] = {}
    alternatives = []

    if tool.name in VIDEO_SOURCE_TOOLS:
        schema["required"].remove("start_seconds")
        properties["start_seconds"]["default"] = 0
        assets["required"].remove("video_source")
        asset_properties["video_source"]["description"] = "Omit: it follows from the video or youtube_url you send."
        alternatives.append({"anyOf": [
            {"required": ["video"]},
            *({"required": ["assets"], "properties": {"assets": {"required": [field]}}}
              for field in ("video_file_path", "youtube_url")),
        ]})

    for media_type, tools in ASSET_FIELDS.items():
        for name, field in tools.get(tool.name, {}).items():
            if field not in asset_properties:
                continue
            asset = asset_properties[field]
            max_items = asset["maxItems"] if asset.get("type") == "array" else None
            description = f"Attach the {name.replace('_', ' ')} from ChatGPT for this input."
            if tool.name == "create_video_from_image" and name == "image":
                description = "The ChatGPT photo to use as the video's first frame."
            if max_items is not None:
                description += " Keep the files in the order the user requested."
            source = f"{media_type}_source"
            if source in assets.get("required", []):
                description += f" Set assets.{source} to file."
            properties[name] = _file_schema(description, max_items)
            attachment_names.append(name)
            asset_alternatives.setdefault(field, []).append(name)

    for field, names in asset_alternatives.items():
        asset = asset_properties[field]
        asset["description"] = (
            f"For a file attached in ChatGPT, use {' or '.join(f'`{name}`' for name in names)} instead: chat paths such "
            f"as /mnt/data/... are refused. {asset.get('description', '')}"
        )
        if field in assets.get("required", []):
            assets["required"].remove(field)
            stored = {"required": ["assets"], "properties": {"assets": {"required": [field]}}}
            if tool.name == "create_video_from_image":
                # Some clients expose only the root anyOf branches, dropping end_seconds and style.
                alternatives.append({"if": {"required": names}, "else": stored})
                continue
            alternatives.append({"anyOf": [
                *({"required": [name]} for name in names),
                stored,
            ]})

    if attachment_names and not assets.get("required"):
        assets.pop("required", None)
        if "assets" in schema.get("required", []):
            schema["required"].remove("assets")
            if not alternatives:
                alternatives.append({"anyOf": [
                    {"required": ["assets"]},
                    *({"required": [name]} for name in attachment_names),
                ]})

    if reference := REFERENCE_GROUPS.get(tool.name):
        group_path, file_field, reference_fields = reference
        group = properties.get(group_path[0], {})
        if len(group_path) == 2:
            group = group.get("properties", {}).get(group_path[1], {})
        item = group.get("items", {})
        if file_field in item.get("required", []):
            item["required"].remove(file_field)
            sources = [{"required": [file_field]}]
            for media_type, (name, limit) in reference_fields.items():
                max_items = min(group["maxItems"], limit)
                index = f"{media_type}_index"
                properties[name] = _file_schema(
                    f"Attached {media_type} files. Set {index} in each matching entry to its position in this list, starting at 1.",
                    max_items,
                )
                item["properties"][index] = {
                    "type": "integer", "minimum": 1, "maximum": max_items,
                    "description": f"Position in {name}, starting at 1. Use exactly one attachment index or {file_field}.",
                }
                sources.append({"required": [index]})
                attachment_names.append(name)
            _apply_file_rules(item, {"oneOf": sources})

    if "source_face" in attachment_names:
        # Both swap endpoints default to all-faces. Mappings only supply the replacement in individual-faces mode.
        source = IMAGE_ASSET_FIELDS[tool.name]["source_face"]
        individual = {"required": ["face_swap_mode"], "properties": {"face_swap_mode": {"const": "individual-faces"}}}
        mappings = {"required": ["face_mappings"], "properties": {"face_mappings": {"minItems": 1}}}
        alternatives.append({
            "if": {"required": ["assets"], "properties": {"assets": individual}},
            "then": {"properties": {"assets": mappings}},
            "else": {
                "if": {"required": ["source_face"]},
                "else": {"required": ["assets"], "properties": {"assets": {"required": [source]}}},
            },
        })

    if alternatives:
        rules = alternatives[0] if len(alternatives) == 1 else {"allOf": alternatives}
        _apply_file_rules(schema, rules)

    if attachment_names:
        if schema.get("required") == []:
            del schema["required"]
        tool.meta = {**(tool.meta or {}), "openai/fileParams": attachment_names}
        tool.description = (tool.description or "") + ATTACHMENT_GUIDANCE


def without_attachment_fields(tool: Tool) -> Tool:
    names = (tool.meta or {}).get("openai/fileParams")
    if not names:
        return tool
    return tool.model_copy(update={
        "parameters": _without_fields(tool.parameters, {*names, "image_index", "video_index", "audio_index"}),
        "description": (tool.description or "").replace(ATTACHMENT_GUIDANCE, ""),
    })


def _without_fields(schema: Any, gone: set[str]) -> Any:
    if isinstance(schema, list):
        # A rule such as "an attached file or a saved path" keeps the choices that are left.
        return [_without_fields(item, gone) for item in schema
                if not (isinstance(item, dict) and gone.intersection(item.get("required", ())))]
    if not isinstance(schema, dict):
        return schema
    if gone.intersection(schema.get("if", {}).get("required", ())):
        # "Unless a file is attached, send a saved path" now always applies.
        schema = {**schema, "if": {"type": "object"}, "then": schema["else"]}
        del schema["else"]
    return {
        key: {name: _without_fields(field, gone) for name, field in value.items() if name not in gone}
        if key == "properties" else _without_fields(value, gone)
        for key, value in schema.items()
    }


def fill_video_source(arguments: dict[str, Any]) -> dict[str, Any]:
    assets = arguments.get("assets", {})
    from_file = "video" in arguments or "video_file_path" in assets
    return {
        "start_seconds": 0,
        **arguments,
        "assets": {"video_source": "file" if from_file else "youtube", **assets},
    }


def prepare_chatgpt_media(
    tool_name: str, arguments: dict[str, Any]
) -> tuple[dict[str, Any], list[tuple[MutableMapping | MutableSequence, str | int, ChatGPTFile, ProjectType]]]:
    reference = REFERENCE_GROUPS.get(tool_name)
    has_index = False
    if reference:
        group_path, _, reference_fields = reference
        group = arguments if len(group_path) == 1 else arguments.get(group_path[0], {})
        entries = group.get(group_path[-1], [])
        has_index = any(f"{media_type}_index" in entry for entry in entries for media_type in reference_fields)

    if not has_index and not any(field in arguments for field in attachment_fields(tool_name)):
        return arguments, []

    # Check every assignment before transferring any file.
    args = deepcopy(arguments)
    uploads = []
    for media_type, tools in ASSET_FIELDS.items():
        for name, field in tools.get(tool_name, {}).items():
            if name not in args:
                continue
            assets = args.setdefault("assets", {})
            if field in assets:
                raise ToolError(f"Choose one file for {field.replace('_file_path', '').replace('_', ' ')}.")
            source = f"{media_type}_source"
            if source in assets and assets[source] != "file":
                raise ToolError(f"Set {source} to file to use the attached {media_type}.")
            value = args.pop(name)
            if isinstance(value, list):
                assets[field] = [None] * len(value)
                uploads.extend(
                    (assets[field], i, ChatGPTFile.model_validate(file), media_type) for i, file in enumerate(value)
                )
            else:
                assets[field] = None
                uploads.append((assets, field, ChatGPTFile.model_validate(value), media_type))

    if reference:
        group_path, file_field, reference_fields = reference
        group = args if len(group_path) == 1 else args.get(group_path[0], {})
        entries = group.get(group_path[-1], [])
        for media_type, (name, _) in reference_fields.items():
            index = f"{media_type}_index"
            files = args.pop(name, [])
            assignments = [(entry, entry.pop(index) - 1) for entry in entries if index in entry]
            if {i for _, i in assignments} != set(range(len(files))):
                raise ToolError(f"Match every file in {name} to an entry using {index} in {group_path[-1]}.")
            uploads.extend((entry, file_field, ChatGPTFile.model_validate(files[i]), media_type) for entry, i in assignments)

    return args, uploads
