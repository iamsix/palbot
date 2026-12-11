"""get_recent_errors tool + !health diagnostic: python -m unittest discover -s tests -p test_bot_health.py."""

import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from modules import copilot
from modules.copilot import (_GLM_RECENT_ERRORS_TOOL, _GLM_TOOLS,
                             _group_recent_errors, _summarize_recent_errors)
from modules.health import _health_lines

LOG = (
    "[2026-12-11 10:00:00] INFO [bot] started\n"
    "[2026-12-11 10:05:00] ERROR [bot] GLM command error: boom\n"
    "Traceback (most recent call last):\n"
    '  File "x.py", line 1, in <module>\n'
    "ValueError: boom\n"
    "[2026-12-11 10:06:00] INFO [bot] recovered\n"
    "[2026-12-11 10:07:00] ERROR [bot] GLM command error: boom2\n"
    "Traceback (most recent call last):\n"
    '  File "y.py", line 2, in <module>\n'
    "ValueError: boom2\n"
    "[2026-12-11 10:08:00] ERROR [bot.cmd:12] discord.ext.commands."
    "errors.CommandNotFound: Command not found\n"
)


class RecentErrorsToolTests(unittest.TestCase):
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
        self.assertIn(_GLM_RECENT_ERRORS_TOOL, _GLM_TOOLS)
        self.assertEqual(_GLM_RECENT_ERRORS_TOOL["function"]["name"],
                         "get_recent_errors")

    def test_groups_errors_newest_first(self):
        summary, n_errors = _group_recent_errors()
        self.assertEqual(n_errors, 3)
        self.assertEqual(len(summary), 2)
        self.assertEqual(summary[0][0],
                         "discord.ext.commands.errors.CommandNotFound")
        self.assertEqual(summary[0][1], 1)
        self.assertEqual(summary[1][:3],
                         ("ValueError", 2, "2026-12-11 10:07:00"))
        self.assertEqual(summary[1][3], "ValueError: boom2")

    def test_summary_format(self):
        out = _summarize_recent_errors()
        self.assertIn("3 error/traceback records", out)
        self.assertIn("ValueError (2x, latest 2026-12-11 10:07:00)", out)
        self.assertIn("CommandNotFound (1x", out)

    def test_clean_log_reports_none(self):
        with open(self.log_path, "w", encoding="utf-8") as f:
            f.write("[2026-12-11 10:00:00] INFO [bot] all good\n")
        self.assertIn("No ERROR/CRITICAL or traceback records",
                      _summarize_recent_errors())

    def test_missing_log_reports_gracefully(self):
        with patch.object(copilot, "BOT_LOG_PATH",
                          os.path.join(self.tmp.name, "nope.log")):
            self.assertIn("No ERROR/CRITICAL", _summarize_recent_errors())

    def test_dispatch_routes_to_handler(self):
        import asyncio
        cog = copilot.Copilot.__new__(copilot.Copilot)
        debug = []
        out = asyncio.run(copilot.Copilot._glm_tool_result(
            cog, None,
            {"function": {"name": "get_recent_errors", "arguments": "{}"}},
            {}, debug, True))
        self.assertIn("error/traceback records", out)
        self.assertIn("tool=get_recent_errors", debug)


class HealthDiagnosticTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.moddir = Path(self.tmp.name) / "modules"
        self.moddir.mkdir()
        for name in ("alpha.py", "beta.py"):
            (self.moddir / name).write_text("", encoding="utf-8")
        self.log_path = Path(self.tmp.name) / "debug.log"
        self.log_path.write_text(LOG, encoding="utf-8")
        patcher = patch.object(copilot, "BOT_LOG_PATH", str(self.log_path))
        patcher.start()
        self.addCleanup(patcher.stop)

    def _bot(self, **overrides):
        bot = SimpleNamespace(
            uptime=datetime.now(timezone.utc) - timedelta(hours=2, minutes=13),
            latency=0.042,
            moddir=str(self.moddir),
            cogs=["Alpha", "Beta"],
            module_errors={},
            cc_conn=None,
        )
        for key, value in overrides.items():
            setattr(bot, key, value)
        return bot

    def test_healthy_bot_summary(self):
        text = "\n".join(_health_lines(self._bot()))
        self.assertIn("uptime: 2h 13m", text)
        self.assertIn("gateway latency: 42 ms", text)
        self.assertIn("2 on disk, 2 cogs loaded, no load errors", text)
        self.assertIn("customcommands db: not connected", text)
        self.assertIn("debug.log:", text)
        self.assertIn("CommandNotFound x1, ValueError x2", text)

    def test_failed_module_is_surfaced(self):
        bot = self._bot(module_errors={
            "chat": {"count": 2, "last_error": "ImportError: boom",
                     "at": "2026-12-11 11:00 UTC"}})
        text = "\n".join(_health_lines(bot))
        self.assertIn("- chat: failed 2x, last 2026-12-11 11:00 UTC", text)
        self.assertIn("ImportError: boom", text)

    def test_missing_log_reported(self):
        with patch.object(copilot, "BOT_LOG_PATH",
                          os.path.join(self.tmp.name, "nope.log")):
            text = "\n".join(_health_lines(self._bot()))
        self.assertIn("debug.log: missing", text)


if __name__ == "__main__":
    unittest.main()