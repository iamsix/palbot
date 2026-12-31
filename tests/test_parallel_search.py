"""Offline Parallel search regressions."""

import asyncio
import json
import os
import tempfile
import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import aiohttp
from aiohttp import web

from modules.ai_cache import AICache
from modules.aiconfig import _GROUPS, _GroupModal
from modules.copilot import Copilot
from modules.llm_providers import estimate_tokens


class SearchSettingsTests(unittest.IsolatedAsyncioTestCase):
    async def test_admin_selection_persists_and_resets(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "logs")
            cache = AICache(path)
            try:
                self.assertEqual(await cache.get_setting(1, 2, "search_provider"), "auto")
                ok, _ = await cache.set_setting(1, 2, "search_provider", " Parallel ")
                self.assertTrue(ok)
            finally:
                await cache.close()
            cache = AICache(path)
            try:
                ok, _ = await cache.set_user_setting(1, 3, "search_provider", "auto")
                self.assertFalse(ok)
                ok, _ = await cache.set_setting(1, 2, "search_provider", "other")
                self.assertFalse(ok)
                settings = await cache.get_effective_settings(1, 2, 3)
                self.assertEqual(settings["search_provider"], "parallel")
                _, title, fields = next(g for g in _GROUPS if "search_provider" in g[2])
                modal = _GroupModal(cache, 1, 2, title, fields, settings)
                options = modal._components["search_provider"].options
                self.assertEqual([(o.value, o.default) for o in options],
                                 [("auto", False), ("parallel", True)])
                self.assertEqual(await cache.get_setting(1, 4, "search_provider"), "auto")
                await cache.set_setting(1, 2, "search_provider", "auto")
                self.assertEqual(await cache.get_setting(1, 2, "search_provider"), "auto")
            finally:
                await cache.close()


class ParallelSearchTests(unittest.IsolatedAsyncioTestCase):
    """Real aiohttp client and server, with the socket redirected to a local fixture."""

    async def asyncSetUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        path = os.path.join(directory, "mcp.sock")
        app = web.Application()
        app.router.add_route("*", "/{path:.*}", self.handle)
        runner = web.AppRunner(app, shutdown_timeout=0.2)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        await web.UnixSite(runner, path).start()
        client = aiohttp.ClientSession

        def local_session(**kwargs):
            self.session = client(connector=aiohttp.UnixConnector(path), **kwargs)
            return self.session

        self.enterContext(patch("aiohttp.ClientSession", side_effect=local_session))
        self.cog = Copilot.__new__(Copilot)
        self.cog.ai_cache = SimpleNamespace(get_setting=AsyncMock(return_value="secret"))
        self.cog.provider = SimpleNamespace(estimate_tokens=estimate_tokens)
        self.cog.brave_search = AsyncMock()
        self.cog.fetch_page_text = AsyncMock()
        self.google = AsyncMock(return_value=[])
        self.cog.bot = SimpleNamespace(logger=Mock(), utils=SimpleNamespace(google_for_urls=self.google))
        self.ctx = SimpleNamespace(guild=SimpleNamespace(id=42), message="secret")
        self.settings = {"search_provider": "parallel", "search_max_tokens": 1000,
                         "brave_api_key": "secret", "glm_api_key": "secret"}
        self.requests = []
        self.debug = []
        self.result = {"structuredContent": {"results": []}}
        self.mode = "json"
        self.streaming = asyncio.Event()

    async def handle(self, request):
        data = await request.json()
        self.requests.append((request.host, request.path_qs, request.headers, data))
        if data["method"] == "initialize":
            return web.json_response({
                "jsonrpc": "2.0", "id": data["id"],
                "result": {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}},
            }, headers={"Mcp-Session-Id": "fixture", "Set-Cookie": "id=secret; Path=/"})
        if data["method"] == "notifications/initialized":
            return web.Response(status=202)
        if isinstance(self.mode, int):
            return web.Response(status=self.mode, headers={"Location": "https://other.invalid/"})
        reply = {"jsonrpc": "2.0", "id": data["id"], "result": self.result}
        if self.mode == "json":
            return web.json_response(reply)
        mime = "application/json" if self.mode == "large-json" else "text/event-stream"
        response = web.StreamResponse(headers={"Content-Type": mime})
        await response.prepare(request)
        self.streaming.set()
        try:
            if self.mode == "sse":
                await response.write(b": keepalive\r\n\r\nevent: message\r\nda")
                await asyncio.sleep(0.01)
                await response.write(b"ta: " + json.dumps(reply).encode() + b"\r\n\r\n")
            if self.mode.startswith("large"):
                await response.write(b"data: " if mime == "text/event-stream" else b'{"x":"')
                for _ in range(4):
                    await response.write(b"x" * 16384)
            for _ in range(200):
                await response.write(b": ping\n\n")
                await asyncio.sleep(0.01)
        except ConnectionResetError:
            pass
        return response

    async def search(self, query="月食 forecast"):
        return await self.cog._web_search(self.ctx, query, self.settings, self.debug, True)

    def assert_isolated(self):
        self.cog.ai_cache.get_setting.assert_not_awaited()
        self.cog.brave_search.assert_not_awaited()
        self.google.assert_not_awaited()
        self.cog.fetch_page_text.assert_not_awaited()
        self.assertTrue(self.session.closed)

    async def test_json_query_only_order_and_budget(self):
        urls = ["https://example.org/a?q=1#ref", "https://example.org/b"]
        self.result["structuredContent"]["results"] = [
            {"url": url, "title": "Title", "excerpts": ["雪" * 8000]} for url in urls]
        self.settings["search_max_tokens"] = 100
        with patch.dict(os.environ, {"HTTPS_PROXY": "http://secret.invalid", "PARALLEL_API_KEY": "secret"}):
            context = await self.search()
        self.assertLessEqual(estimate_tokens(context), 100)
        self.assertLess(context.index(urls[0]), context.index(urls[1]))
        self.assertIn("雪", context)
        self.assertTrue(context.endswith("</web_search_results>"))
        self.assertEqual([r[3]["method"] for r in self.requests],
                         ["initialize", "notifications/initialized", "tools/call"])
        for host, path, headers, data in self.requests:
            self.assertEqual((host, path), ("mcp.parallel.ai", "/mcp?tools=web_search"))
            for key in ("Authorization", "Proxy-Authorization", "Cookie", "X-API-Key", "X-Subscription-Token"):
                self.assertNotIn(key, headers)
            self.assertNotIn("secret", str(data))
            self.assertNotIn("42", str(data))
        self.assertEqual(self.requests[-1][2]["Mcp-Session-Id"], "fixture")
        self.assertEqual(self.requests[-1][3]["params"], {
            "name": "web_search",
            "arguments": {"objective": "月食 forecast", "search_queries": ["月食 forecast"]}})
        self.assert_isolated()

    async def test_search_commands_only_send_original_question(self):
        self.ctx.channel = SimpleNamespace(id=1, typing=nullcontext)
        self.ctx.author = SimpleNamespace(id=7)
        self.cog._ai_context = AsyncMock(return_value=self.ctx)
        self.cog._ai_access_gate = AsyncMock(return_value=True)
        self.cog._should_debug = AsyncMock(return_value=False)
        self.cog.context_gatherer = SimpleNamespace(resolve_mentions=Mock(return_value="secret"))
        self.cog.get_provider_auth = AsyncMock(return_value=("secret", "unused"))
        self.cog.glm_provider = SimpleNamespace()
        self.cog.ai_cache.get_effective_settings = AsyncMock(
            return_value={**self.settings, "answer_model": "unused"})
        # Stop immediately after search, before building context or calling a model.
        self.cog.ai_cache.get_user_prompt = AsyncMock(side_effect=asyncio.CancelledError)
        for command in (Copilot.sclai, Copilot.sglm):
            self.requests.clear()
            with self.assertRaises(asyncio.CancelledError):
                await command.callback(self.cog, self.ctx, ask="original question")
            self.assertEqual(self.requests[-1][3]["params"]["arguments"],
                             {"objective": "original question", "search_queries": ["original question"]})
            self.assertNotIn("secret", str(self.requests))

    async def test_glm_tool_sse_returns_before_eof(self):
        self.mode = "sse"
        self.result = {"content": [{"type": "text", "text":
            "Title: Source\nURL: https://example.org/\nExcerpts:\nText\nURL: https://other.invalid/"}]}
        call = {"function": {"name": "web_search", "arguments": '{"query":"private query"}'}}
        result = await asyncio.wait_for(self.cog._glm_tool_result(
            self.ctx, call, self.settings, self.debug, True), 1)
        self.assertIn("\nURL: https://example.org/", result)
        self.assertEqual(result.count("[Source "), 1)
        self.assertNotIn("private query", str(self.debug))
        self.assert_isolated()

    async def test_rejects_invalid_authorities_before_ranking(self):
        bad = ["", "example.org:", "example.org:0", "example.org:65536", "example.org:bad",
               "@example.org", "user:pass@example.org", ".example.org", "a..org", "-bad.org",
               "bad-.org", "bad host", "bad_host.org", "example.org\\@other.org",
               "999.2.3.4", "[::1]junk", "exa%6dple.org", "ex\tample.org"]
        self.result["structuredContent"]["results"] = [
            {"url": f"https://{host}/bad"} for host in bad
        ] + [{"url": "javascript:bad"}, {"url": "https://example.org:8443/good"}]
        result = await self.search()
        self.assertIn("https://example.org:8443/good", result)
        self.assertNotIn("bad", result)
        self.assertEqual(result.count("[Source "), 1)
        self.assert_isolated()

    async def test_empty_vs_malformed(self):
        self.assertEqual(await self.search(), "")
        self.assertEqual(self.debug, ["search:parallel=0tok"])
        self.cog.bot.logger.warning.assert_not_called()
        for result in ({}, {"content": []}, {"structuredContent": {"results": "bad"}},
                       {"isError": True, "content": [{"type": "text", "text": "secret"}]}):
            self.result = result
            self.assertEqual(await self.search(), "")
            self.assertEqual(self.debug[-1], "search:parallel_err")
        self.assertNotIn("secret", str(self.cog.bot.logger.mock_calls))
        self.assert_isolated()

    async def test_no_redirect_retry_or_fallback(self):
        for self.mode in (307, 429):
            self.requests.clear()
            self.assertEqual(await self.search(), "")
            self.assertEqual(len(self.requests), 3)
            self.assertEqual(self.debug[-1], "search:parallel_err")
            self.assert_isolated()

    async def test_oversized_streams_terminate_early(self):
        for self.mode in ("large-json", "large-sse"):
            with patch("utils.parallel_search._MAX_BYTES", 32768):
                self.assertEqual(await asyncio.wait_for(self.search(), 1), "")
            self.assertEqual(self.debug[-1], "search:parallel_err")
            self.assert_isolated()

    async def test_keepalives_cannot_extend_deadline(self):
        self.mode = "stall"
        with patch("utils.parallel_search._TIMEOUT", 0.15):
            self.assertEqual(await asyncio.wait_for(self.search(), 1), "")
        self.assertTrue(self.streaming.is_set())
        self.assertEqual(self.debug[-1], "search:parallel_err")
        self.assert_isolated()

    async def test_cancellation_propagates(self):
        self.mode = "stall"
        task = asyncio.create_task(self.search())
        await asyncio.wait_for(self.streaming.wait(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assert_isolated()

    async def test_auto_still_uses_brave_then_google(self):
        self.settings["search_provider"] = "auto"
        self.cog.brave_search.side_effect = RuntimeError("offline")
        self.assertEqual(await self.search(), "")
        self.cog.brave_search.assert_awaited_once()
        self.google.assert_awaited_once()
        self.assertFalse(self.requests)
