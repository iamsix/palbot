"""file_github_issue tool: python -m unittest discover -s tests -p test_github_issue.py."""

import asyncio
import unittest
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
            cog, None,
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
                cog, None,
                {"function": {"name": "file_github_issue",
                              "arguments": '{"title": "t", "error": "boom"}'}},
                {"github_token": "tok"}, debug, True))
        self.assertIn("Filed issue", out)
        self.assertTrue(any(d.startswith("tool=file_github_issue:")
                            for d in debug))


if __name__ == "__main__":
    unittest.main()