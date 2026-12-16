import unittest
from unittest.mock import patch

import httpx
import mcp.types as mt
from fastmcp.server.middleware import MiddlewareContext
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route

from mcp_magichour.oauth_compat import (
    AUTHORIZATION_SERVER_URL,
    MAX_UNAUTHENTICATED_POST_BYTES,
    MCPBearerChallengeMiddleware,
    MCPToolOAuthMiddleware,
    OAuthCompatibilityServer,
    OAuthSettings,
)
from mcp_magichour.openapi_auth import AuthError

RESOURCE = "https://mcp.example/mcp"


class OAuthCompatibilityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.oauth = OAuthCompatibilityServer(
            settings=OAuthSettings(
                issuer_url="https://mcp.example",
                resource_url=RESOURCE,
            ),
        )

        async def mcp_endpoint(request: Request):
            body = await request.body()
            return JSONResponse(
                {
                    "authorization": request.headers.get("authorization"),
                    "body": body.decode("utf-8", errors="replace"),
                }
            )

        mcp_app = Starlette(routes=[Route("/", mcp_endpoint, methods=["GET", "POST"])])
        protected_mcp = MCPBearerChallengeMiddleware(mcp_app, self.oauth)
        self.app = Starlette(routes=[*self.oauth.routes(), Mount("/", protected_mcp)])
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app),
            base_url="https://mcp.example",
        )

    async def asyncTearDown(self):
        await self.client.aclose()

    async def test_browser_get_to_root_redirects_to_setup_page(self):
        response = await self.client.get(
            "/",
            headers={"Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8"},
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["location"], "https://magichour.ai/mcp")
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(response.headers["vary"], "Accept")
        self.assertNotIn("www-authenticate", response.headers)

    async def test_non_post_machine_requests_still_receive_bearer_challenge(self):
        unauthorized = await self.client.get("/")
        self.assertEqual(unauthorized.status_code, 401)
        self.assertEqual(unauthorized.json(), {"error": "unauthorized"})
        self.assertEqual(
            unauthorized.headers["www-authenticate"],
            'Bearer resource_metadata="https://mcp.example/.well-known/oauth-protected-resource"',
        )

        for method, accept in (
            ("GET", "text/event-stream"),
            ("GET", "*/*"),
            ("GET", "text/html;q=0,*/*"),
        ):
            response = await self.client.request(
                method, "/", headers={"Accept": accept}
            )
            self.assertEqual(response.status_code, 401, (method, accept))
            self.assertIn("resource_metadata=", response.headers["www-authenticate"])

        discovery = await self.client.post("/", headers={"Accept": "text/html"})
        self.assertNotEqual(discovery.status_code, 401)
        self.assertNotIn("www-authenticate", discovery.headers)

    async def test_browser_get_with_invalid_authorization_receives_bearer_challenge(
        self,
    ):
        for authorization in ("Basic dXNlcjpwYXNz", "Bearer"):
            response = await self.client.get(
                "/",
                headers={"Accept": "text/html", "Authorization": authorization},
            )

            self.assertEqual(response.status_code, 401, authorization)
            self.assertEqual(response.json(), {"error": "unauthorized"})
            self.assertEqual(
                response.headers["www-authenticate"],
                'Bearer resource_metadata="https://mcp.example/.well-known/oauth-protected-resource"',
            )

    async def test_mcp_preserves_existing_api_key_header(self):

        authorized = await self.client.get(
            "/", headers={"Authorization": "Bearer sk_existing"}
        )
        self.assertEqual(authorized.status_code, 200)
        self.assertEqual(authorized.json()["authorization"], "Bearer sk_existing")

        preflight = await self.client.options("/")
        self.assertNotEqual(preflight.status_code, 401)

    async def test_protected_post_without_usable_bearer_gets_http_challenge(self):
        for authorization in (None, "", "Basic fixture", "Bearer", "Bearer   "):
            with self.subTest(authorization=authorization):
                headers = (
                    {} if authorization is None else {"Authorization": authorization}
                )
                response = await self.client.post(
                    "/",
                    headers=headers,
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {"name": "ping", "arguments": {}},
                    },
                )
                self.assertEqual(response.status_code, 401)
                self.assertEqual(response.json(), {"error": "unauthorized"})
                self.assertEqual(
                    response.headers["www-authenticate"],
                    'Bearer resource_metadata="https://mcp.example/.well-known/oauth-protected-resource"',
                )

    async def test_public_posts_replay_body_unchanged(self):
        for body in (
            b'{"jsonrpc":"2.0","id":1,"method":"initialize"}',
            b'{"jsonrpc":"2.0","id":2,"method":"tools/list"}',
            b'{"jsonrpc":"2.0","method":"notifications/initialized"}',
            b"not-json",
            b"",
        ):
            with self.subTest(body=body):
                response = await self.client.post("/", content=body)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["body"], body.decode())
                self.assertNotIn("www-authenticate", response.headers)

    async def test_bearer_tool_call_preserves_body_and_opaque_credential(self):
        body = (
            b'{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"ping"}}'
        )
        for token in ("mhk_live_oauth_fixture", "mhk_live_api_key_fixture"):
            response = await self.client.post(
                "/",
                content=body,
                headers={"Authorization": f"Bearer {token}"},
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["body"], body.decode())
            self.assertEqual(response.json()["authorization"], f"Bearer {token}")

    async def test_discovery_points_at_the_web_app_authorization_server(self):
        resource = await self.client.get("/.well-known/oauth-protected-resource")
        self.assertEqual(resource.json()["resource"], RESOURCE)
        self.assertEqual(
            resource.json()["authorization_servers"], [AUTHORIZATION_SERVER_URL]
        )

        legacy = await self.client.get("/.well-known/oauth-authorization-server")
        self.assertEqual(legacy.status_code, 302)
        self.assertEqual(
            legacy.headers["location"],
            f"{AUTHORIZATION_SERVER_URL}/.well-known/oauth-authorization-server",
        )

    async def test_jsonrpc_batch_with_tool_call_receives_bearer_challenge(self):
        for payload in (
            [{"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "ping", "arguments": {}}}],
            [
                {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "ping", "arguments": {}}},
            ],
        ):
            with self.subTest(payload=payload):
                response = await self.client.post("/", json=payload)
                self.assertEqual(response.status_code, 401)
                self.assertEqual(response.json(), {"error": "unauthorized"})
                self.assertEqual(
                    response.headers["www-authenticate"],
                    'Bearer resource_metadata="https://mcp.example/.well-known/oauth-protected-resource"',
                )

        discovery_batch = b'[{"jsonrpc":"2.0","id":1,"method":"tools/list"}]'
        allowed = await self.client.post("/", content=discovery_batch)
        self.assertEqual(allowed.status_code, 200)
        self.assertEqual(allowed.json()["body"], discovery_batch.decode())

    async def test_unauthenticated_post_body_sniff_is_bounded(self):
        oversized = b"x" * (MAX_UNAUTHENTICATED_POST_BYTES + 1)
        challenged = await self.client.post("/", content=oversized)
        self.assertEqual(challenged.status_code, 401)
        self.assertEqual(challenged.json(), {"error": "unauthorized"})
        self.assertEqual(
            challenged.headers["www-authenticate"],
            'Bearer resource_metadata="https://mcp.example/.well-known/oauth-protected-resource"',
        )

        # Authenticated callers bypass the unauthenticated sniff cap.
        authorized = await self.client.post(
            "/", content=oversized, headers={"Authorization": "Bearer sk_test"}
        )
        self.assertEqual(authorized.status_code, 200)
        self.assertEqual(len(authorized.json()["body"]), len(oversized))

        # Chunked unauthenticated POST without Content-Length stops reading as soon as cap is exceeded.
        app_called = False

        async def downstream(scope, receive, send):
            nonlocal app_called
            app_called = True

        middleware = MCPBearerChallengeMiddleware(
            downstream, self.oauth, max_unauthenticated_post_bytes=64
        )
        chunks_read = 0
        sent = []

        async def receive():
            nonlocal chunks_read
            chunks_read += 1
            return {"type": "http.request", "body": b"a" * 40, "more_body": chunks_read < 10}

        async def send(message):
            sent.append(message)

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "https",
            "path": "/",
            "raw_path": b"/",
            "query_string": b"",
            "headers": [(b"host", b"mcp.example")],
        }
        await middleware(scope, receive, send)
        self.assertFalse(app_called)
        self.assertEqual(chunks_read, 2)
        self.assertEqual(sent[0]["status"], 401)
        headers = {name.decode("latin-1").lower(): value.decode("latin-1") for name, value in sent[0]["headers"]}
        self.assertEqual(
            headers["www-authenticate"],
            'Bearer resource_metadata="https://mcp.example/.well-known/oauth-protected-resource"',
        )

    async def test_tool_oauth_middleware_handles_auth_errors_outside_http_and_validates_settings(self):
        with self.assertRaisesRegex(RuntimeError, "MCP_OAUTH_ISSUER_URL must be an HTTPS URL"):
            MCPToolOAuthMiddleware(settings=OAuthSettings(issuer_url="http://evil.example"))

        context = MiddlewareContext(
            message=mt.CallToolRequestParams(name="get_account_info", arguments={}),
            method="tools/call",
        )
        middleware = MCPToolOAuthMiddleware(settings=OAuthSettings())

        async def unexpected(_context):
            self.fail("call_next should not run when current_authorization_header raises AuthError")

        with patch("mcp_magichour.oauth_compat.current_authorization_header", side_effect=AuthError("missing")):
            result = await middleware.on_call_tool(context, unexpected)
        self.assertTrue(result.is_error)
        self.assertEqual(result.content[0].text, "Authentication required.")
        self.assertIsNone(result.meta)

        request = httpx.Request("GET", "https://api.example/v1/account", headers={"Authorization": "Bearer expired"})
        response = httpx.Response(401, request=request)

        async def fail_401(_context):
            raise httpx.HTTPStatusError("unauthorized", request=request, response=response)

        with patch("mcp_magichour.oauth_compat.current_authorization_header", return_value="Bearer expired"):
            result_401 = await middleware.on_call_tool(context, fail_401)
        self.assertTrue(result_401.is_error)
        self.assertIn("HTTP 401", result_401.content[0].text)
        self.assertIsNone(result_401.meta)

        configured = MCPToolOAuthMiddleware(settings=OAuthSettings(issuer_url="https://mcp.example/"))
        with patch("mcp_magichour.oauth_compat.current_authorization_header", side_effect=AuthError("missing")):
            configured_result = await configured.on_call_tool(context, unexpected)
        self.assertTrue(configured_result.is_error)
        self.assertEqual(
            configured_result.meta,
            {
                "mcp/www_authenticate": [
                    'Bearer resource_metadata="https://mcp.example/.well-known/oauth-protected-resource", '
                    'error="invalid_token", error_description="Authentication required"'
                ]
            },
        )


if __name__ == "__main__":
    unittest.main()
