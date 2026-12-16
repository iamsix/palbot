"""AI ACL ordered-rules tests: python -m unittest discover -s tests -p test_acl.py."""

import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from modules.ai_cache import AICache
from modules.copilot import Copilot, resolve_ai_member


class AclRulesTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cache = AICache(os.path.join(self.tmp.name, "logs"))

        async def _cleanup():
            await self.cache.close()
            self.tmp.cleanup()

        self.addAsyncCleanup(_cleanup)
        self.guild = 123456
        self.alice = 1001
        self.bob = 1002

    async def test_enforcement_off_allows_everyone(self):
        # The kill switch: enforcement off ignores the rule list entirely.
        await self.cache.acl_set_enforced(self.guild, False)
        await self.cache.acl_add_rule(self.guild, [self.alice], "deny", 999)
        self.assertTrue(await self.cache.acl_check(self.guild, self.alice))
        self.assertTrue(await self.cache.acl_check(self.guild, self.bob))

    async def test_enforcement_on_empty_rules_fails_open(self):
        await self.cache.acl_set_enforced(self.guild, True)
        self.assertTrue(await self.cache.acl_check(self.guild, self.alice))
        self.assertTrue(await self.cache.acl_check(self.guild, self.bob))

    async def test_deny_rule_blocks_only_that_user(self):
        await self.cache.acl_set_enforced(self.guild, True)
        await self.cache.acl_add_rule(self.guild, [self.alice], "deny", 999)
        self.assertFalse(await self.cache.acl_check(self.guild, self.alice))
        # bob matches no rule -> fail open.
        self.assertTrue(await self.cache.acl_check(self.guild, self.bob))

    async def test_wildcard_deny_blocks_everyone(self):
        await self.cache.acl_set_enforced(self.guild, True)
        await self.cache.acl_add_rule(self.guild, [0], "deny", 999)
        self.assertFalse(await self.cache.acl_check(self.guild, self.alice))
        self.assertFalse(await self.cache.acl_check(self.guild, self.bob))

    async def test_first_match_wins_by_order(self):
        await self.cache.acl_set_enforced(self.guild, True)
        # Wildcard deny at order 1 matches alice before her allow at order 2.
        await self.cache.acl_add_rule(self.guild, [0], "deny", 999)
        await self.cache.acl_add_rule(self.guild, [self.alice], "allow", 999)
        self.assertFalse(await self.cache.acl_check(self.guild, self.alice))
        # Reverse the order: alice's allow at order 1 now wins.
        await self.cache.acl_remove_rule(self.guild, 1)
        await self.cache.acl_remove_rule(self.guild, 2)
        await self.cache.acl_add_rule(self.guild, [self.alice], "allow", 999)
        await self.cache.acl_add_rule(self.guild, [0], "deny", 999)
        self.assertTrue(await self.cache.acl_check(self.guild, self.alice))
        self.assertFalse(await self.cache.acl_check(self.guild, self.bob))

    async def test_list_and_remove_rules(self):
        await self.cache.acl_add_rule(self.guild, [self.alice, self.bob],
                                      "allow", 999)
        rules = await self.cache.acl_list_rules(self.guild)
        self.assertEqual(len(rules), 1)
        self.assertEqual(sorted(rules[0]["user_ids"]), [self.alice, self.bob])
        self.assertEqual(rules[0]["action"], "allow")
        self.assertFalse(rules[0]["wildcard"])
        await self.cache.acl_remove_rule(self.guild, rules[0]["rule_order"])
        self.assertEqual(await self.cache.acl_list_rules(self.guild), [])

    async def test_legacy_acl_schema_resets_to_empty(self):
        # A database seeded in the OLD ai_acl shape (guild_id, user_id,
        # allowed) must be reset to an empty rules table, not migrated: no
        # allowlist carryover and no default deny. The ACL starts with no
        # rules, which fails open (everyone allowed) even when enforced.
        import sqlite3
        logdir = os.path.join(self.tmp.name, "logs")
        os.makedirs(logdir, exist_ok=True)
        db_path = os.path.join(logdir, "ai_cache.db")
        conn = sqlite3.connect(db_path)
        conn.execute(
            "CREATE TABLE ai_acl ("
            "guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, "
            "allowed INTEGER NOT NULL DEFAULT 0, "
            "PRIMARY KEY (guild_id, user_id))")
        conn.execute("INSERT INTO ai_acl VALUES (?, ?, 1)",
                     (self.guild, self.alice))
        conn.execute("INSERT INTO ai_acl VALUES (?, ?, 0)",
                     (self.guild, self.bob))
        conn.commit()
        conn.close()

        # Opening through AICache triggers the reset; enforce so the empty
        # rule list is actually exercised.
        await self.cache.acl_set_enforced(self.guild, True)
        # Nothing carried over: the rule list is empty and fails open.
        self.assertEqual(await self.cache.acl_list_rules(self.guild), [])
        self.assertTrue(await self.cache.acl_check(self.guild, self.alice))
        self.assertTrue(await self.cache.acl_check(self.guild, self.bob))
        # The reset leaves a working table: acl_add_rule still works.
        await self.cache.acl_add_rule(self.guild, [self.bob], "deny", 999)
        rules = await self.cache.acl_list_rules(self.guild)
        self.assertEqual(len(rules), 1)
        self.assertFalse(await self.cache.acl_check(self.guild, self.bob))
        self.assertTrue(await self.cache.acl_check(self.guild, self.alice))

    async def test_acl_add_rule_rejects_bad_action(self):
        with self.assertRaises(ValueError):
            await self.cache.acl_add_rule(self.guild, [self.alice], "maybe", 999)

    async def test_acl_add_rule_rejects_empty_user_ids(self):
        with self.assertRaises(ValueError):
            await self.cache.acl_add_rule(self.guild, [], "allow", 999)


class AclGateTests(unittest.IsolatedAsyncioTestCase):
    """The shared _ai_access_gate behind !clai/!sclai/!glm/!sglm."""

    def setUp(self):
        self.cog = Copilot.__new__(Copilot)
        self.cog.ai_cache = SimpleNamespace(
            acl_check=AsyncMock(return_value=True),
            get_setting=AsyncMock(return_value="on"))
        self.ctx = SimpleNamespace(
            guild=SimpleNamespace(id=1),
            author=SimpleNamespace(id=2, roles=[]),
            channel=SimpleNamespace(id=3),
            reply=AsyncMock(),
            bot=SimpleNamespace(is_owner=AsyncMock(return_value=False)))

    async def test_admin_bypasses_acl_and_toggle(self):
        self.ctx.bot.is_owner = AsyncMock(return_value=True)
        self.assertTrue(await self.cog._ai_access_gate(self.ctx, "enabled"))
        self.cog.ai_cache.acl_check.assert_not_awaited()

    async def test_acl_deny_replies_and_blocks(self):
        self.cog.ai_cache.acl_check = AsyncMock(return_value=False)
        self.assertFalse(await self.cog._ai_access_gate(self.ctx, "enabled"))
        self.ctx.reply.assert_awaited_once()

    async def test_toggle_off_blocks_silently(self):
        self.cog.ai_cache.get_setting = AsyncMock(return_value="off")
        self.assertFalse(await self.cog._ai_access_gate(self.ctx, "enabled"))
        self.ctx.reply.assert_not_awaited()

    async def test_acl_pass_and_toggle_on_allows(self):
        self.assertTrue(await self.cog._ai_access_gate(self.ctx, "enabled"))
        self.ctx.reply.assert_not_awaited()


class ResolveAiMemberTests(unittest.IsolatedAsyncioTestCase):
    """resolve_ai_member's name-matching paths: it must not guess."""

    async def test_ambiguous_name_returns_none(self):
        # Two members share the name "john" -> ambiguous, no guess.
        guild = SimpleNamespace(members=[
            SimpleNamespace(name="john", display_name="John A"),
            SimpleNamespace(name="john", display_name="John B"),
        ])
        self.assertIsNone(await resolve_ai_member(guild, "John"))

    async def test_unknown_name_returns_none(self):
        guild = SimpleNamespace(members=[
            SimpleNamespace(name="alice", display_name="Alice"),
        ])
        self.assertIsNone(await resolve_ai_member(guild, "Bob"))

    async def test_unique_name_resolves(self):
        member = SimpleNamespace(name="alice", display_name="Alice")
        guild = SimpleNamespace(members=[member])
        self.assertIs(await resolve_ai_member(guild, "Alice"), member)


class ClaiAclCommandTests(unittest.IsolatedAsyncioTestCase):
    """!clai-acl argument parsing, especially the add branch's
    action-is-last-token rule that makes multi-word names work."""

    def setUp(self):
        self.cog = Copilot.__new__(Copilot)
        self.cog.ai_cache = SimpleNamespace(
            acl_add_rule=AsyncMock(return_value=1),
            acl_remove_rule=AsyncMock(return_value=True),
            acl_list_rules=AsyncMock(return_value=[]),
            acl_is_enforced=AsyncMock(return_value=True),
            acl_set_enforced=AsyncMock())
        self.ctx = SimpleNamespace(
            guild=SimpleNamespace(id=1),
            author=SimpleNamespace(id=2),
            reply=AsyncMock())

    async def test_add_multiword_name_takes_action_as_last_token(self):
        # `add John Smith allow` must target "John Smith" with action "allow";
        # the old args[0]/args[1] split took "Smith" as the action and rejected it.
        member = SimpleNamespace(id=42, display_name="John Smith")
        with patch("modules.copilot.resolve_ai_member",
                   AsyncMock(return_value=member)) as mock_resolve:
            await Copilot.clai_acl.callback(
                self.cog, self.ctx, "add", "John", "Smith", "allow")
        # The resolver receives the full multi-word target.
        self.assertEqual(mock_resolve.call_args.args[1], "John Smith")
        # The rule is added with the resolved member and the correct action.
        self.cog.ai_cache.acl_add_rule.assert_awaited_once_with(1, [42], "allow", 2)

    async def test_add_rejects_action_that_is_not_allow_or_deny(self):
        # The last token must be allow/deny; nothing is added.
        await Copilot.clai_acl.callback(
            self.cog, self.ctx, "add", "Alice", "maybe")
        self.cog.ai_cache.acl_add_rule.assert_not_awaited()
        self.assertIn("allow", self.ctx.reply.await_args.args[0])

    async def test_add_wildcard_skips_member_resolution(self):
        with patch("modules.copilot.resolve_ai_member", AsyncMock()) as mock_resolve:
            await Copilot.clai_acl.callback(
                self.cog, self.ctx, "add", "wildcard", "deny")
        mock_resolve.assert_not_awaited()
        self.cog.ai_cache.acl_add_rule.assert_awaited_once_with(1, [0], "deny", 2)


if __name__ == "__main__":
    unittest.main()
