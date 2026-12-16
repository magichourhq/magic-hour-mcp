from copy import deepcopy
import gc
import json
import unittest
from unittest.mock import patch

import httpx
import jsonschema
import mcp.types as mt
from fastmcp import Client
from mcp.shared.exceptions import McpError

from mcp_magichour.chatgpt_media import _CURATED_VOICE_TOOLS, with_curated_voices
from mcp_magichour.mcp_errors import _compile_validator, _validation_detail
from mcp_magichour.openapi_server import app, create_mcp


class MCPErrorTests(unittest.IsolatedAsyncioTestCase):
    async def call_tool(self, name: str, arguments: dict, *, authorized: bool = True) -> dict:
        headers = {"Accept": "application/json, text/event-stream"}
        if authorized:
            headers["Authorization"] = "Bearer test-token"

        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="https://mcp.example",
            headers=headers,
        ) as client:
            response = await client.post(
                "/",
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": name, "arguments": arguments},
                },
            )

        if not authorized:
            self.assertEqual(response.status_code, 401)
            self.assertIn("resource_metadata=", response.headers["www-authenticate"])
            return response.json()

        payload = next(
            line.removeprefix("data: ")
            for line in response.text.splitlines()
            if line.startswith("data: ")
        )
        return json.loads(payload)

    async def test_unknown_tool_returns_structured_json_rpc_error(self):
        payload = await self.call_tool("tool_that_does_not_exist", {})

        self.assertEqual(payload["error"]["code"], -32602)
        self.assertEqual(payload["error"]["message"], "Unknown tool: 'tool_that_does_not_exist'")

    async def test_unauthenticated_invalid_calls_receive_http_auth_challenge(self):
        cases = [
            ("tool_that_does_not_exist", {}),
            ("ping", {"unexpected": True}),
        ]

        for tool, arguments in cases:
            with self.subTest(tool):
                payload = await self.call_tool(tool, arguments, authorized=False)
                self.assertEqual(payload, {"error": "unauthorized"})

    async def test_bad_arguments_return_structured_json_rpc_errors(self):
        cases = [
            (
                "unknown voice preset",
                "ai_voice_generator_create_audio",
                {"style": {"prompt": "Hello", "voice_name": "unknown-test-preset"}},
                "is not one of",
            ),
            (
                "missing voice sample",
                "ai_voice_cloner_create_audio",
                {"style": {"prompt": "Hello"}},
                "'assets' is a required property",
            ),
            ("missing required parameter", "wait_for_video_project", {}, "'id' is a required property"),
            ("wrong parameter type", "wait_for_video_project", {"id": 123}, "not of type 'string'"),
            ("unexpected parameter", "ping", {"unexpected": True}, "was unexpected"),
            (
                "wrong nested enum",
                "get_upload_urls",
                {"items": [{"type": "document", "extension": "pdf"}]},
                "is not one of",
            ),
            ("empty required array", "get_upload_urls", {"items": []}, "should be non-empty"),
            (
                "missing nested parameter",
                "get_upload_urls",
                {"items": [{"type": "video"}]},
                "'extension' is a required property",
            ),
            (
                "invalid extension pattern",
                "get_upload_urls",
                {"items": [{"type": "video", "extension": ".mp4"}]},
                "does not match",
            ),
        ]

        for label, tool, arguments, expected_message in cases:
            with self.subTest(label):
                payload = await self.call_tool(tool, arguments)
                self.assertEqual(payload["error"]["code"], -32602)
                self.assertIn(f"Invalid arguments for tool {tool!r}", payload["error"]["message"])
                self.assertIn(expected_message, payload["error"]["message"])


class LocalAssetRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def rejected_call(
        self, tool, arguments, *, status=422, code="unprocessable_entity", message="Invalid asset path", extra=None,
    ):
        requests = []

        def upstream(request):
            requests.append(json.loads(request.content))
            return httpx.Response(status, json={"code": code, "message": message, **(extra or {})})

        async with httpx.AsyncClient(
            base_url="https://api.example.test", transport=httpx.MockTransport(upstream),
        ) as client:
            with patch("mcp_magichour.openapi_server.build_api_client", return_value=client):
                server = create_mcp()
            with patch("mcp_magichour.oauth_compat.current_authorization_header", return_value="Bearer test-token"):
                async with Client(server) as caller:
                    result = await caller.call_tool(tool, arguments, raise_on_error=False)

        self.assertEqual(result.is_error, code != "insufficient_credits")
        self.assertEqual(requests, [arguments], "Rejected generation must not retry or change settings")
        self.assertEqual(json.loads(result.content[0].text), result.structured_content)
        error = result.structured_content["error"]
        self.assertEqual(error["message"], message)
        self.assertEqual(error["code"], code)
        self.assertEqual(error["http_status"], status)
        self.error = error
        return error["next_action"]

    async def test_credit_shortfall_is_reported_only_for_insufficient_credits(self):
        arguments = {"assets": {"image_file_path": "api-assets/id/image.png"}, "end_seconds": 5}
        extra = {"credit_shortfall": 150}
        await self.rejected_call(
            "create_video_from_image", arguments, status=402, code="insufficient_credits", extra=extra,
        )
        self.assertEqual(self.error["credit_shortfall"], 150)
        await self.rejected_call(
            "create_video_from_image", arguments, status=402, code="plan_upgrade_required", extra=extra,
        )
        self.assertNotIn("credit_shortfall", self.error)

    async def test_local_image_and_video_rejections_name_attachment_upload_helpers(self):
        cases = [
            ("create_video_from_image", {"image_file_path": "/mnt/data/image.png"}, {}),
            ("edit_video", {"video_file_path": "/mnt/data/video.mp4"}, {"style": {"prompt": "Keep identity"}}),
        ]
        for tool, assets, extra in cases:
            with self.subTest(tool=tool):
                action = await self.rejected_call(tool, {
                    "assets": assets, "end_seconds": 5, "model": "ltx-2.5", "resolution": "480p", **extra,
                })
                for instruction in (
                    "cannot read the client's sandbox", "upload_chatgpt_image(image=<attachment>)",
                    "upload_chatgpt_media", "media_type set to video or audio to match the attachment",
                    "returned file_path", "not its local path or a bare file ID", "file picker",
                    "Do not invent download URLs or file IDs", "Do not automatically retry generation",
                    "Preserve the user's explicit model, references and settings",
                ):
                    self.assertIn(instruction, action)

    async def test_local_reference_lists_and_audio_receive_recovery(self):
        cases = [
            ("edit_image", {"assets": {"image_file_paths": ["api-assets/existing.png", "sandbox:/mnt/data/reference.png"]},
                            "style": {"prompt": "Keep identity"}}),
            ("ai_voice_cloner_create_audio", {"assets": {"audio_file_path": "file:///mnt/data/voice.wav"},
                                             "style": {"prompt": "Hello"}}),
        ]
        for tool, arguments in cases:
            with self.subTest(tool=tool):
                action = await self.rejected_call(tool, arguments)
                self.assertIn("returned file_path", action)
                self.assertIn("upload_chatgpt_media", action)

    async def test_unrelated_422s_keep_generic_recovery(self):
        for path in ("api-assets/id/image.png", "https://example.test/image.png?sig=123"):
            with self.subTest(path=path):
                action = await self.rejected_call("create_video_from_image", {
                    "assets": {"image_file_path": path}, "end_seconds": 5,
                    "style": {"prompt": "A sign reading /mnt/data/image.png"},
                }, message="Unsupported duration")
                self.assertIn("Correct the values described by the API", action)
                self.assertNotIn("upload_chatgpt", action)
                self.assertNotIn("sandbox", action)

    async def test_other_api_errors_do_not_become_local_path_recovery(self):
        action = await self.rejected_call("create_video_from_image", {
            "assets": {"image_file_path": "/mnt/data/image.png"}, "end_seconds": 5,
        }, status=400, code="invalid_request", message="Unsupported setting")
        self.assertIn("Correct the fields described by the API", action)
        self.assertNotIn("upload_chatgpt", action)


class ValidatorCachingTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def _sse_json(response: httpx.Response) -> dict:
        payload = next(
            line.removeprefix("data: ")
            for line in response.text.splitlines()
            if line.startswith("data: ")
        )
        return json.loads(payload)

    async def test_validators_are_compiled_once_per_tool_and_reused(self):
        server = create_mcp()
        handle = server._mcp_server.request_handlers[mt.CallToolRequest]

        with (
            patch("mcp_magichour.oauth_compat.current_authorization_header", return_value="Bearer test-token"),
            patch("mcp_magichour.mcp_errors._compile_validator", wraps=_compile_validator) as compile_spy,
            patch.object(
                jsonschema.Draft202012Validator,
                "check_schema",
                wraps=jsonschema.Draft202012Validator.check_schema,
            ) as check_schema_spy,
        ):
            for _ in range(3):
                result = await handle(mt.CallToolRequest(params=mt.CallToolRequestParams(name="ping", arguments={})))
                self.assertFalse(result.root.isError)
            for _ in range(2):
                with self.assertRaises(McpError):
                    await handle(mt.CallToolRequest(
                        params=mt.CallToolRequestParams(name="ping", arguments={"unexpected": True})
                    ))
            self.assertEqual(compile_spy.call_count, 1)
            self.assertEqual(check_schema_spy.call_count, 1)

            for _ in range(3):
                with self.assertRaises(McpError):
                    await handle(mt.CallToolRequest(
                        params=mt.CallToolRequestParams(name="wait_for_video_project", arguments={})
                    ))
            self.assertEqual(compile_spy.call_count, 2)
            self.assertEqual(check_schema_spy.call_count, 2)

            # Replacing a tool's schema dict invalidates that tool's cached validator.
            ping_tool = await server.get_tool("ping")
            ping_tool.parameters = deepcopy(ping_tool.parameters)
            await handle(mt.CallToolRequest(params=mt.CallToolRequestParams(name="ping", arguments={})))
            self.assertEqual(compile_spy.call_count, 3)
            self.assertEqual(check_schema_spy.call_count, 3)

    async def test_cached_validation_matches_jsonschema_validate_error_details(self):
        server = create_mcp()
        handle = server._mcp_server.request_handlers[mt.CallToolRequest]
        cases = [
            ("ai_voice_cloner_create_audio", {"assets": {}, "style": {"prompt": "Hello"}}),
            ("ai_voice_cloner_create_audio", {"style": {"prompt": "Hello"}}),
            ("swap_face_in_photo", {"assets": {"source_file_path": "api-assets/id/face.png"}}),
            ("generate_image", {"style": {}, "image_count": 999}),
            ("create_video_from_text", {"end_seconds": 5, "style": {"prompt": "hi"}, "references": [{}]}),
            ("upload_chatgpt_image", {"image": {"file_id": "file-123"}}),
            ("ai_voice_generator_create_audio", {"style": {"prompt": "Hello", "voice_name": "unknown-voice"}}),
            ("get_upload_urls", {"items": [{"type": "video", "extension": ".mp4"}]}),
            ("get_upload_urls", {"items": []}),
            ("wait_for_video_project", {"id": 123}),
            ("ping", {"unexpected": True}),
        ]

        for tool_name, arguments in cases:
            with self.subTest(tool=tool_name, arguments=arguments):
                tool = await server.get_tool(tool_name)
                schema = {"additionalProperties": False, **tool.parameters}
                with self.assertRaises(jsonschema.ValidationError) as expected_ctx:
                    jsonschema.validate(arguments, schema)
                expected_err = expected_ctx.exception
                if tool_name in {"ai_voice_cloner_create_audio", "swap_face_in_photo"} and expected_err.validator == "anyOf":
                    expected_err = next(
                        (option for option in expected_err.context
                         if option.validator == "required" and option.validator_value == ["assets"]),
                        expected_err,
                    )
                expected_detail, expected_data = _validation_detail(expected_err)

                # Verify both the first (cold compile) and second (cached) call match jsonschema.validate().
                errors = []
                for _ in range(2):
                    with self.assertRaises(McpError) as actual_ctx:
                        await handle(mt.CallToolRequest(
                            params=mt.CallToolRequestParams(name=tool_name, arguments=deepcopy(arguments))
                        ))
                    errors.append(actual_ctx.exception.error)

                self.assertEqual(errors[0].code, mt.INVALID_PARAMS)
                self.assertEqual(errors[0].code, errors[1].code)
                self.assertEqual(errors[0].message, errors[1].message)
                self.assertEqual(errors[0].data, errors[1].data)
                self.assertIn(expected_detail, errors[0].message)
                self.assertEqual(errors[0].data["field_path"], expected_data["field_path"])
                self.assertEqual(errors[0].data["constraint"], expected_data["constraint"])
                self.assertEqual(errors[0].data["expected"], expected_data["expected"])

    async def test_openai_curated_voice_and_standard_voice_schemas_are_isolated_and_cached(self):
        voice_requests = []

        def upstream(request: httpx.Request) -> httpx.Response:
            voice_requests.append(json.loads(request.content))
            return httpx.Response(200, json={"id": "aud-1", "credits_charged": 10})

        async with httpx.AsyncClient(
            base_url="https://api.example.test", transport=httpx.MockTransport(upstream),
        ) as api_client:
            with patch("mcp_magichour.openapi_server.build_api_client", return_value=api_client):
                server = create_mcp()
            http_app = server.http_app(path="/", stateless_http=True)

            with (
                patch("mcp_magichour.oauth_compat.current_authorization_header", return_value="Bearer test-token"),
                patch("mcp_magichour.mcp_errors._compile_validator", wraps=_compile_validator) as compile_spy,
                patch("mcp_magichour.chatgpt_media.deepcopy", wraps=deepcopy) as deepcopy_spy,
            ):
                async with http_app.router.lifespan_context(http_app), httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=http_app),
                    base_url="https://mcp.example",
                    headers={"Accept": "application/json, text/event-stream"},
                ) as client:
                    async def rpc(method: str, params: dict, *, headers: dict | None = None) -> dict:
                        response = await client.post(
                            "/",
                            headers=headers,
                            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                        )
                        self.assertEqual(response.status_code, 200)
                        return self._sse_json(response)

                    # Repeated OpenAI discovery should only deepcopy the voice schema once.
                    for _ in range(2):
                        listed = await rpc("tools/list", {"_meta": {"openai/session": "chatgpt-session"}})
                        voice_tool = next(
                            t for t in listed["result"]["tools"] if t["name"] == "ai_voice_generator_create_audio"
                        )
                        curated_enum = voice_tool["inputSchema"]["properties"]["style"]["properties"]["voice_name"]["enum"]
                        self.assertTrue(curated_enum)
                        self.assertTrue(all(name.startswith("cv-") for name in curated_enum))

                    self.assertEqual(deepcopy_spy.call_count, 1)

                    # Standard client accepts a non-curated voice preset.
                    standard_ok = await rpc(
                        "tools/call",
                        {
                            "name": "ai_voice_generator_create_audio",
                            "arguments": {"style": {"prompt": "Hello", "voice_name": "Elon Musk"}},
                        },
                    )
                    self.assertNotIn("error", standard_ok)
                    self.assertFalse(standard_ok["result"]["isError"])

                    # OpenAI session rejects the same non-curated preset with curated-only choices.
                    for _ in range(2):
                        openai_rejected = await rpc(
                            "tools/call",
                            {
                                "name": "ai_voice_generator_create_audio",
                                "arguments": {"style": {"prompt": "Hello", "voice_name": "Elon Musk"}},
                                "_meta": {"openai/session": "chatgpt-session"},
                            },
                        )
                        self.assertEqual(openai_rejected["error"]["code"], mt.INVALID_PARAMS)
                        self.assertIn("is not one of the allowed choices", openai_rejected["error"]["message"])
                        allowed = openai_rejected["error"]["data"]["expected"]["enum"]
                        self.assertTrue(allowed)
                        self.assertTrue(all(name.startswith("cv-") for name in allowed))
                        self.assertNotIn("Elon Musk", allowed)

                    # OpenAI proxy user-agent (without _meta) also uses the curated validator.
                    proxy_rejected = await rpc(
                        "tools/call",
                        {
                            "name": "ai_voice_generator_create_audio",
                            "arguments": {"style": {"prompt": "Hello", "voice_name": "Elon Musk"}},
                        },
                        headers={"User-Agent": "openai-mcp/1.0"},
                    )
                    self.assertEqual(proxy_rejected["error"]["code"], mt.INVALID_PARAMS)
                    self.assertTrue(
                        all(name.startswith("cv-") for name in proxy_rejected["error"]["data"]["expected"]["enum"])
                    )

                    # OpenAI session accepts curated cv- voices.
                    openai_ok = await rpc(
                        "tools/call",
                        {
                            "name": "ai_voice_generator_create_audio",
                            "arguments": {"style": {"prompt": "Hello", "voice_name": "cv-0001"}},
                            "_meta": {"openai/session": "chatgpt-session"},
                        },
                    )
                    self.assertNotIn("error", openai_ok)
                    self.assertFalse(openai_ok["result"]["isError"])

                    # Standard client still accepts non-curated voices after OpenAI calls.
                    standard_again = await rpc(
                        "tools/call",
                        {
                            "name": "ai_voice_generator_create_audio",
                            "arguments": {"style": {"prompt": "Hello again", "voice_name": "Elon Musk"}},
                        },
                    )
                    self.assertNotIn("error", standard_again)
                    self.assertFalse(standard_again["result"]["isError"])

                    # Only 2 validators compiled (standard + curated), and only 1 deepcopy total.
                    self.assertEqual(compile_spy.call_count, 2)
                    self.assertEqual(deepcopy_spy.call_count, 1)
                    self.assertEqual(len(voice_requests), 3)

                    # Original registered tool schema remains unmutated.
                    registered = await server.get_tool("ai_voice_generator_create_audio")
                    registered_enum = registered.parameters["properties"]["style"]["properties"]["voice_name"]["enum"]
                    self.assertIn("Elon Musk", registered_enum)
                    self.assertIn("cv-0001", registered_enum)

    async def test_curated_voice_cache_evicts_garbage_collected_tools(self):
        server = create_mcp()
        tool = await server.get_tool("ai_voice_generator_create_audio")
        tool_id = id(tool)
        params = mt.CallToolRequestParams(
            name="ai_voice_generator_create_audio",
            arguments={},
            _meta={"openai/session": "gc-test"},
        )
        curated_first = with_curated_voices(tool, params)
        curated_second = with_curated_voices(tool, params)
        self.assertIs(curated_first, curated_second)
        self.assertIn(tool_id, _CURATED_VOICE_TOOLS)

        del tool, server, curated_first, curated_second
        gc.collect()
        self.assertNotIn(tool_id, _CURATED_VOICE_TOOLS)


if __name__ == "__main__":
    unittest.main()
