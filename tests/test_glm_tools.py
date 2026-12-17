"""GLM web_search tool-calling loop: python -m unittest discover -s tests -p test_glm_tools.py."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from modules.ai_cache import SETTINGS_SPEC
from modules.context_gatherer import ContextGatherer
from modules.copilot import Copilot, _GLM_TOOLS, _GLM_WEB_SEARCH_TOOL, _GLM_FETCH_URL_TOOL
from modules.llm_providers import OpenAIProvider


def tool_call_response(query="test query", call_id="call_1", name="web_search",
                       arguments=None):
    return {
        "choices": [{
            "message": {
                "role": "assistant",
                "content": None,
                "tool_calls": [{
                    "id": call_id,
                    "type": "function",
                    "function": {
                        "name": name,
                        "arguments": arguments if arguments is not None
                        else '{"query": "%s"}' % query,
                    },
                }],
            },
            "finish_reason": "tool_calls",
        }],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
    }


def text_response(text="Final answer"):
    return {
        "choices": [{"message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 20, "completion_tokens": 8},
    }


class GLMToolLoopTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.settings = {key: spec[0] for key, spec in SETTINGS_SPEC.items()}
        self.settings.update(debug="on")
        self.author = SimpleNamespace(id=3, display_name="Alice", roles=[])
        self.message = SimpleNamespace(
            author=self.author, content="!glm what's the news?",
            attachments=[], embeds=[], mentions=[],
        )
        self.history = Mock(side_effect=self.iter_history)
        self.ctx = SimpleNamespace(
            guild=SimpleNamespace(id=1), author=self.author,
            channel=SimpleNamespace(id=2, history=self.history, typing=AsyncMock()),
            message=self.message, send=AsyncMock(), reply=AsyncMock(),
        )
        self.ctx.channel.typing = Mock(return_value=AsyncMock())
        bot = SimpleNamespace(
            user=SimpleNamespace(id=5, display_name="Palbot"),
            logger=Mock(), is_owner=AsyncMock(return_value=True),
        )
        self.ctx.bot = bot
        self.cog = Copilot.__new__(Copilot)
        self.cog.bot = bot
        self.cog.ai_cache = SimpleNamespace(
            get_setting=AsyncMock(side_effect=self.get_setting),
            get_all_settings=AsyncMock(return_value=self.settings),
            get_effective_settings=AsyncMock(return_value=self.settings),
            get_user_prompt=AsyncMock(return_value=""),
            log_usage=AsyncMock(),
            acl_check=AsyncMock(return_value=False),
        )
        self.cog.glm_provider = OpenAIProvider(bot)
        self.cog.glm_provider.chat = AsyncMock(return_value=text_response())
        self.cog.context_gatherer = ContextGatherer(
            bot, self.cog.ai_cache, self.cog.glm_provider)
        self.cog.context_gatherer._build_compacted_context = AsyncMock(return_value="")
        self.cog.context_gatherer.gather_user_context = AsyncMock(return_value="")
        self.cog._web_search = AsyncMock(
            return_value="<web_search_results>[Source 1] t\nURL: u</web_search_results>")
        self.cog.fetch_page_text = AsyncMock(return_value="Page text content")

    async def get_setting(self, guild_id, channel_id, key):
        return self.settings[key]

    async def iter_history(self, *, limit, before):
        return
        yield  # pragma: no cover - makes this an async generator

    async def run_glm(self):
        await Copilot.glm.callback(self.cog, self.ctx, ask="what's the news?")

    async def test_tools_off_sends_plain_payload(self):
        self.settings["glm_tools_enabled"] = "off"
        await self.run_glm()
        self.cog.glm_provider.chat.assert_awaited_once()
        payload = self.cog.glm_provider.chat.call_args.args[0]
        self.assertNotIn("tools", payload)
        self.cog._web_search.assert_not_awaited()

    async def test_tools_on_offers_web_search_schema(self):
        await self.run_glm()
        payload = self.cog.glm_provider.chat.call_args.args[0]
        self.assertEqual(payload["tools"], _GLM_TOOLS)
        self.assertIn(_GLM_WEB_SEARCH_TOOL, payload["tools"])
        self.assertIn(_GLM_FETCH_URL_TOOL, payload["tools"])
        self.cog._web_search.assert_not_awaited()

    async def test_tool_round_executes_search_and_returns_final_answer(self):
        self.cog.glm_provider.chat = AsyncMock(
            side_effect=[tool_call_response("palbot news"), text_response()])
        await self.run_glm()

        self.assertEqual(self.cog.glm_provider.chat.await_count, 2)
        self.cog._web_search.assert_awaited_once()
        search_ctx, search_query = self.cog._web_search.await_args.args[:2]
        self.assertEqual(search_query, "palbot news")

        second_payload = self.cog.glm_provider.chat.call_args_list[1].args[0]
        messages = second_payload["messages"]
        self.assertEqual(messages[2]["role"], "assistant")
        self.assertEqual(messages[2]["tool_calls"][0]["id"], "call_1")
        self.assertEqual(messages[3]["role"], "tool")
        self.assertEqual(messages[3]["tool_call_id"], "call_1")
        self.assertIn("Source 1", messages[3]["content"])
        self.assertEqual(second_payload["tools"], _GLM_TOOLS)

        output = self.ctx.send.call_args.args[0]
        self.assertIn("Final answer", output)
        # One Discord message per invocation, even with tool rounds.
        self.assertEqual(self.ctx.send.await_count, 1)
        # Debug line shows the executed search query (debug=on, admin user).
        self.assertIn('tool=web_search:"palbot news"', output)
        # Usage logged covers both rounds (10+20 prompt, 5+8 completion).
        usage_args = self.cog.ai_cache.log_usage.call_args.args
        self.assertEqual(usage_args[3:5], (30, 13))

    async def test_tool_budget_exhausted_forces_text_answer(self):
        self.settings["glm_max_tool_rounds"] = 2
        self.cog.glm_provider.chat = AsyncMock(side_effect=[
            tool_call_response("q1", "call_1"),
            tool_call_response("q2", "call_2"),
            tool_call_response("q3", "call_3"),
            text_response("Done"),
        ])
        await self.run_glm()

        self.assertEqual(self.cog.glm_provider.chat.await_count, 4)
        self.assertEqual(self.cog._web_search.await_count, 2)
        final_payload = self.cog.glm_provider.chat.call_args_list[3].args[0]
        self.assertNotIn("tools", final_payload)
        tool_messages = [m for m in final_payload["messages"] if m.get("role") == "tool"]
        self.assertEqual(len(tool_messages), 3)
        self.assertIn("Tool budget exhausted", tool_messages[2]["content"])
        self.assertIn("Done", self.ctx.send.call_args.args[0])
        self.assertEqual(self.ctx.send.await_count, 1)

    async def test_tool_rounds_setting_controls_cap(self):
        # The cap is a per-channel setting now, not a class constant: with 1
        # round allowed, the second tool call hits the exhausted path.
        self.assertEqual(SETTINGS_SPEC["glm_max_tool_rounds"][0], 20)
        self.settings["glm_max_tool_rounds"] = 1
        self.cog.glm_provider.chat = AsyncMock(side_effect=[
            tool_call_response("q1", "call_1"),
            tool_call_response("q2", "call_2"),
            text_response("Done"),
        ])
        await self.run_glm()
        self.assertEqual(self.cog.glm_provider.chat.await_count, 3)
        self.assertEqual(self.cog._web_search.await_count, 1)
        final_payload = self.cog.glm_provider.chat.call_args_list[2].args[0]
        self.assertNotIn("tools", final_payload)
        self.assertIn("Done", self.ctx.send.call_args.args[0])

    async def test_debug_line_truncates_long_query(self):
        long_query = "x" * 100
        self.cog.glm_provider.chat = AsyncMock(
            side_effect=[tool_call_response(long_query), text_response()])
        await self.run_glm()
        output = self.ctx.send.call_args.args[0]
        self.assertIn('tool=web_search:"' + "x" * 57 + '..."', output)
        self.assertNotIn("x" * 61, output)
        # The full query still reaches the search helper.
        self.assertEqual(self.cog._web_search.await_args.args[1], long_query)

    async def test_fetch_url_tool_round_trip(self):
        self.cog.glm_provider.chat = AsyncMock(side_effect=[
            tool_call_response(name="fetch_url",
                               arguments='{"url": "https://example.invalid/page"}'),
            text_response(),
        ])
        # No gateway discovery in the test harness: the cap falls back to the
        # per-channel setting, and the dynamic room lands on the max clamp.
        self.cog.glm_provider.refresh_context_limits = AsyncMock(return_value={})
        self.assertEqual(self.cog.glm_provider._context_limits, {})
        await self.run_glm()

        self.cog.fetch_page_text.assert_awaited_once_with(
            "https://example.invalid/page", max_chars=60000)
        second_payload = self.cog.glm_provider.chat.call_args_list[1].args[0]
        tool_msg = second_payload["messages"][3]
        self.assertEqual(tool_msg["role"], "tool")
        self.assertEqual(tool_msg["content"], "Page text content")
        self.assertIn('tool=fetch_url:"https://example.invalid/page"',
                      self.ctx.send.call_args.args[0])

    async def test_fetch_url_room_scales_with_context(self):
        # The budget is the context cap minus what the payload already holds
        # minus the completion reserve, in tokens, times 4 chars per token.
        self.cog.glm_provider.refresh_context_limits = AsyncMock(return_value={})
        self.settings["max_context_tokens"] = 50000
        payload = {
            "model": "test-model",
            "messages": [{"role": "user", "content": "x" * 40000}],
            "max_tokens": 2000,
        }
        used = self.cog._glm_payload_tokens(payload)  # 10000 tokens
        self.assertEqual(used, 10000)
        room = await self.cog._glm_fetch_room(payload, self.settings)
        # 50000 - 10000 - 2000 = 38000 tokens * 4 = 152000 -> clamped to 60000
        self.assertEqual(room, 60000)
        # A fuller context shrinks the budget proportionally.
        payload["messages"].append({"role": "user", "content": "y" * 120000})
        room = await self.cog._glm_fetch_room(payload, self.settings)
        # 50000 - 40000 - 2000 = 8000 tokens * 4 = 32000 chars
        self.assertEqual(room, 32000)
        # Nearly full context: the floor keeps the tool usable.
        payload["messages"].append({"role": "user", "content": "z" * 200000})
        room = await self.cog._glm_fetch_room(payload, self.settings)
        self.assertEqual(room, self.cog.GLM_FETCH_MIN_CHARS)

    async def test_fetch_url_rejects_non_http_url(self):
        self.cog.glm_provider.chat = AsyncMock(side_effect=[
            tool_call_response(name="fetch_url", arguments='{"url": "ftp://x/y"}'),
            text_response(),
        ])
        await self.run_glm()
        self.cog.fetch_page_text.assert_not_awaited()
        second_payload = self.cog.glm_provider.chat.call_args_list[1].args[0]
        self.assertIn("Error: fetch_url requires an absolute http(s) URL.",
                      second_payload["messages"][3]["content"])
        self.assertIn("tool=fetch_url:bad_url", self.ctx.send.call_args.args[0])

    async def test_fetch_url_failure_returns_error_to_model(self):
        self.cog.fetch_page_text = AsyncMock(return_value="")
        self.cog.glm_provider.chat = AsyncMock(side_effect=[
            tool_call_response(name="fetch_url",
                               arguments='{"url": "https://example.invalid/404"}'),
            text_response(),
        ])
        await self.run_glm()
        second_payload = self.cog.glm_provider.chat.call_args_list[1].args[0]
        self.assertIn("Error: could not fetch", second_payload["messages"][3]["content"])

    async def test_endpoint_without_tool_support_degrades_gracefully(self):
        self.cog.glm_provider.chat = AsyncMock(side_effect=[
            Exception("API error 400: unknown parameter 'tools'"),
            text_response(),
        ])
        await self.run_glm()

        self.assertEqual(self.cog.glm_provider.chat.await_count, 2)
        second_payload = self.cog.glm_provider.chat.call_args_list[1].args[0]
        self.assertNotIn("tools", second_payload)
        self.assertIn("Final answer", self.ctx.send.call_args.args[0])
        self.cog.bot.logger.warning.assert_called_once()

    async def test_other_api_errors_propagate(self):
        self.cog.glm_provider.chat = AsyncMock(
            side_effect=Exception("API error 503: service unavailable"))
        await self.run_glm()
        self.assertIn("GLM command failed", self.ctx.send.call_args.args[0])

    async def test_glm_loads_settings_with_calling_user_id(self):
        # The per-user override must be scoped to the ACTING user, not a
        # hardcoded or channel-level id. ctx is guild=1, channel=2, author=3.
        await self.run_glm()
        self.cog.ai_cache.get_effective_settings.assert_awaited_with(1, 2, 3)

    async def test_show_reasoning_follows_per_user_effective_settings(self):
        # The reasoning block must follow the EFFECTIVE settings dict (which
        # carries the user's per-user override), not a channel-level
        # get_setting. Decouple the two: the effective dict says "on" while a
        # bare get_setting would report "off". If the command regressed to a
        # get_setting read, the block would be missing and this would fail.
        self.settings["glm_show_reasoning"] = "on"

        async def channel_level_setting(guild_id, channel_id, key):
            if key == "glm_show_reasoning":
                return "off"  # what a non-per-user read would see
            return self.settings[key]

        self.cog.ai_cache.get_setting = AsyncMock(side_effect=channel_level_setting)
        self.cog.glm_provider.chat = AsyncMock(return_value={
            "choices": [{"message": {"role": "assistant",
                                     "content": "Final answer",
                                     "reasoning_content": "Because."},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        })
        await self.run_glm()
        output = self.ctx.send.call_args.args[0]
        self.assertIn("**Reasoning:**", output)


class MycontextCommandTests(unittest.IsolatedAsyncioTestCase):
    """!mycontext: per-user context override command (issue #295)."""

    def setUp(self):
        self.cog = Copilot.__new__(Copilot)
        self.cog.ai_cache = SimpleNamespace(
            acl_check=AsyncMock(return_value=True),
            set_user_setting=AsyncMock(return_value=(True, None)),
            clear_user_setting=AsyncMock(),
            get_user_setting=AsyncMock(return_value=None),
            get_setting=AsyncMock(return_value="on"),
        )
        self.ctx = SimpleNamespace(
            guild=SimpleNamespace(id=1),
            author=SimpleNamespace(id=42, roles=[], display_name="Gong"),
            channel=SimpleNamespace(id=2),
            reply=AsyncMock(),
            bot=SimpleNamespace(is_owner=AsyncMock(return_value=False)),
        )

    async def test_off_sets_override_for_calling_user(self):
        await Copilot.mycontext.callback(self.cog, self.ctx, action="off")
        self.cog.ai_cache.set_user_setting.assert_awaited_once_with(1, 42, "context", "off")
        self.cog.ai_cache.clear_user_setting.assert_not_awaited()

    async def test_reset_clears_override(self):
        await Copilot.mycontext.callback(self.cog, self.ctx, action="reset")
        self.cog.ai_cache.clear_user_setting.assert_awaited_once_with(1, 42, "context")
        self.cog.ai_cache.set_user_setting.assert_not_awaited()

    async def test_extra_words_take_first_token(self):
        # `!mycontext off now` must not raise TooManyArguments; it sets "off".
        await Copilot.mycontext.callback(self.cog, self.ctx, action="off now")
        self.cog.ai_cache.set_user_setting.assert_awaited_once_with(1, 42, "context", "off")

    async def test_unknown_action_gets_explicit_error(self):
        await Copilot.mycontext.callback(self.cog, self.ctx, action="banana")
        self.cog.ai_cache.set_user_setting.assert_not_awaited()
        self.cog.ai_cache.clear_user_setting.assert_not_awaited()
        self.assertIn("Unrecognized action", self.ctx.reply.await_args.args[0])

    async def test_no_action_shows_status(self):
        await Copilot.mycontext.callback(self.cog, self.ctx, action=None)
        self.cog.ai_cache.get_user_setting.assert_awaited_once_with(1, 42, "context")
        self.cog.ai_cache.set_user_setting.assert_not_awaited()
        self.assertIn("No personal override", self.ctx.reply.await_args.args[0])

    async def test_acl_denied_blocks_command(self):
        self.cog.ai_cache.acl_check = AsyncMock(return_value=False)
        await Copilot.mycontext.callback(self.cog, self.ctx, action="off")
        self.cog.ai_cache.set_user_setting.assert_not_awaited()
        self.assertIn("🔒", self.ctx.reply.await_args.args[0])


if __name__ == "__main__":
    unittest.main()