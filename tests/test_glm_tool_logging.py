"""#277 logging: GLM tool-call summary + Brave fallback: python -m unittest discover -s tests -p test_glm_tool_logging.py."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from modules import copilot


class BraveFallbackLoggingTests(unittest.IsolatedAsyncioTestCase):
    async def test_brave_failure_logs_warning_and_falls_back(self):
        # A Brave search error must be logged (the old code only put it in
        # the Discord debug line), then fall back to Google.
        cog = copilot.Copilot.__new__(copilot.Copilot)
        cog.ai_cache = SimpleNamespace(
            get_setting=AsyncMock(return_value="brave-key"))
        cog.brave_search = AsyncMock(side_effect=RuntimeError("brave down"))
        cog.bot = SimpleNamespace(
            logger=Mock(),
            utils=SimpleNamespace(google_for_urls=AsyncMock(return_value=[])),
        )
        ctx = SimpleNamespace(guild=SimpleNamespace(id=1))
        result = await cog._web_search(
            ctx, "test query", {"search_max_tokens": 5000}, [], False)
        cog.bot.logger.warning.assert_called_once()
        self.assertIn("Brave search failed",
                      cog.bot.logger.warning.call_args.args[0])
        # Google fallback returned nothing -> empty web context, no crash.
        self.assertEqual(result, "")


class GlmToolSummaryTests(unittest.IsolatedAsyncioTestCase):
    async def test_turn_logs_summary_of_tools_used(self):
        # A !glm turn that calls tools must leave one INFO line in the log
        # naming the tools, so the bot can see what it did via get_bot_logs.
        cog = copilot.Copilot.__new__(copilot.Copilot)
        cog.bot = SimpleNamespace(logger=Mock())
        # First call requests a tool, second returns the final answer.
        cog.glm_provider = SimpleNamespace(chat=AsyncMock(side_effect=[
            {"choices": [{"message": {"tool_calls": [
                {"id": "1", "function": {"name": "web_search"}}]}}]},
            {"choices": [{"message": {"content": "done"}}]},
        ]))
        cog._glm_tool_result = AsyncMock(return_value="tool result")
        payload = {"messages": []}
        settings = {"glm_max_tool_rounds": 20}
        await cog._glm_chat_with_tools(
            SimpleNamespace(), payload, settings, [], False)
        cog.bot.logger.info.assert_called_once()
        args = cog.bot.logger.info.call_args.args
        self.assertIn("glm turn used tools", args[0])
        self.assertIn("web_search", args[1])

    async def test_turn_without_tools_logs_nothing(self):
        # A turn that never calls tools must not emit the summary line.
        cog = copilot.Copilot.__new__(copilot.Copilot)
        cog.bot = SimpleNamespace(logger=Mock())
        cog.glm_provider = SimpleNamespace(chat=AsyncMock(side_effect=[
            {"choices": [{"message": {"content": "done"}}]},
        ]))
        cog._glm_tool_result = AsyncMock(return_value="tool result")
        payload = {"messages": []}
        settings = {"glm_max_tool_rounds": 20}
        await cog._glm_chat_with_tools(
            SimpleNamespace(), payload, settings, [], False)
        cog.bot.logger.info.assert_not_called()


if __name__ == "__main__":
    unittest.main()
