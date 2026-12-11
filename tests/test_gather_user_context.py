"""gather_user_context mention-ID surfacing:
python -m unittest discover -s tests -p test_gather_user_context.py."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from modules.context_gatherer import ContextGatherer

MENTION_ID = 611337226135273473


class GatherUserContextTests(unittest.IsolatedAsyncioTestCase):
    def make_gatherer(self, rows):
        cursor = SimpleNamespace(fetchall=AsyncMock(return_value=rows))
        db = SimpleNamespace(execute=AsyncMock(return_value=cursor))
        logger_cog = SimpleNamespace(get_db=AsyncMock(return_value=db))
        bot = SimpleNamespace(cogs={"Logger": logger_cog})
        return ContextGatherer(bot, SimpleNamespace(), SimpleNamespace())

    def make_ctx(self):
        user = SimpleNamespace(id=MENTION_ID, display_name="racy gravy")
        return SimpleNamespace(
            guild=SimpleNamespace(id=1),
            channel=SimpleNamespace(id=2),
            message=SimpleNamespace(mentions=[user]),
        )

    async def test_header_carries_display_name_and_user_id(self):
        # The question text says the mention's display name; canon_nick is the
        # username at first log and may differ — the header must bridge both
        # to the stable user_id so query_message_log can filter exactly.
        gatherer = self.make_gatherer([("gravydays", "hello world")])
        out = await gatherer.gather_user_context(self.make_ctx())
        self.assertIn(f"racy gravy (user_id: {MENTION_ID})", out)
        self.assertIn("gravydays: hello world", out)

    async def test_missing_rows_still_surface_user_id(self):
        gatherer = self.make_gatherer([])
        out = await gatherer.gather_user_context(self.make_ctx())
        self.assertIn(f"racy gravy (user_id: {MENTION_ID})", out)
        self.assertIn("No recent messages found", out)


if __name__ == "__main__":
    unittest.main()