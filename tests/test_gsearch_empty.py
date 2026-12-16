"""Zero-result search handling (google_for_urls + !google): python -m unittest discover -s tests -p test_gsearch_empty.py."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from utils import google_for_urls
from modules.internets import Internets


class _FakeResp:
    """Minimal stand-in for the HTTP response google_for_urls consumes."""

    def __init__(self, json_data, status=200):
        self._json = json_data
        self.status = status

    async def json(self):
        return self._json

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


def _bot(fake_resp):
    return SimpleNamespace(
        config=SimpleNamespace(gsearchapi="test-key", gsearchcx="test-cx"),
        session=SimpleNamespace(get=Mock(return_value=fake_resp)),
        logger=SimpleNamespace(debug=Mock()),
    )


class GoogleForUrlsEmptyTests(unittest.IsolatedAsyncioTestCase):
    # Issue #275: a 200 with zero results has no 'items' key. The
    # return_full_data shortcut used to hard-index json['items'] and raise
    # KeyError; it must return an empty list rather than crash.

    async def test_full_data_zero_results_returns_empty_list(self):
        result = await google_for_urls(_bot(_FakeResp({})), "q",
                                       return_full_data=True)
        self.assertEqual(result, [])

    async def test_full_data_with_items_returns_items(self):
        items = [{"link": "http://x.com", "snippet": "s"}]
        result = await google_for_urls(_bot(_FakeResp({"items": items})), "q",
                                       return_full_data=True)
        self.assertEqual(result, items)

    async def test_non_full_data_zero_results_returns_none(self):
        # The pre-existing guarded path is unchanged: None on zero results.
        result = await google_for_urls(_bot(_FakeResp({})), "q")
        self.assertIsNone(result)


class GoogleCommandEmptyTests(unittest.IsolatedAsyncioTestCase):
    # The !google/!gwiki command indexed results[0] with no guard, so a
    # zero-result search crashed. It must send a graceful message.

    def _cog(self, results):
        cog = Internets.__new__(Internets)
        cog.bot = SimpleNamespace(
            utils=SimpleNamespace(google_for_urls=AsyncMock(return_value=results)))
        return cog

    async def test_no_results_sends_graceful_message(self):
        cog = self._cog([])
        ctx = SimpleNamespace(invoked_with="google", send=AsyncMock())
        await Internets.google.callback(cog, ctx, searchterm="test query")
        ctx.send.assert_awaited_once()
        self.assertIn("No results found", ctx.send.await_args.args[0])

    async def test_api_failure_sends_graceful_message(self):
        # A non-200 makes google_for_urls return None (not []). The guard
        # must catch that too, so the command doesn't crash on API failure.
        cog = self._cog(None)
        ctx = SimpleNamespace(invoked_with="google", send=AsyncMock())
        await Internets.google.callback(cog, ctx, searchterm="test query")
        ctx.send.assert_awaited_once()
        self.assertIn("No results found", ctx.send.await_args.args[0])

    async def test_results_sends_snippet(self):
        cog = self._cog([{"snippet": "a snippet", "link": "http://x.com"}])
        ctx = SimpleNamespace(invoked_with="google", send=AsyncMock())
        await Internets.google.callback(cog, ctx, searchterm="test query")
        ctx.send.assert_awaited_once()
        sent = ctx.send.await_args.args[0]
        self.assertIn("a snippet", sent)
        self.assertIn("http://x.com", sent)


if __name__ == "__main__":
    unittest.main()
