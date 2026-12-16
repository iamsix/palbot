"""WOTD word must not leak into the log: python -m unittest discover -s tests -p test_wotd_log.py."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from modules import wotd as wotd_module


class WotdLogRedactionTests(unittest.IsolatedAsyncioTestCase):
    async def test_setting_a_wotd_does_not_log_the_word(self):
        # The WOTD answer must not appear in debug.log: the bot's own
        # get_bot_logs tool and the !glm copilot read that log, and would
        # otherwise read the answer straight from it (issue #281).
        wotd = SimpleNamespace(
            bot=SimpleNamespace(logger=Mock()),
            hint=None, unrevealed=None, revealed=None,
            full_word_match=None, fwr=None, wotd=None, timestamp=None,
            expire_timer=None,
            expire_word=AsyncMock(),
            count_wotd=AsyncMock(return_value=5),
            single_setter=AsyncMock(),
        )
        modal = SimpleNamespace(
            word="secretword", good_word=True, fullword=True,
            wait=AsyncMock(),
        )
        button = wotd_module.WotdButton.__new__(wotd_module.WotdButton)
        button.wotd = wotd
        button.wotd_finder = SimpleNamespace(id=1)
        button.new_wotd = ""
        button.message = SimpleNamespace(
            channel=SimpleNamespace(id=100), content="WOTD", id=200,
            edit=AsyncMock(),
        )
        button.stop = Mock()
        interaction = SimpleNamespace(
            response=SimpleNamespace(send_modal=AsyncMock()),
            channel=SimpleNamespace(id=100),
        )
        with patch.object(wotd_module, "WotdPrompt", return_value=modal):
            await button.do_wotd_prompt(interaction)

        # The word is still set as the WOTD (the fix only touched the log).
        self.assertEqual(wotd.wotd, "secretword")
        # But the log line names neither the word nor its value.
        logged = wotd.bot.logger.info.call_args.args[0]
        self.assertIn("New WOTD set", logged)
        self.assertNotIn("secretword", logged)


if __name__ == "__main__":
    unittest.main()