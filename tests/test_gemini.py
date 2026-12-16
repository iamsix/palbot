"""Gemini response guards (_gemini_reply_parts): python -m unittest discover -s tests -p test_gemini.py."""

import unittest
from contextlib import nullcontext
from itertools import cycle
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from modules import gemini
from modules.gemini import _gemini_reply_parts


def _resp(candidates, text):
    return SimpleNamespace(candidates=candidates, text=text)


def _cand(finish_reason):
    return SimpleNamespace(finish_reason=finish_reason)


class GeminiReplyPartsTests(unittest.TestCase):
    # The two crash cases from issue #273: candidates=None (blocked or
    # refused prompt) and empty/None text. Both must yield (None, None)
    # so the caller sends a graceful fallback rather than crashing on
    # candidates[0] or firing Discord's empty-message 400.

    def test_none_candidates_returns_no_parts(self):
        self.assertEqual(_gemini_reply_parts(_resp(None, None)), (None, None))

    def test_empty_candidates_list_returns_no_parts(self):
        self.assertEqual(_gemini_reply_parts(_resp([], None)), (None, None))

    def test_missing_candidates_attribute_returns_no_parts(self):
        # getattr default: a response object without .candidates at all
        self.assertEqual(_gemini_reply_parts(SimpleNamespace(text="hi")),
                         (None, None))

    def test_empty_text_returns_no_body(self):
        resp = _resp([_cand("STOP")], "")
        self.assertEqual(_gemini_reply_parts(resp), (None, None))

    def test_none_text_returns_no_body(self):
        resp = _resp([_cand("STOP")], None)
        self.assertEqual(_gemini_reply_parts(resp), (None, None))

    def test_whitespace_text_returns_no_body(self):
        resp = _resp([_cand("STOP")], "   \n ")
        self.assertEqual(_gemini_reply_parts(resp), (None, None))

    # Happy path and the finish-reason WARNING must be preserved.

    def test_happy_path_returns_body_only(self):
        resp = _resp([_cand("STOP")], "hello")
        self.assertEqual(_gemini_reply_parts(resp), (None, "hello"))

    def test_non_stop_finish_returns_warning_and_body(self):
        resp = _resp([_cand("MAX_TOKENS")], "partial answer")
        warn, body = _gemini_reply_parts(resp)
        self.assertIn("MAX_TOKENS", warn)
        self.assertEqual(body, "partial answer")

    def test_body_is_truncated_to_1980_chars(self):
        resp = _resp([_cand("STOP")], "x" * 5000)
        _, body = _gemini_reply_parts(resp)
        self.assertEqual(len(body), 1980)

    def test_surrounding_whitespace_is_stripped(self):
        resp = _resp([_cand("STOP")], "  hello  ")
        self.assertEqual(_gemini_reply_parts(resp), (None, "hello"))


class SaiFallbackTests(unittest.IsolatedAsyncioTestCase):
    """The user-visible fix from #273: when Gemini returns nothing usable,
    !sai must send a graceful fallback — not crash, not send empty."""

    def _cog(self):
        cog = gemini.Gemini.__new__(gemini.Gemini)
        cog.bot = SimpleNamespace(logger=Mock())
        cog.keys = cycle(["fake-key"])
        cog.sai_cooldowns = {}
        cog.sai_cooldown_pending = {}
        return cog

    def _ctx(self):
        # guild=None makes sai() use the default settings dict, so the
        # settings DB is never touched; message.author.id feeds the
        # per-user cooldown bucket.
        return SimpleNamespace(
            guild=None,
            author=SimpleNamespace(id=7),
            message=SimpleNamespace(mentions=[], author=SimpleNamespace(id=7)),
            channel=SimpleNamespace(id=1, typing=lambda: nullcontext()),
            send=AsyncMock(),
        )

    async def test_blocked_prompt_sends_graceful_fallback(self):
        cog = self._cog()
        ctx = self._ctx()
        with patch.object(gemini.genai, "Client") as client:
            client.return_value.aio.models.generate_content = AsyncMock(
                return_value=SimpleNamespace(candidates=None, text=None))
            await gemini.Gemini.sai.callback(cog, ctx, ask="hello")
        # Exactly one message: the graceful fallback. No crash, no empty
        # send, no "API error" — the old code crashed here.
        ctx.send.assert_awaited_once()
        self.assertIn("didn't return a response", ctx.send.await_args.args[0])

    async def test_empty_text_sends_graceful_fallback(self):
        cog = self._cog()
        ctx = self._ctx()
        with patch.object(gemini.genai, "Client") as client:
            client.return_value.aio.models.generate_content = AsyncMock(
                return_value=SimpleNamespace(
                    candidates=[SimpleNamespace(finish_reason="STOP")], text=""))
            await gemini.Gemini.sai.callback(cog, ctx, ask="hello")
        ctx.send.assert_awaited_once()
        self.assertIn("didn't return a response", ctx.send.await_args.args[0])

    async def test_happy_path_sends_body_only(self):
        cog = self._cog()
        ctx = self._ctx()
        with patch.object(gemini.genai, "Client") as client:
            client.return_value.aio.models.generate_content = AsyncMock(
                return_value=SimpleNamespace(
                    candidates=[SimpleNamespace(finish_reason="STOP")],
                    text="hello there"))
            await gemini.Gemini.sai.callback(cog, ctx, ask="hello")
        ctx.send.assert_awaited_once()
        self.assertEqual(ctx.send.await_args.args[0], "hello there")


if __name__ == "__main__":
    unittest.main()