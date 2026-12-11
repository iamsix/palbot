"""GLM get_user_activity tool: python -m unittest discover -s tests -p test_glm_user_activity.py."""

import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

import aiosqlite

from modules.copilot import Copilot, _GLM_TOOLS, _GLM_USER_ACTIVITY_TOOL
from modules.logger import NEWGUILD

EPOCH_MS = 1420070400000


def sf(days_ago: int) -> int:
    """Snowflake for a UTC timestamp `days_ago` days before the epoch offset."""
    ms = 1767225600000 - days_ago * 86400000  # fixed reference date, 2026-01-01
    return (ms - EPOCH_MS) << 22


def make_member(uid, display_name, nick=None, global_name=None, name=None):
    return SimpleNamespace(id=uid, display_name=display_name, nick=nick,
                           global_name=global_name or display_name,
                           name=name or display_name.lower().replace(" ", ""))


class UserActivityToolTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.old_cwd = os.getcwd()
        os.chdir(self.tmp.name)
        self.addCleanup(os.chdir, self.old_cwd)
        self.guild = SimpleNamespace(
            id=1,
            members=[make_member(100, "Racy Gravy"),
                     make_member(200, "Gravydays"),
                     make_member(300, "Alice"),
                     make_member(400, "Gravy Day", nick="gd_nick")],
        )
        self.ctx = SimpleNamespace(guild=self.guild)
        self.cog = Copilot.__new__(Copilot)
        self.cog.bot = SimpleNamespace(logger=Mock())

    async def _seed_archive(self):
        path = os.path.join("logfiles", "guild_1_log.sqlite")
        os.makedirs("logfiles", exist_ok=True)
        async with aiosqlite.connect(path) as conn:
            await conn.executescript(NEWGUILD)
            await conn.execute("INSERT INTO users VALUES (100, 'racy_gravy_old', 0)")
            await conn.execute("INSERT INTO users VALUES (200, 'gravydays', 0)")
            await conn.execute("INSERT INTO channels VALUES (2, 1, 'general', '')")
            await conn.execute("INSERT INTO channels VALUES (3, 1, 'memes', '')")
            for i, (uid, chan) in enumerate([(100, 2), (100, 2), (100, 3),
                                             (200, 2), (300, 2)]):
                await conn.execute(
                    "INSERT INTO messages VALUES (?, ?, ?, 'msg', '[]', NULL, 0, 0)",
                    [sf(i * 10 + 1), uid, chan])
            await conn.commit()

    async def test_tool_is_registered(self):
        self.assertIn(_GLM_USER_ACTIVITY_TOOL, _GLM_TOOLS)
        self.assertEqual(_GLM_USER_ACTIVITY_TOOL["function"]["name"],
                         "get_user_activity")

    async def test_mention_resolves_and_reports_stats(self):
        await self._seed_archive()
        out = await self.cog._glm_get_user_activity(
            self.ctx, {"who": "<@100>"}, [], False)
        self.assertIn("user_id=100", out)
        self.assertIn("3 logged messages", out)
        self.assertIn("#general (2)", out)
        self.assertIn("#memes (1)", out)
        self.assertIn("first seen", out)
        self.assertIn("last seen", out)
        self.assertIn("Messages per month", out)

    async def test_fuzzy_name_resolves_via_live_member(self):
        await self._seed_archive()
        # "racy gravy" is an exact display-name match; "gravy" alone is
        # ambiguous between Gravydays and Gravy Day -> candidate list.
        out = await self.cog._glm_get_user_activity(
            self.ctx, {"who": "racy gravy"}, [], False)
        self.assertIn("user_id=100", out)
        out = await self.cog._glm_get_user_activity(
            self.ctx, {"who": "gravy"}, [], False)
        self.assertIn("Ambiguous match", out)
        self.assertIn("user_id=200", out)
        self.assertIn("user_id=400", out)
        self.assertIn("Retry with the exact user ID", out)

    async def test_archive_nick_resolves_when_member_missing(self):
        await self._seed_archive()
        # Member 999 is not in the live cache; only the archive knows it.
        async with aiosqlite.connect(
                os.path.join("logfiles", "guild_1_log.sqlite")) as conn:
            await conn.execute("INSERT INTO users VALUES (999, 'old_name', 0)")
            await conn.execute("INSERT INTO user_nicks VALUES (?, 999, 'current_nickname')",
                               [sf(0)])
            await conn.commit()
        self.guild.members = []
        out = await self.cog._glm_get_user_activity(
            self.ctx, {"who": "current_nickname"}, [], False)
        self.assertIn("user_id=999", out)
        # Canon_nick from first-log is also searchable.
        out = await self.cog._glm_get_user_activity(
            self.ctx, {"who": "old_name"}, [], False)
        self.assertIn("user_id=999", out)

    async def test_no_match_reports_error(self):
        await self._seed_archive()
        out = await self.cog._glm_get_user_activity(
            self.ctx, {"who": "zzz nonexistent"}, [], False)
        self.assertIn("No server member or archived nickname matches", out)

    async def test_missing_who_rejected_with_debug(self):
        debug = []
        out = await self.cog._glm_get_user_activity(
            self.ctx, {"who": "  "}, debug, True)
        self.assertIn("requires a non-empty 'who'", out)
        self.assertIn("tool=get_user_activity:missing_who", debug)

    async def test_no_archive_reports_resolved_id(self):
        out = await self.cog._glm_get_user_activity(
            self.ctx, {"who": "alice"}, [], False)
        self.assertIn("user_id=300", out)
        self.assertIn("no message log archive", out)

    async def test_user_with_no_logged_messages(self):
        await self._seed_archive()
        out = await self.cog._glm_get_user_activity(
            self.ctx, {"who": "200"}, [], False)  # has messages
        self.assertIn("user_id=200", out)
        out = await self.cog._glm_get_user_activity(
            self.ctx, {"who": "400"}, [], False)  # seeded but no messages
        self.assertIn("no logged messages", out)


if __name__ == "__main__":
    unittest.main()