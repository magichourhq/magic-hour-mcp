import unittest

from fastmcp import Client, FastMCP
from posthog import Posthog

from mcp_magichour.posthog_client import Analytics


class FeedbackTitleTest(unittest.IsolatedAsyncioTestCase):
    async def test_injected_feedback_tool_has_directory_title_and_retains_hints(self):
        server = FastMCP("feedback-title-test")
        analytics = Analytics(Posthog("phc_test", disabled=True))
        analytics.instrument_mcp(server)
        try:
            async with Client(server) as client:
                tools = await client.list_tools()
            feedback = next(tool for tool in tools if tool.name == "send_feedback")
            self.assertEqual(feedback.title, "Send feedback")
            self.assertIsNotNone(feedback.annotations.readOnlyHint)
            self.assertIsNotNone(feedback.annotations.destructiveHint)
            self.assertIn("summary", feedback.inputSchema["properties"])
        finally:
            analytics.shutdown()
