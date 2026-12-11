"""list_server_emoji tool: python -m unittest discover -s tests -p test_glm_list_emoji.py."""

import asyncio
import json
import unittest
from types import SimpleNamespace

from modules import copilot
from modules.copilot import _GLM_LIST_EMOJI_TOOL, _GLM_TOOLS


def make_emoji(name, id_, animated=False):
    return SimpleNamespace(name=name, id=id_, animated=animated)


def make_ctx(emojis):
    return SimpleNamespace(guild=SimpleNamespace(emojis=emojis))


def call(ctx, args=None, debug=None):
    cog = copilot.Copilot.__new__(copilot.Copilot)
    return asyncio.run(copilot.Copilot._glm_tool_result(
        cog, ctx,
        {"function": {"name": "list_server_emoji",
                      "arguments": json.dumps(args or {})}},
        {}, debug if debug is not None else [], True))


EMOJIS = [make_emoji("palshib", 111), make_emoji("party", 222, animated=True)]


class ListServerEmojiTests(unittest.TestCase):
    def test_tool_registered(self):
        self.assertIn(_GLM_LIST_EMOJI_TOOL, _GLM_TOOLS)
        self.assertEqual(_GLM_LIST_EMOJI_TOOL["function"]["name"],
                         "list_server_emoji")

    def test_lists_react_ready_forms(self):
        out = call(make_ctx(EMOJIS))
        self.assertIn("<:palshib:111>", out)
        self.assertIn("<a:party:222>", out)
        self.assertIn("2 of 2 server emoji", out)

    def test_filter_narrows_by_name(self):
        out = call(make_ctx(EMOJIS), {"filter": "pal"})
        self.assertIn("<:palshib:111>", out)
        self.assertNotIn("<a:party:222>", out)
        self.assertIn("matching 'pal'", out)

    def test_empty_server_is_graceful(self):
        out = call(make_ctx([]))
        self.assertIn("No custom emoji on this server", out)

    def test_filter_no_match_is_graceful(self):
        out = call(make_ctx(EMOJIS), {"filter": "zzz"})
        self.assertIn("No custom emoji on this server matching 'zzz'", out)

    def test_cap_truncates_long_rosters(self):
        emojis = [make_emoji(f"e{i}", i) for i in range(150)]
        out = call(make_ctx(emojis))
        self.assertIn("... and 50 more.", out)
        self.assertIn("[100 of 150 server emoji", out)

    def test_debug_line_records_call(self):
        debug = []
        call(make_ctx(EMOJIS), debug=debug)
        self.assertIn("tool=list_server_emoji", debug)


if __name__ == "__main__":
    unittest.main()