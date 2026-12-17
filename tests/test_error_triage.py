"""error_triage tests: python -m unittest discover -s tests -p test_error_triage.py."""

import os
import tempfile
import unittest
from unittest.mock import AsyncMock

from modules import error_triage

ERR = (
    'Traceback (most recent call last):\n'
    '  File "modules/copilot.py", line 100, in clai\n'
    '    raise ValueError("boom")\n'
    'ValueError: boom\n'
)


class ErrorTriageTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self._orig_seen = error_triage._SEEN_PATH
        self._orig_llm = error_triage._llm_triage
        self._orig_find = error_triage._find_channel
        error_triage._SEEN_PATH = os.path.join(self.tmp.name, "seen.json")
        self.sent = []

        async def _send(content, *a, **k):
            self.sent.append(content)

        self.channel = AsyncMock()
        self.channel.send.side_effect = _send
        error_triage._find_channel = lambda bot, name: self.channel
        error_triage._in_flight.clear()

    def tearDown(self):
        error_triage._SEEN_PATH = self._orig_seen
        error_triage._llm_triage = self._orig_llm
        error_triage._find_channel = self._orig_find
        error_triage._in_flight.clear()

    async def test_new_signature_posts_llm_triage(self):
        error_triage._llm_triage = AsyncMock(return_value="still live, no fix")
        res = await error_triage.handle_error(object(), ERR)
        self.assertEqual(res, "posted")
        self.assertTrue(any("still live" in s for s in self.sent))

    async def test_duplicate_signature_skipped(self):
        error_triage._llm_triage = AsyncMock(return_value="review")
        self.assertEqual(await error_triage.handle_error(object(), ERR),
                         "posted")
        self.assertEqual(await error_triage.handle_error(object(), ERR),
                         "duplicate")
        self.assertEqual(len(self.sent), 1)

    async def test_llm_failure_posts_pending(self):
        error_triage._llm_triage = AsyncMock(return_value=None)
        res = await error_triage.handle_error(object(), ERR)
        self.assertEqual(res, "posted")
        self.assertTrue(any("triage pending" in s for s in self.sent))

    async def test_in_flight_guard_blocks_reentry(self):
        error_triage._llm_triage = AsyncMock(return_value="review")
        error_triage._in_flight.add(error_triage.bug_signature(ERR))
        res = await error_triage.handle_error(object(), ERR)
        self.assertEqual(res, "duplicate")
        self.assertEqual(len(self.sent), 0)

    async def test_missing_channel_does_not_persist(self):
        error_triage._llm_triage = AsyncMock(return_value="review")
        error_triage._find_channel = lambda bot, name: None
        res = await error_triage.handle_error(object(), ERR)
        self.assertEqual(res, "no-channel")
        self.assertEqual(error_triage._load_seen(), set())

    async def test_send_failure_does_not_persist(self):
        error_triage._llm_triage = AsyncMock(return_value="review")
        self.channel.send.side_effect = RuntimeError("forbidden")
        res = await error_triage.handle_error(object(), ERR)
        self.assertEqual(res, "error")
        self.assertEqual(error_triage._load_seen(), set())

    def test_oversized_message_fits_discard_limit(self):
        msg = error_triage._message("review", "sig", "x" * 5000)
        self.assertLessEqual(len(msg), 2000)