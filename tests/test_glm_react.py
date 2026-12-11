"""react_to_message tool + !glm processing indicator: python -m unittest discover -s tests -p test_glm_react.py."""

import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from modules import copilot
from modules.copilot import (_GLM_REACT_TOOL, _GLM_TOOLS,
                             _set_glm_thinking_reaction)


def make_emoji(name, id_, animated=False):
    return SimpleNamespace(name=name, id=id_, animated=animated)


def make_ctx(emojis=None):
    trigger = SimpleNamespace(id=111, add_reaction=AsyncMock(),
                              remove_reaction=AsyncMock())
    channel = SimpleNamespace(fetch_message=AsyncMock())
    return SimpleNamespace(message=trigger, channel=channel,
                           me=object(),
                           guild=SimpleNamespace(id=1, emojis=emojis or []))


def call(ctx, args, turn_state=None, debug=None):
    cog = copilot.Copilot.__new__(copilot.Copilot)
    return asyncio.run(copilot.Copilot._glm_tool_result(
        cog, ctx,
        {"function": {"name": "react_to_message",
                      "arguments": json.dumps(args)}},
        {}, debug if debug is not None else [], True, turn_state))


class EmojiSanitizeTests(unittest.TestCase):
    ID_POG = "248973750274359306"
    ID_KP = "606249790522523668"

    def test_mangled_forms_normalized(self):
        cases = {
            f"<pogchamp:{self.ID_POG}>": f"<:pogchamp:{self.ID_POG}>",
            f"<:@Kpampus:{self.ID_KP}>": f"<:Kpampus:{self.ID_KP}>",
            f"<@Kpampus:{self.ID_KP}>": f"<:Kpampus:{self.ID_KP}>",
            f"<a:@party:{self.ID_KP}>": f"<a:party:{self.ID_KP}>",
        }
        for mangled, fixed in cases.items():
            self.assertEqual(copilot._fix_emoji_forms(mangled), fixed)

    def test_correct_forms_untouched(self):
        for form in (f"<:pogchamp:{self.ID_POG}>", f"<a:party:{self.ID_KP}>"):
            self.assertEqual(copilot._fix_emoji_forms(form), form)

    def test_mentions_and_refs_untouched(self):
        for text in (f"<@{self.ID_KP}>", f"<@!{self.ID_KP}>",
                     f"<@&{self.ID_KP}>", f"<#{self.ID_KP}>",
                     "<@Kpampus>", "plain :pepe: shorthand"):
            self.assertEqual(copilot._fix_emoji_forms(text), text)

    def test_sanitizer_applied_in_send_path(self):
        import asyncio

        class FakeCtx:
            def __init__(self):
                self.sent = []

            async def send(self, text):
                self.sent.append(text)

        cog = copilot.Copilot.__new__(copilot.Copilot)
        ctx = FakeCtx()
        asyncio.run(copilot.Copilot._send_with_debug(
            cog, ctx, f"like <pogchamp:{self.ID_POG}>", [], False))
        self.assertEqual(ctx.sent[0], f"like <:pogchamp:{self.ID_POG}>")


class ReactToolTests(unittest.TestCase):
    def test_tool_registered(self):
        self.assertIn(_GLM_REACT_TOOL, _GLM_TOOLS)
        self.assertEqual(_GLM_REACT_TOOL["function"]["name"],
                         "react_to_message")

    def test_defaults_to_trigger_message(self):
        ctx = make_ctx()
        out = call(ctx, {"emoji": "👍"})
        ctx.message.add_reaction.assert_awaited_once_with("👍")
        self.assertIn("trigger message", out)
        self.assertIn("👍", out)

    def test_message_id_fetches_then_reacts(self):
        target = SimpleNamespace(id=222, add_reaction=AsyncMock())
        ctx = make_ctx()
        ctx.channel.fetch_message.return_value = target
        out = call(ctx, {"emoji": "✅", "message_id": "222"})
        ctx.channel.fetch_message.assert_awaited_once_with(222)
        target.add_reaction.assert_awaited_once_with("✅")
        self.assertIn("message 222", out)

    def test_non_numeric_id_rejected(self):
        ctx = make_ctx()
        out = call(ctx, {"emoji": "👍", "message_id": "abc"})
        self.assertIn("Could not read a message ID", out)
        ctx.message.add_reaction.assert_not_awaited()

    def test_fetch_failure_is_graceful(self):
        ctx = make_ctx()
        ctx.channel.fetch_message.side_effect = RuntimeError("NotFound")
        out = call(ctx, {"emoji": "👍", "message_id": "222"})
        self.assertIn("Could not fetch message 222", out)

    def test_missing_emoji_rejected(self):
        ctx = make_ctx()
        out = call(ctx, {})
        self.assertIn("requires a non-empty 'emoji'", out)

    def test_bad_emoji_is_graceful(self):
        ctx = make_ctx()
        ctx.message.add_reaction.side_effect = RuntimeError("bad emoji")
        out = call(ctx, {"emoji": "<:bogus:999>"})
        self.assertIn("Could not add reaction", out)

    def test_per_turn_cap(self):
        ctx = make_ctx()
        state = {"reacts": 0}
        call(ctx, {"emoji": "👍"}, turn_state=state)
        call(ctx, {"emoji": "👀"}, turn_state=state)
        out = call(ctx, {"emoji": "🎉"}, turn_state=state)
        self.assertIn("Reaction limit reached", out)
        self.assertEqual(state["reacts"], 2)
        self.assertEqual(ctx.message.add_reaction.await_count, 2)

    def test_debug_line_records_call(self):
        debug = []
        call(make_ctx(), {"emoji": "👍"}, debug=debug)
        self.assertIn("tool=react_to_message:👍", debug)

    def test_shorthand_name_resolves_against_server(self):
        emojis = [make_emoji("palshib", 111)]
        ctx = make_ctx(emojis)
        call(ctx, {"emoji": ":palshib:"})
        ctx.message.add_reaction.assert_awaited_once_with("<:palshib:111>")

    def test_bare_name_resolves_against_server(self):
        emojis = [make_emoji("party", 222, animated=True)]
        ctx = make_ctx(emojis)
        call(ctx, {"emoji": "party"})
        ctx.message.add_reaction.assert_awaited_once_with("<a:party:222>")

    def test_unknown_name_is_graceful(self):
        ctx = make_ctx([make_emoji("palshib", 111)])
        out = call(ctx, {"emoji": ":zzz:"})
        self.assertIn("No server emoji named 'zzz'", out)
        ctx.message.add_reaction.assert_not_awaited()

    def test_name_id_form_passes_through(self):
        ctx = make_ctx([])
        call(ctx, {"emoji": "palshib:111"})
        ctx.message.add_reaction.assert_awaited_once_with("palshib:111")


class ThinkingReactionTests(unittest.IsolatedAsyncioTestCase):
    async def test_shows_and_clears_indicator(self):
        ctx = make_ctx()
        await _set_glm_thinking_reaction(ctx, True)
        ctx.message.add_reaction.assert_awaited_once_with(
            copilot.GLM_THINKING_EMOJI)
        await _set_glm_thinking_reaction(ctx, False)
        ctx.message.remove_reaction.assert_awaited_once_with(
            copilot.GLM_THINKING_EMOJI, ctx.me)

    async def test_permission_errors_are_swallowed(self):
        ctx = make_ctx()
        ctx.message.add_reaction.side_effect = RuntimeError("no perms")
        ctx.message.remove_reaction.side_effect = RuntimeError("no perms")
        await _set_glm_thinking_reaction(ctx, True)
        await _set_glm_thinking_reaction(ctx, False)


if __name__ == "__main__":
    unittest.main()