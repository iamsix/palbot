"""get_role_info tool: python -m unittest discover -s tests -p test_glm_role_info.py."""

import asyncio
import json
import unittest
from types import SimpleNamespace

from modules import copilot
from modules.copilot import _GLM_ROLE_INFO_TOOL, _GLM_TOOLS

ROLE_ID = 1145909104452317305


def make_role(name="RIP Mark Sanchez", colour=0xFF0000):
    return SimpleNamespace(
        name=name,
        position=3,
        members=[1, 2, 3],
        mentionable=True,
        managed=False,
        colour=SimpleNamespace(value=colour),
    )


def make_ctx(roles=None, guild=True):
    if not guild:
        return SimpleNamespace(guild=None)
    if roles is None:
        roles = {ROLE_ID: make_role()}
    return SimpleNamespace(guild=SimpleNamespace(get_role=roles.get))


def call(ctx, who, debug=None):
    cog = copilot.Copilot.__new__(copilot.Copilot)
    return asyncio.run(copilot.Copilot._glm_tool_result(
        cog, ctx,
        {"function": {"name": "get_role_info",
                      "arguments": json.dumps({"who": who})}},
        {}, debug if debug is not None else [], True))


class RoleInfoToolTests(unittest.TestCase):
    def test_tool_registered(self):
        self.assertIn(_GLM_ROLE_INFO_TOOL, _GLM_TOOLS)
        self.assertEqual(_GLM_ROLE_INFO_TOOL["function"]["name"],
                         "get_role_info")

    def test_mention_resolves_to_role_name(self):
        out = call(make_ctx(), f"<@&{ROLE_ID}>")
        self.assertIn("RIP Mark Sanchez", out)
        self.assertIn(f"role id={ROLE_ID}", out)
        self.assertIn("members=3", out)
        self.assertIn("#ff0000", out)

    def test_bare_id_resolves(self):
        out = call(make_ctx(), str(ROLE_ID))
        self.assertIn("RIP Mark Sanchez", out)

    def test_unknown_id_reports_gracefully(self):
        out = call(make_ctx(roles={}), str(ROLE_ID))
        self.assertIn(f"No role with id={ROLE_ID}", out)

    def test_non_id_input_rejected(self):
        out = call(make_ctx(), "mark sanchez")
        self.assertIn("Could not read a role ID", out)

    def test_missing_who_rejected(self):
        out = call(make_ctx(), "")
        self.assertIn("requires a non-empty 'who'", out)

    def test_dm_context_rejected(self):
        out = call(make_ctx(guild=False), str(ROLE_ID))
        self.assertIn("only available in a server channel", out)

    def test_debug_line_records_call(self):
        debug = []
        call(make_ctx(), f"<@&{ROLE_ID}>", debug=debug)
        self.assertIn(f'tool=get_role_info:"<@&{ROLE_ID}>"', debug)


if __name__ == "__main__":
    unittest.main()