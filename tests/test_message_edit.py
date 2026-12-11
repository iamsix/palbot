"""Embed-only edit regressions: python -m unittest discover -s tests -p test_message_edit.py."""

import importlib
import sys
import types
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch


def _load_palbot():
    """Import palbot with a stubbed config package and no-op logging setup.

    The repo ships only config/config.py.example, and the module-level
    logging.basicConfig would create logfiles/ — both are stubbed out so the
    event-handler logic can be exercised offline.
    """
    config_pkg = types.ModuleType("config")
    config_inner = types.ModuleType("config.config")
    config_inner.token = "stub-token"
    config_pkg.config = config_inner
    sys.modules.setdefault("config", config_pkg)
    sys.modules.setdefault("config.config", config_inner)
    # palbot.py constructs and runs the bot at module level; keep import offline.
    with patch("logging.basicConfig"), \
            patch("discord.ext.commands.Bot.run", return_value=None), \
            patch("discord.Client.run", return_value=None):
        return importlib.import_module("palbot")


def message(msg_id, content, embeds=None):
    return SimpleNamespace(
        id=msg_id, content=content,
        embeds=embeds or [], attachments=[],
        author=SimpleNamespace(id=9, display_name="Alice", roles=[]),
    )


class MessageEditTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.palbot = _load_palbot()

    def make_bot(self):
        # Skip Bot.__init__; on_message_edit only touches these attributes.
        bot = self.palbot.PalBot.__new__(self.palbot.PalBot)
        bot.recent_posts = {}
        bot.command_prefix = ["!"]
        bot.utils = SimpleNamespace(MoreContext=object)
        bot.invoke = AsyncMock()
        bot.get_context = AsyncMock(return_value=SimpleNamespace())
        return bot

    async def test_embed_only_update_does_not_rerun_command(self):
        # Discord attaching a link-preview embed to a sent message fires
        # MESSAGE_UPDATE with identical content; that must not re-run the
        # command (previously every preview event spawned a new invocation).
        bot = self.make_bot()
        before = message(1, "!glm what is this https://github.com/iamsix/palbot/pull/243")
        after = message(1, before.content, embeds=[SimpleNamespace(type="rich")])
        await self.palbot.PalBot.on_message_edit(bot, before, after)
        bot.invoke.assert_not_awaited()

    async def test_typo_fix_still_reruns_command(self):
        bot = self.make_bot()
        before = message(2, "!glm halp")
        after = message(2, "!glm help")
        await self.palbot.PalBot.on_message_edit(bot, before, after)
        bot.invoke.assert_awaited_once()

    async def test_non_command_edit_ignored(self):
        bot = self.make_bot()
        before = message(3, "hello")
        after = message(3, "hello there")
        await self.palbot.PalBot.on_message_edit(bot, before, after)
        bot.invoke.assert_not_awaited()

    async def test_tracked_message_content_edit_reinvokes_with_override(self):
        bot = self.make_bot()
        bot_msg = Mock()
        bot.recent_posts[4] = (bot_msg, None)
        before = message(4, "!glm old question")
        after = message(4, "!glm new question")
        await self.palbot.PalBot.on_message_edit(bot, before, after)
        bot.invoke.assert_awaited_once()
        ctx = bot.invoke.await_args.args[0]
        self.assertEqual(ctx.override_send_for_edit, (after, bot_msg))

    async def test_tracked_message_embed_only_update_does_not_rerun(self):
        # A slow-resolving preview attaching after the bot already replied
        # must not re-run the command either.
        bot = self.make_bot()
        bot.recent_posts[5] = (Mock(), None)
        before = message(5, "!glm hi https://example.com")
        after = message(5, before.content, embeds=[SimpleNamespace(type="image")])
        await self.palbot.PalBot.on_message_edit(bot, before, after)
        bot.invoke.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()