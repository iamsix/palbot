"""GLM search_history + query_message_log tools:
python -m unittest discover -s tests -p test_glm_history_tools.py."""

import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import aiosqlite

from modules.copilot import Copilot, _GLM_SEARCH_HISTORY_TOOL, _GLM_QUERY_LOG_TOOL
from modules.logger import NEWGUILD


def make_cog(http_request=None):
    cog = Copilot.__new__(Copilot)
    cog.bot = SimpleNamespace(
        logger=Mock(),
        http=SimpleNamespace(request=http_request or AsyncMock()),
    )
    return cog


class SearchHistoryToolTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.guild = SimpleNamespace(
            id=1,
            get_member=Mock(return_value=None),
            get_channel=Mock(return_value=None),
        )
        self.ctx = SimpleNamespace(guild=self.guild)
        self.cog = make_cog()

    async def test_formats_nested_results_with_attribution(self):
        self.cog.bot.http.request = AsyncMock(return_value={
            "total_results": 2,
            "messages": [[
                {"timestamp": "2026-12-01T10:00:00+00:00",
                 "author": {"id": "9", "username": "alice"},
                 "channel_id": 2,
                 "content": "hello world"},
                {"timestamp": "2026-12-02T11:30:00+00:00",
                 "author": {"id": "10", "global_name": "Bob", "username": "bob"},
                 "channel_id": 3,
                 "content": "second message"},
            ]],
        })
        out = await self.cog._glm_search_history(self.ctx, {"query": "hello"}, [], False)
        self.assertIn("total_results=2", out)
        self.assertIn("[2026-12-01 10:00 UTC] alice in channel:2: hello world", out)
        self.assertIn("[2026-12-02 11:30 UTC] Bob in channel:3: second message", out)
        args, kwargs = self.cog.bot.http.request.call_args
        self.assertIn("/guilds/1/messages/search", args[0].url)
        self.assertEqual(kwargs["params"]["content"], "hello")
        self.assertEqual(kwargs["params"]["limit"], 25)

    async def test_resolves_member_display_name_and_channel(self):
        member = SimpleNamespace(display_name="Alice A.")
        channel = SimpleNamespace(name="general")
        self.guild.get_member = Mock(return_value=member)
        self.guild.get_channel = Mock(return_value=channel)
        self.cog.bot.http.request = AsyncMock(return_value={
            "total_results": 1,
            "messages": [[{
                "timestamp": "2026-12-01T10:00:00+00:00",
                "author": {"id": "9", "username": "alice"},
                "channel_id": 2,
                "content": "hi",
            }]],
        })
        out = await self.cog._glm_search_history(self.ctx, {"query": "hi"}, [], False)
        self.assertIn("Alice A. in #general: hi", out)

    async def test_requires_non_empty_query(self):
        out = await self.cog._glm_search_history(self.ctx, {"query": "   "}, [], False)
        self.assertIn("requires a non-empty 'query'", out)
        self.cog.bot.http.request.assert_not_awaited()

    async def test_missing_query_reports_debug(self):
        debug = []
        await self.cog._glm_search_history(self.ctx, {}, debug, True)
        self.assertIn("tool=search_history:missing_query", debug)

    async def test_index_warming_202_is_reported(self):
        self.cog.bot.http.request = AsyncMock(return_value={
            "message": "Index not yet available. Try again later",
            "code": 110000,
            "documents_indexed": 0,
            "retry_after": 2,
        })
        out = await self.cog._glm_search_history(self.ctx, {"query": "x"}, [], False)
        self.assertIn("Search index not ready", out)
        self.assertIn("retry_after=2", out)

    async def test_api_error_is_contained(self):
        self.cog.bot.http.request = AsyncMock(
            side_effect=Exception("API error 403: Forbidden"))
        out = await self.cog._glm_search_history(self.ctx, {"query": "x"}, [], False)
        self.assertIn("Error: Discord message search failed", out)

    async def test_empty_results(self):
        self.cog.bot.http.request = AsyncMock(
            return_value={"total_results": 0, "messages": []})
        out = await self.cog._glm_search_history(self.ctx, {"query": "x"}, [], False)
        self.assertIn("No messages matched", out)

    async def test_debug_line_shows_query(self):
        self.cog.bot.http.request = AsyncMock(
            return_value={"total_results": 0, "messages": []})
        debug = []
        await self.cog._glm_search_history(self.ctx, {"query": "some query"}, debug, True)
        self.assertIn('tool=search_history:"some query"', debug)

    async def test_dm_has_no_guild(self):
        self.ctx.guild = None
        out = await self.cog._glm_search_history(self.ctx, {"query": "x"}, [], False)
        self.assertIn("only available in a server channel", out)
        self.cog.bot.http.request.assert_not_awaited()


class QueryMessageLogToolTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.old_cwd = os.getcwd()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(os.chdir, self.old_cwd)
        os.chdir(self.tmp.name)
        os.makedirs("logfiles")
        self.guild = SimpleNamespace(id=1)
        self.ctx = SimpleNamespace(guild=self.guild)
        self.cog = make_cog()

    async def seed_db(self, rows=60):
        async with aiosqlite.connect("logfiles/guild_1_log.sqlite") as conn:
            await conn.executescript(NEWGUILD)
            await conn.execute("INSERT INTO users VALUES (9, 'alice', 0)")
            await conn.execute("INSERT INTO channels VALUES (2, 1, 'general', '')")
            for i in range(rows):
                await conn.execute(
                    "INSERT INTO messages VALUES (?, 9, 2, ?, '', NULL, 0, 0)",
                    (2000 + i, f"message number {i} about topic"))
            await conn.commit()

    async def test_count_query(self):
        await self.seed_db()
        out = await self.cog._glm_query_message_log(
            self.ctx, {"sql": "SELECT COUNT(*) AS n FROM messages WHERE deleted = 0"},
            [], False)
        self.assertIn("n", out)
        self.assertIn("60", out)

    async def test_non_select_sql_rejected(self):
        await self.seed_db(rows=1)
        out = await self.cog._glm_query_message_log(
            self.ctx, {"sql": "DELETE FROM messages"}, [], False)
        self.assertIn("only allows a single SELECT or WITH statement", out)

    async def test_write_through_select_is_blocked_by_readonly_conn(self):
        # ro connection: even if a write sneaks past the keyword check,
        # SQLite refuses it. Verify the connection itself is read-only.
        await self.seed_db(rows=1)
        uri = "file:" + os.path.abspath("logfiles/guild_1_log.sqlite").replace(os.sep, "/") + "?mode=ro"
        async with aiosqlite.connect(uri, uri=True) as conn:
            with self.assertRaises(Exception):
                await conn.execute("INSERT INTO users VALUES (10, 'bob', 0)")

    async def test_row_cap_applied(self):
        await self.seed_db(rows=60)
        out = await self.cog._glm_query_message_log(
            self.ctx, {"sql": "SELECT snowflake FROM messages"}, [], False)
        self.assertIn("capped at 50 rows", out)
        # header + 50 data rows + cap note
        self.assertEqual(len(out.strip().splitlines()), 52)

    async def test_regexp_function_available(self):
        await self.seed_db(rows=3)
        out = await self.cog._glm_query_message_log(
            self.ctx,
            {"sql": "SELECT COUNT(*) AS hits FROM messages WHERE message REGEXP 'topic$'"},
            [], False)
        self.assertIn("3", out)

    async def test_catastrophic_regexp_times_out_per_row(self):
        await self.seed_db(rows=1)
        async with aiosqlite.connect("logfiles/guild_1_log.sqlite") as conn:
            await conn.execute(
                "INSERT INTO messages VALUES (?, 9, 2, ?, '', NULL, 0, 0)",
                (9999, "a" * 2000 + "!"))
            await conn.commit()
        out = await self.cog._glm_query_message_log(
            self.ctx,
            {"sql": "SELECT COUNT(*) AS hits FROM messages WHERE message REGEXP '(a+)+$'"},
            [], False)
        self.assertIn("timed out", out)

    async def test_query_timeout(self):
        await self.seed_db(rows=1)
        self.cog.GLM_LOG_TIMEOUT_S = 0.05
        out = await self.cog._glm_query_message_log(
            self.ctx,
            {"sql": "WITH RECURSIVE cnt(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM cnt WHERE x < 50000000) SELECT COUNT(*) FROM cnt"},
            [], False)
        self.assertIn("timeout", out)
        self.assertIn("narrow it with LIMIT", out)

    async def test_missing_db_reports_friendly_error(self):
        os.remove("logfiles/guild_1_log.sqlite") if os.path.exists("logfiles/guild_1_log.sqlite") else None
        out = await self.cog._glm_query_message_log(
            self.ctx, {"sql": "SELECT COUNT(*) FROM messages"}, [], False)
        self.assertIn("No message log archive", out)

    async def test_missing_sql_argument(self):
        out = await self.cog._glm_query_message_log(self.ctx, {}, [], False)
        self.assertIn("requires a non-empty 'sql'", out)

    async def test_debug_line_shows_sql(self):
        await self.seed_db(rows=1)
        debug = []
        await self.cog._glm_query_message_log(
            self.ctx, {"sql": "SELECT COUNT(*) FROM messages"}, debug, True)
        self.assertIn('tool=query_message_log:"SELECT COUNT(*) FROM messages"', debug)


class ToolRegistryTests(unittest.TestCase):
    def test_new_tools_registered(self):
        from modules.copilot import _GLM_TOOLS
        self.assertIn(_GLM_SEARCH_HISTORY_TOOL, _GLM_TOOLS)
        self.assertIn(_GLM_QUERY_LOG_TOOL, _GLM_TOOLS)
        names = [t["function"]["name"] for t in _GLM_TOOLS]
        self.assertEqual(names, ["web_search", "fetch_url", "search_history",
                                 "query_message_log", "get_user_activity",
                                 "get_bot_logs", "get_recent_errors",
                                 "get_role_info", "react_to_message",
                                 "list_server_emoji", "file_github_issue",
                                 "read_source"])

    def test_enabled_tools_respects_disabled_setting(self):
        from modules.copilot import _glm_enabled_tools, _GLM_TOOLS
        self.assertEqual(len(_glm_enabled_tools({})), len(_GLM_TOOLS))
        filtered = _glm_enabled_tools(
            {"glm_tools_disabled": "web_search, react_to_message"})
        names = [t["function"]["name"] for t in filtered]
        self.assertNotIn("web_search", names)
        self.assertNotIn("react_to_message", names)
        self.assertIn("get_role_info", names)


if __name__ == "__main__":
    unittest.main()
