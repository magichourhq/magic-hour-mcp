import json
import unittest
from unittest.mock import patch

import httpx
import jsonschema
import mcp.types as mt
from fastmcp import Client
from mcp.shared.exceptions import McpError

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
    async def asyncSetUp(self):
        self.requests = []

        def upstream(request):
            self.requests.append(json.loads(request.content))
            return self.rejection

        api = await self.enterAsyncContext(httpx.AsyncClient(
            base_url="https://api.example.test", transport=httpx.MockTransport(upstream),
        ))
        with patch("mcp_magichour.openapi_server.build_api_client", return_value=api):
            server = create_mcp()
        self.enterContext(patch("mcp_magichour.oauth_compat.current_authorization_header", return_value="Bearer test-token"))
        self.caller = await self.enterAsyncContext(Client(server))

    async def rejected_call(
        self, tool, arguments, *, status=422, code="unprocessable_entity", message="Invalid asset path", extra=None, meta=None,
    ):
        self.requests.clear()
        self.rejection = httpx.Response(status, json={"code": code, "message": message, **(extra or {})})
        result = await self.caller.call_tool(tool, arguments, meta=meta, raise_on_error=False)
        self.assertEqual(result.is_error, code != "insufficient_credits")
        self.assertEqual(self.requests, [arguments], "Rejected generation must not retry or change settings")
        self.assertEqual(len(result.content), 1)
        self.assertEqual(json.loads(result.content[0].text), result.structured_content)
        error = result.structured_content["error"]
        if code != "insufficient_credits":
            self.assertEqual(error["message"], message)
        self.assertEqual(error["code"], code)
        self.assertEqual(error["http_status"], status)
        self.error = error
        return error["next_action"]

    async def test_credit_recovery_by_host(self):
        arguments = {
            "assets": {"image_file_path": "api-assets/id/image.png"}, "end_seconds": 5,
            "model": "ltx-2.5", "resolution": "480p",
        }
        billing = "Manage billing and Auto Reload at https://magichour.ai/developer?tab=analytics-billing"
        message = f"Buy credits or upgrade your plan. {billing}"
        facts = {"credit_shortfall": 150, "credits_available": 0, "credits_required": 150}
        pending = {"type": "check_balance", "reason": "auto_reload_pending"}
        cases = [
            (pending, "wait"),
            ({"type": "update_payment_method", "reason": "payment_failed"}, "payment failed"),
            ({"type": "buy_credits", "reason": "spending_limit_reached"}, "spending limit"),
            (None, None),
            ({"type": "future", "reason": "future_reason"}, None),
            ({"type": "buy_credits", "reason": "auto_reload_pending"}, None),
            ({"type": [], "reason": "payment_failed"}, None),
            ("check_balance", None),
        ]
        for host, headers, meta in (
            ("standard", {}, None),
            ("chatgpt", {}, {"openai/session": "test-session"}),
            ("proxy", {"user-agent": "openai-mcp/1.0"}, None),
        ):
            with patch("mcp_magichour.chatgpt_media.get_http_headers", return_value=headers):
                for action, explanation in cases:
                    with self.subTest(host=host, action=action):
                        extra = facts if action is None else {**facts, "next_action": action}
                        guidance = await self.rejected_call(
                            "create_video_from_image", arguments, status=402, code="insufficient_credits",
                            message=message, extra=extra, meta=meta,
                        )
                        self.assertIsInstance(guidance, str)
                        self.assertEqual({key: self.error[key] for key in facts}, facts)
                        for word in ("balance", "eligibility", "explicit settings", "automatically"):
                            self.assertIn(word, guidance)
                        reason = action["reason"] if explanation else None
                        self.assertEqual(self.error.get("auto_reload_reason"), reason)
                        if explanation:
                            self.assertIn(explanation, self.error["message"].lower())
                            self.assertIn(explanation, guidance.lower())
                        elif host == "standard":
                            self.assertEqual(self.error["message"], message)
                        if host != "standard" or reason == "auto_reload_pending":
                            self.assertTrue(self.error["check_balance_only"])
                            self.assertNotRegex(
                                json.dumps(self.error).lower(),
                                r"https?://|billing|checkout|upgrade|buy credits|add credits|purchase|payment method|turn auto reload back on",
                            )
                        elif reason == "payment_failed":
                            self.assertIn(billing, self.error["message"])
                            self.assertIn("update their payment method", guidance)
                            self.assertIn("turn Auto Reload back on", guidance)
                            self.assertNotRegex(json.dumps(self.error).lower(), r"checkout|buy credits|upgrade")
                        else:
                            self.assertIn("create_credit_checkout", guidance)
                            self.assertNotIn("check_balance_only", self.error)
                for code in ("subscription_required", "plan_upgrade_required"):
                    with self.subTest(host=host, code=code):
                        guidance = await self.rejected_call(
                            "create_video_from_image", arguments, status=402, code=code, message="Plan limit",
                            extra={**facts, "next_action": pending}, meta=meta,
                        )
                        self.assertEqual(set(self.error), {"code", "message", "http_status", "next_action"})
                        self.assertEqual("View plans" in guidance, host == "standard")

    async def test_invalid_credit_facts_are_not_forwarded(self):
        facts = {"credit_shortfall": True, "credits_available": "Buy credits", "credits_required": 0}
        await self.rejected_call(
            "create_video_from_image", {"assets": {"image_file_path": "api-assets/id/image.png"}, "end_seconds": 5},
            status=402, code="insufficient_credits", extra=facts,
        )
        self.assertTrue(facts.keys().isdisjoint(self.error))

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
    async def asyncSetUp(self):
        auth = patch("mcp_magichour.oauth_compat.current_authorization_header", return_value="Bearer test-token")
        auth.start()
        self.addCleanup(auth.stop)

    async def call(self, handle, name: str, arguments: dict) -> mt.ErrorData:
        with self.assertRaises(McpError) as ctx:
            await handle(mt.CallToolRequest(params=mt.CallToolRequestParams(name=name, arguments=arguments)))
        return ctx.exception.error

    async def test_repeated_calls_reuse_the_tool_validator(self):
        handle = create_mcp()._mcp_server.request_handlers[mt.CallToolRequest]
        check_schema = jsonschema.Draft202012Validator.check_schema
        with patch.object(jsonschema.Draft202012Validator, "check_schema", wraps=check_schema) as spy:
            for _ in range(3):
                await self.call(handle, "ping", {"unexpected": True})
        self.assertEqual(spy.call_count, 1, "a second call must not recompile the schema")

    async def test_cold_and_warm_validation_errors_are_unchanged(self):
        handle = create_mcp()._mcp_server.request_handlers[mt.CallToolRequest]
        cases = [
            ("ai_voice_cloner_create_audio", {"style": {"prompt": "Hello"}},
             "'assets' is a required property at $.assets.", ["assets"], "required"),
            ("ai_voice_generator_create_audio", {"style": {"prompt": "Hello", "voice_name": "unknown-voice"}},
             "is not one of the allowed choices at $.style.voice_name.", ["style", "voice_name"], "enum"),
            ("wait_for_video_project", {}, "'id' is a required property at $.id.", ["id"], "required"),
            ("wait_for_video_project", {"id": 123}, "is not of type 'string' at $.id.", ["id"], "type"),
            ("ping", {"unexpected": True}, "An argument was unexpected at $.", [], "additionalProperties"),
        ]
        for tool, arguments, detail, field_path, constraint in cases:
            with self.subTest(tool=tool, arguments=arguments):
                cold = await self.call(handle, tool, arguments)
                warm = await self.call(handle, tool, arguments)
                self.assertEqual(cold.code, mt.INVALID_PARAMS)
                self.assertTrue(cold.message.startswith(f"Invalid arguments for tool {tool!r}: "))
                self.assertIn(detail, cold.message)
                self.assertEqual((cold.data["field_path"], cold.data["constraint"]), (field_path, constraint))
                self.assertEqual((warm.code, warm.message, warm.data), (cold.code, cold.message, cold.data))

    async def test_openai_curated_voices_do_not_leak_into_standard_calls(self):
        upstream = httpx.MockTransport(lambda _: httpx.Response(200, json={"id": "aud-1", "credits_charged": 10}))
        async with httpx.AsyncClient(base_url="https://api.example.test", transport=upstream) as api_client:
            with patch("mcp_magichour.openapi_server.build_api_client", return_value=api_client):
                server = create_mcp()
            http_app = server.http_app(path="/", stateless_http=True)
            async with http_app.router.lifespan_context(http_app), httpx.AsyncClient(
                transport=httpx.ASGITransport(app=http_app), base_url="https://mcp.example",
                headers={"Accept": "application/json, text/event-stream"},
            ) as client:
                async def call_voice(user_agent: str) -> dict:
                    response = await client.post("/", headers={"User-Agent": user_agent}, json={
                        "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                            "name": "ai_voice_generator_create_audio",
                            "arguments": {"style": {"prompt": "Hello", "voice_name": "Elon Musk"}},
                        },
                    })
                    return next(json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: "))

                for _ in range(2):  # interleave so a cached validator cannot cross clients
                    rejected = await call_voice("openai-mcp/1.0")
                    self.assertEqual(rejected["error"]["code"], mt.INVALID_PARAMS)
                    allowed = rejected["error"]["data"]["expected"]["enum"]
                    self.assertTrue(allowed and all(name.startswith("cv-") for name in allowed))
                    accepted = await call_voice("python-httpx")
                    self.assertFalse(accepted["result"]["isError"], accepted)

        voice = (await server.get_tool("ai_voice_generator_create_audio")).parameters["properties"]["style"]
        self.assertIn("Elon Musk", voice["properties"]["voice_name"]["enum"])


if __name__ == "__main__":
    unittest.main()
