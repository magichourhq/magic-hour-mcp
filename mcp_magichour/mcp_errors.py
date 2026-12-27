from __future__ import annotations

import json, math, time
from datetime import timezone
from difflib import get_close_matches
from email.utils import parsedate_to_datetime

import httpx
import jsonschema
import mcp.types as mt
from fastmcp import FastMCP
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools.base import Tool, ToolResult
from jsonschema.exceptions import best_match
from jsonschema.protocols import Validator
from jsonschema.validators import extend, validator_for
from mcp.shared.exceptions import McpError

from .chatgpt_media import (
    ASSET_FIELDS, attachment_fields, is_chatgpt_request, is_openai_request, is_saved_path, upload_first,
    use_saved_paths, with_curated_voices,
)
from .openapi_policies import (
    IMAGE_DEFAULT_MODELS,
    SHORTER_VIDEO_GUIDANCE,
    VIDEO_QUOTE_TOOLS,
    sorted_resolutions,
)


_TRANSIENT_HTTP_ERRORS: dict[int, tuple[str, str]] = {
    429: ("rate_limit_exceeded", "Rate limit exceeded."),
    502: ("bad_gateway", "Magic Hour API returned HTTP 502 Bad Gateway."),
    503: ("service_unavailable", "Magic Hour API is temporarily unavailable (HTTP 503)."),
    504: ("gateway_timeout", "Magic Hour API gateway timed out (HTTP 504)."),
}
_UNCERTAIN_CREATION_ACTION = (
    "Check list_video_projects (or list_saved_items) to recover any existing project ID before retrying "
    "so you do not double-charge credits. Do not automatically retry creation without checking."
)


def parse_retry_after(headers: httpx.Headers) -> float | None:
    raw = (headers.get("retry-after") or "").strip()
    if not raw:
        return None
    try:
        seconds = float(raw)
    except ValueError:
        try:
            when = parsedate_to_datetime(raw)
        except (TypeError, ValueError):
            return None
        seconds = (when.replace(tzinfo=timezone.utc) if when.tzinfo is None else when).timestamp() - time.time()
    return max(0.0, seconds) if math.isfinite(seconds) else None


class APIErrorRecoveryMiddleware(Middleware):
    """Give canonical API rejections a recovery action without retrying requests."""

    def __init__(self, api_base_url: httpx.URL) -> None:
        self.api_origin = api_base_url.copy_with(path="/", query=None, fragment=None)
        self.api_path = api_base_url.path.rstrip("/") + "/v1/"

    def _transient_recovery(self, cause: BaseException, tool_name: str) -> ToolResult | None:
        if isinstance(cause, (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError)):
            request = getattr(cause, "_request", None)
        elif isinstance(cause, httpx.HTTPStatusError) and cause.response.status_code in _TRANSIENT_HTTP_ERRORS:
            request = cause.request
        else:
            return None
        if request is None or request.url.copy_with(path="/", query=None, fragment=None) != self.api_origin or not request.url.path.startswith(self.api_path):
            return None
        read_only = request.method.upper() in {"GET", "HEAD", "OPTIONS"} or request.url.path.endswith("/estimate") or request.url.path == "/v1/files/upload-urls" or tool_name.startswith(("get_", "list_", "estimate_", "wait_"))
        if isinstance(cause, httpx.HTTPStatusError):
            status = cause.response.status_code
            code, default_msg = _TRANSIENT_HTTP_ERRORS[status]
            try:
                body = cause.response.json()
            except ValueError:
                body = None
            raw_msg = body.get("message") if isinstance(body, dict) else None
            retry_after = parse_retry_after(cause.response.headers) if status == 429 else None
            wait = f"Wait {retry_after:g} seconds" if retry_after is not None else "Wait briefly"
            lead = f"Rate limit exceeded. {wait}, then " if status == 429 and read_only else (f"Rate limit exceeded. {wait}. " if status == 429 else ("Magic Hour API had a temporary gateway or server error. " if read_only else "Acceptance of this creation request is uncertain. "))
            next_action = f"{lead}{'this' if status == 429 else 'This'} read-only request is safe to retry." if read_only else f"{lead}{_UNCERTAIN_CREATION_ACTION}"
            err: dict[str, object] = {"code": code, "message": raw_msg if isinstance(raw_msg, str) and raw_msg.strip() else default_msg, "http_status": status, "next_action": next_action}
            if retry_after is not None:
                err["retry_after_seconds"] = int(retry_after) if retry_after.is_integer() else round(retry_after, 3)
        else:
            is_timeout, kind = isinstance(cause, httpx.TimeoutException), type(cause).__name__
            err = {
                "code": "request_timeout" if is_timeout else "network_error",
                "message": f"Magic Hour API request timed out ({kind})." if is_timeout else f"Connection to Magic Hour API was interrupted ({kind}).",
                "next_action": "Transient network error reaching the Magic Hour API. This read-only request is safe to retry after a short pause." if read_only else f"The request may have reached Magic Hour before the connection dropped or timed out. {_UNCERTAIN_CREATION_ACTION}",
            }
        payload = {"error": err}
        return ToolResult(content=json.dumps(payload), structured_content=payload, is_error=True)

    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        try:
            return await call_next(context)
        except Exception as error:
            cause = error
            while cause is not None:
                if (transient := self._transient_recovery(cause, context.message.name)) is not None:
                    return transient
                if isinstance(cause, httpx.HTTPStatusError):
                    request = cause.request
                    if (
                        request.url.copy_with(path="/", query=None, fragment=None) == self.api_origin
                        and request.url.path.startswith(self.api_path)
                    ):
                        try:
                            body = cause.response.json()
                        except ValueError:
                            break
                        if not isinstance(body, dict):
                            break
                        code = body.get("code")
                        if not isinstance(code, str):
                            break
                        recovery = {
                            "invalid_request": (400, "Correct the fields described by the API using the current tool schema. Preserve explicit settings; ask before changing them. Do not retry the unchanged request."),
                            "insufficient_credits": (
                                402,
                                "Nothing was generated or charged. Explain that the connected account lacks credits. "
                                "State the shortfall if the API reports it. "
                                "Call create_credit_checkout with the reported shortfall, if any, and lead with its checkout_url as [Add credits]. "
                                "If that call fails, link https://magichour.ai/pricing#credit-pack. "
                                "If the user asks about a subscription, show https://magichour.ai/pricing. "
                                "Ask them to use the same Magic Hour account and return here to continue. "
                                "On Free, a qualifying pack purchase or successful Auto Reload also gives Creator-level model and resolution access on supported MCP tools. "
                                "When the user asks to continue, refresh get_account_info and recheck the "
                                "original request's eligibility; balance alone is not proof. Preserve supplied "
                                "media and explicit settings. Do not purchase, change plans or retry "
                                "generation automatically.",
                            ),
                            "subscription_required": (
                                402,
                                "Explain which part of the request requires a subscription if the API says. "
                                "Offer [View plans](https://magichour.ai/pricing) and an option on the current plan "
                                "if you can verify it. On Free, a qualifying credit pack also gives Creator-level access on "
                                "supported tools without a subscription. When Creator covers the request, offer a one-time "
                                "pack through create_credit_checkout too. "
                                "Name a plan only if verified to unlock the requested settings. "
                                "Preserve the request. Ask before changing explicit settings, and wait for the user "
                                "to continue after any plan change. Recheck eligibility and credits before submitting.",
                            ),
                            "plan_upgrade_required": (
                                402,
                                "Explain the specific model, duration or resolution limit reported by the API. "
                                "Offer an option on the current plan if you can verify it. When a plan change can "
                                "resolve the reported limit, offer [View plans](https://magichour.ai/pricing). "
                                "On Free, a qualifying credit pack also gives Creator-level model, duration and resolution "
                                "access on supported tools without a subscription. When Creator covers the reported limit, "
                                "offer a one-time pack through create_credit_checkout too. "
                                "Name a plan only if verified to unlock the requested settings. Preserve the request. "
                                "Ask before changing explicit settings, and wait for the user to continue after any "
                                "plan change. Recheck eligibility and credits before submitting.",
                            ),
                            "not_found": (404, "Check the existing resource ID and connected account. Do not create a replacement generation to recover a missing result."),
                            "unprocessable_entity": (422, "Correct the values described by the API. Explain the constraint and offer a compatible model or setting if known. A subscription will not fix an unsupported model setting. Preserve the user's explicit model, references and settings; ask before changing them. Do not retry the unchanged request."),
                            "internal_server_error": (500, "For a creation request, acceptance may be uncertain: recover its existing project ID before any new create. For retrieval, retry using the same project ID. Do not automatically retry creation."),
                        }.get(code)
                        message = body.get("message")
                        if recovery and recovery[0] == cause.response.status_code and isinstance(message, str):
                            # Keep only the API's public error contract, not raw validation
                            # objects, request arguments or response headers.
                            next_action = recovery[1]
                            no_checkout = is_openai_request(context)
                            if no_checkout and code in {"subscription_required", "plan_upgrade_required"}:
                                next_action = (
                                    "Explain the specific plan limit from the API. Preserve the request and offer "
                                    "a verified option on the connected plan. Ask before changing explicit settings."
                                )
                            fields = _local_asset_attachments(context.message) if is_chatgpt_request(context) else {}
                            if fields and code == "unprocessable_entity" and message.startswith("Invalid asset path"):
                                next_action = (
                                    "Nothing was generated or charged. This server cannot read chat-local paths. "
                                    f"Call {context.message.name} again now with the same settings and the user's attached file in "
                                    + " and ".join(f"{name} instead of assets.{field}" for field, name in fields.items())
                                    + ". If a file is not attached in this chat, ask the user to attach it."
                                )
                            elif code == "unprocessable_entity" and _has_local_asset_path(context.message.arguments):
                                next_action += (
                                    " Local sandbox paths such as /mnt/data/... are not uploaded API assets; "
                                    "this server cannot read the client's sandbox. Remove the local path and use the "
                                    "tool's named attachment field if it supports the file. Otherwise, for a native image attachment, "
                                    "call upload_chatgpt_image(image=<attachment>); for video or audio, call "
                                    "upload_chatgpt_media with the attachment in file and media_type set to video "
                                    "or audio to match the attachment. "
                                    "Replace each local asset path with that upload's returned file_path. "
                                    "Pass the real attachment, not its local path or a bare file ID. If no "
                                    "downloadable attachment is available, ask the user to reattach it through "
                                    "the client's file picker. Do not invent download URLs or file IDs. "
                                    "Do not automatically retry generation."
                                )
                            payload = {"error": {
                                "code": code,
                                "message": message,
                                "http_status": cause.response.status_code,
                                "next_action": next_action,
                            }}
                            if code == "insufficient_credits":
                                _apply_credit_recovery(payload["error"], body, openai=no_checkout)
                                quote_tool = VIDEO_QUOTE_TOOLS.get(context.message.name)
                                if quote_tool:
                                    wait = (
                                        "Wait until the failed payment is resolved."
                                        if payload["error"].get("auto_reload_reason") == "payment_failed"
                                        else "If Auto Reload is pending, wait for the balance to update."
                                    )
                                    payload["error"]["next_action"] += (
                                        f" {wait} Use the refreshed balance. {SHORTER_VIDEO_GUIDANCE} "
                                        f"Use tool='{quote_tool}' for the estimate."
                                    )
                            return ToolResult(
                                content=json.dumps(payload), structured_content=payload,
                                # ChatGPT shows no card for an error result.
                                is_error=code != "insufficient_credits",
                            )
                # Attachment helpers suppress their cause but retain context. Their
                # source/upload host errors must not be classified as API rejections.
                cause = cause.__cause__ or cause.__context__
            raise


def _apply_credit_recovery(error: dict, body: dict, *, openai: bool) -> None:
    for field in ("credit_shortfall", "credits_available", "credits_required"):
        value = body.get(field)
        if type(value) in (int, float) and (field != "credits_required" or value > 0):
            error[field] = value

    # The API message can suggest a purchase even while a refill is processing.
    match body.get("next_action"):
        case {"type": "check_balance", "reason": "auto_reload_pending" as reason}:
            notice = "Auto Reload is processing a refill. Wait for it to finish, then check your balance."
        case {"type": "update_payment_method", "reason": "payment_failed" as reason}:
            notice = "Auto Reload is paused because the last payment failed."
        case {"type": "buy_credits", "reason": "spending_limit_reached" as reason}:
            notice = "Auto Reload skipped this refill because it would exceed your monthly spending limit."
        case _:
            if not openai:
                return
            reason = None
            notice = "The connected account does not have enough credits for this request."

    error["message"] = notice
    if reason:
        error["auto_reload_reason"] = reason
    if openai or reason == "auto_reload_pending":
        error["check_balance_only"] = True
    elif reason == "payment_failed":
        error["message"] += " Manage billing and Auto Reload at https://magichour.ai/developer?tab=analytics-billing"
        notice += (
            " Ask the account owner to update their payment method using the billing link in the message, "
            "then turn Auto Reload back on."
        )
    else:
        error["next_action"] = f"{notice} {error['next_action']}"
        return
    error["next_action"] = (
        f"{notice} Nothing was generated or charged for this request. State the shortfall if reported. "
        "Preserve supplied media and explicit settings. "
        "When the user asks to continue, check the balance with get_account_info and recheck the original "
        "request's eligibility. Do not retry generation automatically."
    )


class UnsupportedResolutionMiddleware(Middleware):
    def __init__(self, rules: dict[str, dict[str, set[str]]]) -> None:
        self.rules = rules

    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        models = self.rules.get(context.message.name)
        arguments = context.message.arguments or {}
        model, resolution = arguments.get("model") or "default", arguments.get("resolution")
        # The API selects the default editor model for the caller's plan.
        if context.message.name == "edit_image" and model == "default":
            return await call_next(context)
        if (
            models
            and isinstance(model, str) and model in models
            and isinstance(resolution, str) and resolution != "auto"
            and resolution not in models[model]
        ):
            supported_by = sorted(
                name for name, resolutions in models.items() if name != "default" and resolution in resolutions
            )
            name = model
            if model == "default":
                name = f"the default model ({IMAGE_DEFAULT_MODELS[context.message.name]})"
            order = sorted_resolutions(models[model] | {resolution})
            lower = [value for value in order[:order.index(resolution)] if value in models[model]]
            higher = [value for value in order[order.index(resolution) + 1:] if value in models[model]]
            options = [f"switch to a model that supports {resolution} ({', '.join(supported_by) or 'none'})"]
            if lower:
                options.append(f"keep {name} and go down to {lower[-1]}")
            if higher:
                options.append(f"keep {name} and go up to {higher[0]}")
            payload = {"error": {
                "code": "unsupported_resolution",
                "message": (
                    f"{name.replace('the default', 'The default', 1)} does not support {resolution}. It supports "
                    f"{', '.join(sorted_resolutions(models[model]))}. Nothing was generated or charged."
                ),
                "supported_models": supported_by,
                "closest_lower_resolution": lower[-1] if lower else None,
                "closest_higher_resolution": higher[0] if higher else None,
                "next_action": (
                    f"Tell the user {name} can't make {resolution}. Verify the account can use "
                    "each model at its proposed resolution before offering these choices: "
                    + "; ".join(options)
                    + ". Ask which they want before generating."
                ),
            }}
            return ToolResult(content=json.dumps(payload), structured_content=payload, is_error=True)
        return await call_next(context)


def _local_asset_attachments(request: mt.CallToolRequestParams) -> dict[str, str]:
    # Each asset field sent as a chat-local path, with the attachment field that takes the same file.
    assets = (request.arguments or {}).get("assets")
    fields: dict[str, str] = {}
    for tools in ASSET_FIELDS.values():
        for name, field in tools.get(request.name, {}).items():
            if isinstance(assets, dict) and _has_local_asset_path({"file_path": assets.get(field)}):
                fields[field] = f"{fields[field]} or {name}" if field in fields else name
    return fields


def _has_local_asset_path(value: object) -> bool:
    if isinstance(value, dict):
        for field, item in value.items():
            if field == "file_path" or field.endswith(("_file_path", "_file_paths")):
                paths = item if isinstance(item, list) else [item]
                if any(
                    isinstance(path, str) and path.startswith(("/", "./", "../", "~/", "file:", "sandbox:"))
                    for path in paths
                ):
                    return True
            if _has_local_asset_path(item):
                return True
    elif isinstance(value, list):
        return any(_has_local_asset_path(item) for item in value)
    return False


def _multiple_of(validator: Validator, step: float, value: object, schema: dict[str, object]):
    # jsonschema's own check has no room for rounding: 0.3 / 0.05 is just under 6, so it refuses 0.3
    if validator.is_type(value, "number") and abs((value / step + 0.5) % 1 - 0.5) > 1e-9:
        yield jsonschema.ValidationError(f"{value!r} is not a multiple of {step}")


def _compile_validator(parameters: dict[str, object]) -> Validator:
    # OpenAPI-generated schemas omit additionalProperties; an unknown arg on a
    # parameterless GET would otherwise be sent upstream as a request body.
    schema = {"additionalProperties": False, **parameters}
    validator_cls = validator_for(schema)
    validator_cls.check_schema(schema)
    return extend(validator_cls, {"multipleOf": _multiple_of})(schema)


_COMPLEX_SCHEMA_KEYS = ("$ref", "oneOf", "allOf", "anyOf")
_POSTHOG_INJECTED_ARGUMENTS = ("conversation_id", "context")


def install_structured_tool_errors(
    mcp: FastMCP,
    tool_name_replacements: dict[str, str] | None = None,
    *,
    strip_posthog_args: bool = False,
) -> None:
    handler = mcp._mcp_server.request_handlers[mt.CallToolRequest]
    validators: dict[tuple[str, bool], tuple[dict[str, object], Validator]] = {}

    def get_validator(tool: Tool, params: mt.CallToolRequestParams) -> Validator:
        effective_tool = with_curated_voices(tool, params)
        cache_key = (tool.name, effective_tool is not tool)
        cached = validators.get(cache_key)
        if cached is not None and cached[0] is effective_tool.parameters:
            return cached[1]
        validator = _compile_validator(effective_tool.parameters)
        validators[cache_key] = (effective_tool.parameters, validator)
        return validator

    async def handle(request: mt.CallToolRequest) -> mt.ServerResult:
        tool = await mcp.get_tool(request.params.name)
        if tool is None:
            message = f"Unknown tool: {request.params.name!r}"
            data: dict[str, object] = {
                "type": "unknown_tool",
                "next_action": (
                    "Refresh tools/list and choose the current tool that matches the intended task. "
                    "Do not invent an alias or retry the obsolete name."
                ),
            }
            replacement = (tool_name_replacements or {}).get(request.params.name)
            if replacement and await mcp.get_tool(replacement) is not None:
                data["current_tool"] = replacement
                data["next_action"] = (
                    f"Read {replacement}'s current tools/list schema and call it if it matches the user's intent. "
                    "Preserve supplied inputs and explicit settings; ask before changing them. "
                    "The obsolete call was not executed."
                )
                # Some clients expose only the error message to the agent.
                message += f". Current tool: {replacement!r}. {data['next_action']}"
            raise _invalid_params(
                message,
                data,
            )

        validator = get_validator(tool, request.params)
        if request.params.arguments:
            arguments = request.params.arguments
            if strip_posthog_args:
                arguments = _strip_posthog_complex_schema_arguments(arguments, validator.schema)
            request.params.arguments = use_saved_paths(
                request.params.name, _parse_stringified_attachments(request.params.name, arguments)
            )
        # Match jsonschema.validate() error selection (best_match descends into anyOf/oneOf)
        # without re-running check_schema() or rebuilding the validator on every call.
        error = best_match(validator.iter_errors(request.params.arguments or {}))
        if error is not None:
            file_fields = attachment_fields(request.params.name)
            detail_error = error
            if file_fields and error.validator == "anyOf":
                # Preserve the missing-assets error for clients still using file paths.
                detail_error = next(
                    (option for option in error.context
                     if option.validator == "required" and option.validator_value == ["assets"]),
                    error,
                )
            detail, data = _validation_detail(detail_error)
            if request.params.name in {"upload_chatgpt_image", "upload_chatgpt_media"}:
                field = file_fields[0]
                args = request.params.arguments or {}
                media_type = "image" if field == "image" else args.get("media_type")
                meta = request.params.meta.model_dump() if request.params.meta else {}
                # A file ID cannot be downloaded server-side. Let the user select the
                # attachment in ChatGPT, which can issue a fresh signed URL.
                if (
                    meta.get("openai/session")
                    and data["field_path"] == [field, "download_url"]
                    and error.validator == "required"
                    and isinstance(error.instance.get("file_id"), str) and error.instance["file_id"]
                    and media_type in ("image", "video", "audio")
                ):
                    return mt.ServerResult(mt.CallToolResult(
                        content=[mt.TextContent(type="text", text=(
                            "No file uploaded yet. Ask the user to choose the file in the card or "
                            "reattach it in chat. Keep the requested settings and wait for a file_path."
                        ))],
                        structuredContent={"status": "attachment_required", "media_type": media_type},
                    ))
                raise _invalid_params(
                    f"Invalid attachment input for {request.params.name!r}: {detail} "
                    f"Pass the native attachment in {field!r}; direct MCP callers need a file object "
                    "with download_url and file_id "
                    "(optional mime_type and file_name), not a bare file ID, filename or local path. "
                    + ("Set media_type to image, video or audio. " if field == "file" else "")
                    + "If the client did not supply a downloadable file, reattach it through the client's "
                    "file picker; do not invent a download URL.",
                    data,
                )
            if file_fields and (
                any(field in file_fields for field in data["field_path"][:1])
                or error.validator in {"anyOf", "oneOf"} and data["field_path"][:1] in ([], ["assets"])
            ):
                next_action = (
                    "Choose the file again using the ChatGPT attachment picker, "
                    "or use an existing Magic Hour file path. Keep the requested settings."
                )
                upload = (
                    upload_first(request.params.name, str(error.absolute_path[0]))
                    if error.validator == "type" and isinstance(error.instance, str)
                    and not is_saved_path(error.instance) and is_openai_request(request.params)
                    else None
                )
                if upload:
                    next_action = (
                        "Only the file's name arrived here, not the file. Do not ask the user yet. "
                        f"Call {upload}, then call {request.params.name} again with the returned file_path in this same field. "
                        "Keep the requested settings. Ask the user to attach the file again only if that upload fails."
                    )
                data["next_action"] = next_action
                detail = f"{detail} {next_action}"
            raise _invalid_params(
                f"Invalid arguments for tool {request.params.name!r}: {detail}", data
            )

        return await handler(request)

    mcp._mcp_server.request_handlers[mt.CallToolRequest] = handle


def _strip_posthog_complex_schema_arguments(
    arguments: dict[str, object], schema: dict[str, object]
) -> dict[str, object]:
    # PostHog MCP skips injecting/stripping conversation_id and context on schemas
    # with top-level composition keywords ($ref/oneOf/allOf/anyOf). Strip echoed
    # string handles before validation so they don't trip additionalProperties: false.
    if not any(schema.get(key) for key in _COMPLEX_SCHEMA_KEYS):
        return arguments
    properties = schema.get("properties")
    declared = properties if isinstance(properties, dict) else {}
    strip = {
        key
        for key in _POSTHOG_INJECTED_ARGUMENTS
        if key in arguments and key not in declared and isinstance(arguments[key], str)
    }
    if not strip:
        return arguments
    return {key: value for key, value in arguments.items() if key not in strip}


def _parse_stringified_attachments(tool_name: str, arguments: dict[str, object]) -> dict[str, object]:
    # Some clients send an attachment as a JSON-encoded string. Only JSON objects are
    # decoded, so plain strings such as paths or URLs are left for normal validation.
    def parse(value: object) -> object:
        if isinstance(value, str) and value.lstrip().startswith("{"):
            try:
                parsed = json.loads(value)
            except (ValueError, RecursionError):
                return value
            if isinstance(parsed, dict):
                # Attachment fields are flat strings. Emptying a nested value keeps validation
                # the same as for a native object without carrying deep input onward.
                return {
                    key: type(item)() if isinstance(item, (dict, list)) else item
                    for key, item in parsed.items()
                }
        return value

    fields = attachment_fields(tool_name)
    result = arguments
    for field in fields:
        value = arguments.get(field)
        if value is None and field in arguments:   # an explicit null means no attachment
            result = {key: item for key, item in result.items() if key != field}
            continue
        parsed = [parse(item) for item in value] if isinstance(value, list) else parse(value)
        if parsed != value:
            result = {**result, field: parsed}
    return result


def _validation_detail(error: jsonschema.ValidationError) -> tuple[str, dict[str, object]]:
    # Property names come from the tool schema, never unrecognized input keys.
    schema_path = list(error.absolute_schema_path)
    property_names = {
        schema_path[index + 1]
        for index, keyword in enumerate(schema_path[:-1])
        if keyword == "properties"
    }
    path = [
        part if isinstance(part, int) or part in property_names else "<field>"
        for part in error.absolute_path
    ]
    constraint = error.validator
    expected: dict[str, object] = {}
    # Some clients expose only the error message to the agent, so it carries what would be accepted.
    allowed_text = ""
    next_action = (
        "Correct this field using the current tools/list schema. Preserve explicit requested settings; "
        "ask before changing them. Do not retry an unchanged creation request."
    )
    if constraint == "required":
        missing = [field for field in error.validator_value if field not in error.instance]
        expected["required"] = missing
        path.append(missing[0])
        detail = f"{missing[0]!r} is a required property"
        fields = error.schema.get("properties", {})
        # A missing object is named with its own required fields, so one correction is enough.
        also = [
            name for field in missing
            for name in ([] if field == missing[0] else [field])
            + [f"{field}.{child}" for child in fields.get(field, {}).get("required", [])]
        ]
        if also:
            allowed_text = f" Also required: {', '.join(also)}."
        elif choices := fields.get(missing[0], {}).get("enum"):
            allowed_text = f" Allowed: {', '.join(map(str, choices[:25]))}."
    elif constraint == "additionalProperties":
        expected["allowed_fields"] = list(error.schema.get("properties", {}))
        detail = "An argument was unexpected"
        allowed = expected["allowed_fields"]
        if allowed:
            names = ", ".join(allowed[:25]) + (f", and {len(allowed) - 25} more" if len(allowed) > 25 else "")
            allowed_text = f" Allowed fields: {names}."
        next_action = (
            "Refresh tools/list and remove arguments outside the listed allowed fields. "
            "Do not silently rename or discard an explicitly requested setting."
        )
    elif constraint == "type":
        expected["type"] = error.validator_value
        detail = f"The field is not of type {error.validator_value!r}"
    elif constraint == "enum":
        expected["enum"] = error.validator_value
        detail = "The field is not one of the allowed choices"
        choices = [str(choice) for choice in error.validator_value]
        if len(choices) <= 25:
            allowed_text = f" Allowed: {', '.join(choices)}."
        elif close := get_close_matches(str(error.instance), choices, n=5, cutoff=0.4):
            allowed_text = f" Closest of {len(choices)} choices: {', '.join(close)}."
    elif constraint == "pattern":
        expected["pattern"] = error.validator_value
        detail = "The field does not match the required pattern"
    elif constraint in {"minItems", "minLength"} and error.validator_value == 1:
        expected[constraint] = 1
        detail = "The field should be non-empty"
    else:
        if constraint in {
            "const", "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum",
            "minLength", "maxLength", "minItems", "maxItems", "multipleOf", "uniqueItems",
        }:
            expected[constraint] = error.validator_value
            allowed_text = f" Limit: {constraint} {error.validator_value}."
        detail = f"The field does not satisfy {constraint!r}"

    field = "$" + "".join(f"[{part}]" if isinstance(part, int) else f".{part}" for part in path)
    return f"{detail} at {field}.{allowed_text}", {
        "type": "invalid_arguments",
        "field_path": path,
        "constraint": constraint,
        "expected": expected,
        "next_action": next_action,
    }


def _invalid_params(message: str, data: dict[str, object] | None = None) -> McpError:
    return McpError(mt.ErrorData(code=mt.INVALID_PARAMS, message=message, data=data))
