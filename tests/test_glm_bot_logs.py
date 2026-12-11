"""get_bot_logs tool: python -m unittest discover -s tests -p test_glm_bot_logs.py."""

import os
import tempfile
import unittest
from unittest.mock import patch

from modules import copilot
from modules.copilot import (_GLM_BOT_LOGS_TOOL, _GLM_TOOLS,
                             _glm_get_bot_logs)

LOG = (
    "[2026-12-11 10:00:00] INFO [bot] started\n"
    "[2026-12-11 10:00:01] INFO [bot] logged in\n"
    "[2026-12-11 10:05:00] ERROR [bot] GLM command error: boom\n"
    "Traceback (most recent call last):\n"
    '  File "x.py", line 1, in <module>\n'
    "ValueError: boom\n"
    "[2026-12-11 10:06:00] INFO [bot] recovered\n"
)


class BotLogsToolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.log_path = os.path.join(self.tmp.name, "debug.log")
        with open(self.log_path, "w", encoding="utf-8") as f:
            f.write(LOG)
        patcher = patch.object(copilot, "BOT_LOG_PATH", self.log_path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_tool_registered(self):
        self.assertIn(_GLM_BOT_LOGS_TOOL, _GLM_TOOLS)
        self.assertEqual(_GLM_BOT_LOGS_TOOL["function"]["name"], "get_bot_logs")

    def test_tail_returns_recent_records(self):
        out = _glm_get_bot_logs({"lines": 3}, [], True)
        self.assertIn("showing 3 of 4 records", out)
        self.assertIn("recovered", out)
        self.assertIn("ValueError: boom", out)
        self.assertNotIn("started", out)

    def test_filter_keeps_multiline_traceback_intact(self):
        out = _glm_get_bot_logs({"filter": "traceback"}, [], False)
        self.assertIn("showing 1 of 4 records matching 'traceback'", out)
        self.assertIn("Traceback (most recent call last):", out)
        self.assertIn("ValueError: boom", out)
        self.assertNotIn("recovered", out)

    def test_lines_cap_and_default(self):
        self.assertIn("showing 2 of 4 records",
                      _glm_get_bot_logs({"lines": 2}, [], False))
        self.assertIn("showing 4 of 4 records",
                      _glm_get_bot_logs({}, [], False))
        self.assertIn("showing 4 of 4 records",
                      _glm_get_bot_logs({"lines": 9999}, [], False))

    def test_missing_log_reports_gracefully(self):
        with patch.object(copilot, "BOT_LOG_PATH",
                          os.path.join(self.tmp.name, "nope.log")):
            out = _glm_get_bot_logs({}, [], False)
        self.assertIn("empty or missing", out)

    def test_no_match_reports_gracefully(self):
        out = _glm_get_bot_logs({"filter": "zzz"}, [], False)
        self.assertIn("No log records matching 'zzz'", out)
        self.assertIn("4 records scanned", out)

    def test_result_stays_within_char_budget(self):
        with open(self.log_path, "w", encoding="utf-8") as f:
            for i in range(300):
                f.write(f"[2026-12-11 10:00:00] INFO [bot] record {i} "
                        + "x" * 200 + "\n")
        out = _glm_get_bot_logs({"lines": 500}, [], False)
        self.assertLessEqual(len(out), copilot._LOG_RESULT_CHARS + 200)
        self.assertIn("record 299", out)  # most recent kept

    def test_dispatch_routes_to_handler(self):
        import asyncio
        cog = copilot.Copilot.__new__(copilot.Copilot)
        debug = []
        out = asyncio.run(copilot.Copilot._glm_tool_result(
            cog, None,
            {"function": {"name": "get_bot_logs",
                          "arguments": '{"filter": "error"}'}},
            {}, debug, True))
        self.assertIn("GLM command error", out)
        self.assertIn('tool=get_bot_logs:"error"', debug)


if __name__ == "__main__":
    unittest.main()