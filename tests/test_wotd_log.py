"""The WOTD word must not leak into debug.log at any point in its lifecycle:
python -m unittest discover -s tests -p test_wotd_log.py."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from modules import wotd as wotd_module


def _no_word_in_any_log(logger, word):
    """Assert the word appears in no log record, at any level."""
    for level in ("debug", "info", "warning", "error"):
        for call in getattr(logger, level).call_args_list:
            assert word not in str(call), f"WOTD word leaked via logger.{level}"


class WotdLogRedactionTests(unittest.IsolatedAsyncioTestCase):
    async def test_setting_a_wotd_does_not_log_the_word(self):
        # The accepted WOTD must not appear in debug.log: the bot's own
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
        # Smoke: the event is still logged (without pinning the wording).
        self.assertTrue(wotd.bot.logger.info.called)
        # Contract: the word reaches no log record, at any level.
        _no_word_in_any_log(wotd.bot.logger, "secretword")

    async def test_rejected_word_is_not_logged_in_plaintext(self):
        # The rejected path (WotdPrompt.on_submit) runs one function earlier
        # and, with WCLIMIT=1, the rejected word is very plausibly the
        # intended answer (setter enters it -> count 0 -> rejected -> word
        # gets used in chat -> set successfully). So the rejected word must
        # not reach the log either, or the answer leaks from the failed attempt.
        wotd = SimpleNamespace(
            bot=SimpleNamespace(logger=Mock()),
            wotd_count=None,
            count_wotd=AsyncMock(return_value=0),  # < WCLIMIT=1 -> rejected
        )
        prompt = wotd_module.WotdPrompt.__new__(wotd_module.WotdPrompt)
        prompt.wotd = wotd
        prompt.new_wotd = "secretword"
        prompt.full_word = SimpleNamespace(
            component=SimpleNamespace(value=False))
        interaction = SimpleNamespace(
            response=SimpleNamespace(
                send_message=AsyncMock(), defer=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
        )
        await prompt.on_submit(interaction)
        # The rejected word must not appear in any log record.
        _no_word_in_any_log(wotd.bot.logger, "secretword")


if __name__ == "__main__":
    unittest.main()