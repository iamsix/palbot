"""Gemini response guards (_gemini_reply_parts): python -m unittest discover -s tests -p test_gemini.py."""

import unittest
from types import SimpleNamespace

from modules.gemini import _gemini_reply_parts


def _resp(candidates, text):
    return SimpleNamespace(candidates=candidates, text=text)


def _cand(finish_reason):
    return SimpleNamespace(finish_reason=finish_reason)


class GeminiReplyPartsTests(unittest.TestCase):
    # The two crash cases from issue #273: candidates=None (blocked or
    # refused prompt) and empty/None text. Both must yield (None, None)
    # so the caller sends a graceful fallback Instead of crashing on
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


if __name__ == "__main__":
    unittest.main()