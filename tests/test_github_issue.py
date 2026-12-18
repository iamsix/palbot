"""file_github_issue tool: python -m unittest discover -s tests -p test_github_issue.py."""

import asyncio
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from modules import copilot, github_issues
from modules.copilot import _GLM_FILE_ISSUE_TOOL, _GLM_TOOLS

TRACEBACK = (
    "Traceback (most recent call last):\n"
    '  File "modules/copilot.py", line 1925, in glm\n'
    "    user_content = await self._build_glm_user_content(\n"
    '  File "modules/copilot.py", line 834, in _build_glm_user_content\n'
    "    return self._build_user_content(ask, images)\n"
    "AttributeError: 'Copilot' object has no attribute '_build_user_content'\n"
)


class _FakeSession:
    async def __aenter__(self):
        return object()

    async def __aexit__(self, *args):
        return False


def _admin_ctx():
    """A ctx that passes _check_bot_admin (owner), with guild/channel/author set."""
    return SimpleNamespace(
        author=SimpleNamespace(id=42, roles=[]),
        bot=SimpleNamespace(is_owner=AsyncMock(return_value=True)),
        guild=SimpleNamespace(name="Test Guild"),
        channel=SimpleNamespace(name="test-channel"),
    )


def _non_admin_ctx():
    """A ctx that fails _check_bot_admin (not owner, no Bot Admin role)."""
    return SimpleNamespace(
        author=SimpleNamespace(id=7, roles=[]),
        bot=SimpleNamespace(is_owner=AsyncMock(return_value=False)),
        guild=SimpleNamespace(name="Test Guild"),
        channel=SimpleNamespace(name="test-channel"),
    )


class BugSignatureTests(unittest.TestCase):
    def test_line_number_edits_do_not_change_signature(self):
        shifted = TRACEBACK.replace("line 1925", "line 1999").replace(
            "line 834", "line 900")
        self.assertEqual(github_issues.bug_signature(TRACEBACK),
                         github_issues.bug_signature(shifted))

    def test_different_exception_changes_signature(self):
        other = TRACEBACK.replace("AttributeError", "TypeError")
        self.assertNotEqual(github_issues.bug_signature(TRACEBACK),
                            github_issues.bug_signature(other))

    def test_signature_is_stable_and_short(self):
        sig = github_issues.bug_signature(TRACEBACK)
        self.assertEqual(len(sig), 12)
        self.assertEqual(sig, github_issues.bug_signature(TRACEBACK))

    def test_plain_text_without_traceback_still_signs(self):
        sig = github_issues.bug_signature("command timed out with no output")
        self.assertEqual(len(sig), 12)


class BuildBodyTests(unittest.TestCase):
    def test_body_contains_sections_and_signature_comment(self):
        body = github_issues.build_body(
            what_happened="asked !glm a question",
            error=TRACEBACK,
            repro="send !glm hi",
            suspected_area="modules/copilot.py",
            ruled_out="not a settings issue",
            env_lines=["Python: 3.14.0"],
            sig="abc123def456")
        self.assertIn("## What happened", body)
        self.assertIn("asked !glm a question", body)
        self.assertIn("AttributeError", body)
        self.assertIn("## Steps to reproduce", body)
        self.assertIn("send !glm hi", body)
        self.assertIn("## Already ruled out", body)
        self.assertIn("Python: 3.14.0", body)
        self.assertIn("<!-- bug-sig: abc123def456 -->", body)

    def test_missing_sections_marked_not_provided(self):
        body = github_issues.build_body("", TRACEBACK, "", "", "", [], "sig")
        self.assertIn("_not provided_", body)


class SubmitBugReportTests(unittest.TestCase):
    def _run(self, coro):
        return asyncio.run(coro)

    def test_missing_title_rejected(self):
        out = self._run(github_issues.submit_bug_report("tok", "", "boom"))
        self.assertIn("Error", out)
        self.assertIn("title", out)

    def test_missing_error_rejected(self):
        out = self._run(github_issues.submit_bug_report("tok", "a title", ""))
        self.assertIn("Error", out)
        self.assertIn("error", out)

    def test_duplicate_returns_existing_issue(self):
        with patch.object(github_issues.aiohttp, "ClientSession",
                          lambda **kw: _FakeSession()), \
             patch.object(github_issues, "find_open_duplicate",
                          new=AsyncMock(return_value="https://github.com/x/1")):
            out = self._run(github_issues.submit_bug_report(
                "tok", "a title", TRACEBACK))
        self.assertIn("already reported", out)
        self.assertIn("https://github.com/x/1", out)

    def test_filed_issue_returns_url(self):
        with patch.object(github_issues.aiohttp, "ClientSession",
                          lambda **kw: _FakeSession()), \
             patch.object(github_issues, "find_open_duplicate",
                          new=AsyncMock(return_value=None)), \
             patch.object(github_issues, "create_issue",
                          new=AsyncMock(return_value=(True, "https://github.com/x/2"))):
            out = self._run(github_issues.submit_bug_report(
                "tok", "a title", TRACEBACK))
        self.assertIn("Filed issue", out)
        self.assertIn("https://github.com/x/2", out)

    def test_api_failure_surfaces_as_error(self):
        with patch.object(github_issues.aiohttp, "ClientSession",
                          lambda **kw: _FakeSession()), \
             patch.object(github_issues, "find_open_duplicate",
                          new=AsyncMock(return_value=None)), \
             patch.object(github_issues, "create_issue",
                          new=AsyncMock(return_value=(False, "GitHub API returned 401: bad token"))):
            out = self._run(github_issues.submit_bug_report(
                "tok", "a title", TRACEBACK))
        self.assertIn("Error", out)
        self.assertIn("401", out)


class DispatchTests(unittest.TestCase):
    def test_tool_registered(self):
        self.assertIn(_GLM_FILE_ISSUE_TOOL, _GLM_TOOLS)
        self.assertEqual(_GLM_FILE_ISSUE_TOOL["function"]["name"],
                         "file_github_issue")

    def test_dispatch_without_token_reports_config_error(self):
        cog = copilot.Copilot.__new__(copilot.Copilot)
        debug = []
        out = asyncio.run(copilot.Copilot._glm_tool_result(
            cog, _admin_ctx(),
            {"function": {"name": "file_github_issue",
                          "arguments": '{"title": "t", "error": "boom"}'}},
            {}, debug, True))
        self.assertIn("github_token", out)
        self.assertIn("tool=file_github_issue:no_token", debug)

    def test_dispatch_routes_to_handler(self):
        cog = copilot.Copilot.__new__(copilot.Copilot)
        debug = []
        with patch.object(github_issues, "submit_bug_report",
                          new=AsyncMock(return_value="Filed issue: https://x/1")):
            out = asyncio.run(copilot.Copilot._glm_tool_result(
                cog, _admin_ctx(),
                {"function": {"name": "file_github_issue",
                              "arguments": '{"title": "t", "error": "boom"}'}},
                {"github_token": "tok"}, debug, True))
        self.assertIn("Filed issue", out)
        self.assertTrue(any(d.startswith("tool=file_github_issue:")
                            for d in debug))

    def test_dispatch_rejects_non_admin(self):
        cog = copilot.Copilot.__new__(copilot.Copilot)
        debug = []
        out = asyncio.run(copilot.Copilot._glm_tool_result(
            cog, _non_admin_ctx(),
            {"function": {"name": "file_github_issue",
                          "arguments": '{"title": "t", "error": "boom"}'}},
            {"github_token": "tok"}, debug, True))
        self.assertIn("only the bot owner", out)
        self.assertIn("tool=file_github_issue:not_admin", debug)

    def test_dispatch_rejects_missing_ctx(self):
        # Fail closed: an unknown caller (ctx=None) must not reach the token.
        cog = copilot.Copilot.__new__(copilot.Copilot)
        debug = []
        out = asyncio.run(copilot.Copilot._glm_tool_result(
            cog, None,
            {"function": {"name": "file_github_issue",
                          "arguments": '{"title": "t", "error": "boom"}'}},
            {"github_token": "tok"}, debug, True))
        self.assertIn("only the bot owner", out)
        self.assertNotIn("Filed issue", out)


class CreateIssueTests(unittest.IsolatedAsyncioTestCase):
    async def test_label_422_retries_once_without_label(self):
        calls = []

        async def fake_post(session, token, payload):
            calls.append(dict(payload))
            if "labels" in payload:
                return 422, {"message": "Invalid labels: 'bot-reported'"}
            return 201, {"html_url": "https://github.com/iamsix/palbot/issues/3"}

        with patch.object(github_issues, "_post_issue", side_effect=fake_post):
            ok, url = await github_issues.create_issue(None, "tok", "t", "body")
        self.assertTrue(ok)
        self.assertEqual(url, "https://github.com/iamsix/palbot/issues/3")
        self.assertEqual(len(calls), 2)
        self.assertIn("labels", calls[0])
        self.assertNotIn("labels", calls[1])  # retry dropped the label

    async def test_401_surfaces_token_guidance(self):
        with patch.object(github_issues, "_post_issue",
                          new=AsyncMock(return_value=(401, {"message": "Bad credentials"}))):
            ok, msg = await github_issues.create_issue(None, "tok", "t", "body")
        self.assertFalse(ok)
        self.assertIn("401", msg)
        self.assertIn("github_token", msg)

    async def test_403_surfaces_permission_guidance(self):
        with patch.object(github_issues, "_post_issue",
                          new=AsyncMock(return_value=(403, {"message": "Forbidden"}))):
            ok, msg = await github_issues.create_issue(None, "tok", "t", "body")
        self.assertFalse(ok)
        self.assertIn("403", msg)


class DedupeFailureTests(unittest.TestCase):
    def test_search_non_200_does_not_block_filing(self):
        # The documented contract: a flaky/rate-limited search (here a 403)
        # reads as 'no duplicate' and filing proceeds. Exercises the real
        # find_open_duplicate against a fake session, with create_issue mocked.
        class _Resp:
            status = 403

            async def json(self, content_type=None):
                return {"message": "Forbidden"}

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        class _Non200Session:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def get(self, url, headers=None):
                return _Resp()

        with patch.object(github_issues.aiohttp, "ClientSession",
                          lambda **kw: _Non200Session()), \
             patch.object(github_issues, "create_issue",
                          new=AsyncMock(return_value=(True, "https://github.com/x/9"))):
            out = asyncio.run(github_issues.submit_bug_report(
                "tok", "a title", TRACEBACK))
        self.assertIn("Filed issue", out)
        self.assertIn("https://github.com/x/9", out)

    def test_find_open_duplicate_swallows_unparseable_body(self):
        # A 200 with a non-JSON body raises ValueError inside the try; the
        # contract says it must read as 'no duplicate', not crash the turn.
        class _Resp:
            status = 200

            async def json(self, content_type=None):
                raise ValueError("not json")

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        class _SearchSession:
            def get(self, url, headers=None):
                return _Resp()

        result = asyncio.run(github_issues.find_open_duplicate(
            _SearchSession(), "tok", "abc123def456"))
        self.assertIsNone(result)


class ReadSourceTests(unittest.TestCase):
    def test_reads_file_within_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "mod.py"), "w", encoding="utf-8") as f:
                f.write("print('hello')\n")
            with patch.object(os, "getcwd", return_value=tmp):
                out = copilot._glm_read_source({"path": "mod.py"}, [], False)
        self.assertIn("print('hello')", out)
        self.assertIn("mod.py", out)

    def test_rejects_path_outside_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(os, "getcwd", return_value=tmp):
                out = copilot._glm_read_source({"path": "../secret.txt"}, [], False)
        self.assertIn("Error", out)
        self.assertIn("inside the bot's repo", out)

    def test_rejects_non_source_extension(self):
        # logfiles/ai_cache.db holds the API keys as plaintext SQLite pages.
        # A .db file is not a source type, so read_source refuses it whatever
        # directory it lives in.
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "logfiles"))
            with open(os.path.join(tmp, "logfiles", "ai_cache.db"), "wb") as f:
                f.write(b"secret-token-123")
            with patch.object(os, "getcwd", return_value=tmp):
                out = copilot._glm_read_source(
                    {"path": "logfiles/ai_cache.db"}, [], False)
        self.assertIn("Error", out)
        self.assertIn("logfiles/ai_cache.db", out)
        # The secret bytes must never reach the model's context.
        self.assertNotIn("secret-token-123", out)

    def test_rejects_config_dir(self):
        # config/config.py IS a .py file, but it is the gitignored real
        # config holding the Discord token + API keys, so the whole config/
        # dir is off-limits even though .py is a source type.
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "config"))
            with open(os.path.join(tmp, "config", "config.py"), "w",
                      encoding="utf-8") as f:
                f.write("token = 'secret-token-123'\n")
            with patch.object(os, "getcwd", return_value=tmp):
                out = copilot._glm_read_source(
                    {"path": "config/config.py"}, [], False)
        self.assertIn("Error", out)
        self.assertIn("config/", out)
        self.assertNotIn("secret-token-123", out)

    def test_missing_file_reports_gracefully(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(os, "getcwd", return_value=tmp):
                out = copilot._glm_read_source({"path": "nope.py"}, [], False)
        self.assertIn("no such file", out)

    def test_missing_path_rejected(self):
        out = copilot._glm_read_source({}, [], False)
        self.assertIn("Error", out)

    def test_dispatch_routes_to_handler(self):
        cog = copilot.Copilot.__new__(copilot.Copilot)
        debug = []
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "mod.py"), "w", encoding="utf-8") as f:
                f.write("x = 1\n")
            with patch.object(os, "getcwd", return_value=tmp):
                out = asyncio.run(copilot.Copilot._glm_tool_result(
                    cog, None,
                    {"function": {"name": "read_source",
                                  "arguments": '{"path": "mod.py"}'}},
                    {}, debug, True))
        self.assertIn("x = 1", out)
        self.assertTrue(any(d.startswith("tool=read_source:") for d in debug))


if __name__ == "__main__":
    unittest.main()