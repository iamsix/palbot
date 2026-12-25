"""DM context resolution for the AI commands (!glm/!clai/!sglm/!sclai):
python -m unittest discover -s tests -p test_dm_context.py.

Verifies that a DM context (no guild) resolves to the bot's single guild via
_DMContextShim, that the shim keeps settings/history keyed to a representative
server channel while routing the reply + typing indicator to the DM, and that
a guild context passes through untouched.
"""
import asyncio
import unittest
from types import SimpleNamespace

from modules.copilot import Copilot, _DMContextShim


def _guild_with_channel():
    channel = SimpleNamespace(id=42)
    channel.permissions_for = lambda me: SimpleNamespace(read_message_history=True)
    guild = SimpleNamespace(id=1, me=SimpleNamespace(id=99), text_channels=[channel])
    return guild, channel


def _cog(guild):
    cog = Copilot.__new__(Copilot)
    cog.bot = SimpleNamespace(guilds=[guild] if guild else [], cogs={},
                              get_channel=lambda cid: None)
    return cog


class DMContextTests(unittest.TestCase):
    def test_guild_context_passes_through_unchanged(self):
        guild, _ = _guild_with_channel()
        cog = _cog(guild)
        ctx = SimpleNamespace(guild=guild, channel=SimpleNamespace(id=42))
        self.assertIs(asyncio.run(cog._ai_context(ctx)), ctx)

    def test_dm_context_resolves_to_single_guild_shim(self):
        guild, channel = _guild_with_channel()
        cog = _cog(guild)
        dm_channel = SimpleNamespace(id=7, typing=lambda: "dm-typing")
        dm_ctx = SimpleNamespace(guild=None, channel=dm_channel,
                                 author=SimpleNamespace(id=5))
        shim = asyncio.run(cog._ai_context(dm_ctx))
        self.assertIsInstance(shim, _DMContextShim)
        self.assertIs(shim.guild, guild)
        # settings/history key off the server channel ...
        self.assertEqual(shim.channel.id, channel.id)
        # ... but the typing indicator (and thus the visible activity) is the DM
        self.assertEqual(shim.channel.typing(), "dm-typing")
        # everything else still targets the DM
        self.assertIs(shim.author, dm_ctx.author)
        self.assertIs(shim.channel._dm_channel, dm_channel)

    def test_dm_without_any_server_returns_none(self):
        cog = _cog(None)
        dm_ctx = SimpleNamespace(guild=None, channel=SimpleNamespace(id=7),
                                 author=SimpleNamespace(id=5))
        self.assertIsNone(asyncio.run(cog._ai_context(dm_ctx)))


if __name__ == "__main__":
    unittest.main()