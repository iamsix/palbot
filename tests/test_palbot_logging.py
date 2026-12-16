"""palbot.py stderr tracebacks now route through the logger: python -m unittest discover -s tests -p test_palbot_logging.py."""

import importlib
import sys
import types
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch


def _load_palbot():
    """Import palbot with a stubbed config package and no-op logging setup.

    Mirrors tests/test_message_edit.py: the repo ships only
    config/config.py.example and the module-level logging.basicConfig would
    create logfiles/, so both are stubbed to exercise the handlers offline.
    """
    config_pkg = types.ModuleType("config")
    config_inner = types.ModuleType("config.config")
    config_inner.token = "stub-token"
    config_pkg.config = config_inner
    sys.modules.setdefault("config", config_pkg)
    sys.modules.setdefault("config.config", config_inner)
    with patch("logging.basicConfig"), \
            patch("discord.ext.commands.Bot.run", return_value=None), \
            patch("discord.Client.run", return_value=None):
        return importlib.import_module("palbot")


class PalbotLoggingTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.palbot = _load_palbot()

    def _bot(self):
        # Skip Bot.__init__; the handlers under test only touch these.
        bot = self.palbot.PalBot.__new__(self.palbot.PalBot)
        bot.logger = Mock()
        return bot

    async def test_command_error_logs_through_logger(self):
        # on_command_error must route the traceback through the logger (into
        # debug.log) rather than print(..., file=sys.stderr), so get_bot_logs
        # can see command failures.
        bot = self._bot()
        # ctx.command without on_error and no cog -> reaches the log line.
        ctx = SimpleNamespace(command=Mock(spec=[]), cog=None)
        error = ValueError("boom")
        await self.palbot.PalBot.on_command_error(bot, ctx, error)
        bot.logger.error.assert_called_once()
        args, kwargs = bot.logger.error.call_args
        self.assertIn("Ignoring exception", args[0])
        self.assertIs(kwargs.get("exc_info"), error)

    async def test_cog_load_failure_logs_through_logger(self):
        # setup_hook must log a failed cog load through the logger rather than
        # print the traceback to stderr.
        bot = self._bot()
        bot.moddir = "modules"
        bot.module_errors = {}
        # Bot.cogs is a read-only property over the name-mangled __cogs store
        # (defined in BotBase); seed it so setup_hook's 'Chat' in self.cogs
        # check works without a full Bot.__init__. 'Chat' absent -> no sqlite.
        bot._BotBase__cogs = {}
        bot.load_extension = AsyncMock(side_effect=ImportError("boom"))
        fake_module = SimpleNamespace(stem="badmod")
        with patch.object(self.palbot, "ClientSession"), \
                patch("pathlib.Path.glob", return_value=[fake_module]):
            await self.palbot.PalBot.setup_hook(bot)
        bot.logger.exception.assert_called_once()
        message = bot.logger.exception.call_args.args[0]
        self.assertIn("Failed to load cog", message)
        # The failure is still recorded for !health, separate from the log.
        self.assertIn("badmod", bot.module_errors)

    async def test_session_setup_failure_logs_through_logger(self):
        # The aiohttp session/connector setup failure must go through the
        # logger (debug.log) rather than a bare print(e) to stdout.
        bot = self._bot()
        bot.moddir = "modules"
        bot.module_errors = {}
        bot._BotBase__cogs = {}
        with patch.object(self.palbot, "ClientSession",
                          side_effect=RuntimeError("no session")), \
                patch("pathlib.Path.glob", return_value=[]):
            await self.palbot.PalBot.setup_hook(bot)
        bot.logger.exception.assert_called_once()
        self.assertIn("aiohttp session", bot.logger.exception.call_args.args[0])

    async def test_command_not_found_logs_with_traceback(self):
        # A CommandNotFound that isn't a custom command must be logged with
        # its traceback (exc_info), not just str(error).
        bot = self._bot()
        cursor = SimpleNamespace(fetchone=AsyncMock(return_value=None))
        cm = AsyncMock()
        cm.__aenter__ = AsyncMock(return_value=cursor)
        cm.__aexit__ = AsyncMock(return_value=False)
        bot.cc_conn = SimpleNamespace(execute=Mock(return_value=cm))
        ctx = SimpleNamespace(invoked_with="nope", command=None, cog=None)
        error = self.palbot.commands.CommandNotFound("nope")
        await self.palbot.PalBot.on_command_error(bot, ctx, error)
        bot.logger.info.assert_called_once()
        self.assertIs(bot.logger.info.call_args.kwargs.get("exc_info"), error)


if __name__ == "__main__":
    unittest.main()
