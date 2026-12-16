"""AI config panel v2 + slash commands: python -m unittest discover -s tests -p test_aiconfig.py."""

import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord
from discord.ext import commands

from modules.ai_cache import AICache, SETTINGS_SPEC
from modules.aiconfig import (AIConfig, _AclCardView, _AclUserModal, _GROUPS,
                              _GroupModal, _HUMAN_LABELS, _PanelView, _TOGGLES,
                              _TOOL_SUMMARIES, _ToolCardView,
                              _field_placeholder, _fmt_current,
                              _glm_settings_autocomplete,
                              _settings_autocomplete)


def mock_interaction(guild_id=1, channel_id=11):
    interaction = Mock()
    interaction.guild.id = guild_id
    interaction.channel.id = channel_id
    interaction.response.send_message = AsyncMock()
    interaction.response.edit_message = AsyncMock()
    interaction.response.send_modal = AsyncMock()
    interaction.followup.send = AsyncMock()
    return interaction


def all_sent_text(interaction):
    """Every message text sent through response or followup."""
    calls = list(interaction.response.send_message.await_args_list)
    calls += list(interaction.followup.send.await_args_list)
    return "\n".join(c.args[0] for c in calls if c.args)


class RegistrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_cog_registers_slash_commands(self):
        bot = commands.Bot(command_prefix="!", intents=discord.Intents.none())
        try:
            await bot.add_cog(AIConfig(bot))
            names = {c.name for c in bot.tree.get_commands()}
            self.assertTrue({"aiconfig", "claiconfig", "glmconfig"} <= names)
        finally:
            await bot.close()


class AutocompleteTests(unittest.TestCase):
    def test_settings_autocomplete_filters(self):
        import asyncio
        choices = asyncio.run(_settings_autocomplete(None, "price"))
        self.assertEqual([c.value for c in choices],
                         ["glm_price_input", "glm_price_output", "glm_price_cache"])

    def test_glm_autocomplete_prefixed(self):
        import asyncio
        choices = asyncio.run(_glm_settings_autocomplete(None, ""))
        self.assertTrue(choices)
        self.assertTrue(all(c.value.startswith("glm_") for c in choices))
        self.assertLessEqual(len(choices), 25)

    def test_autocomplete_no_match(self):
        import asyncio
        self.assertEqual(asyncio.run(_settings_autocomplete(None, "zzz")), [])


class FormattingTests(unittest.TestCase):
    def test_fmt_current_secret(self):
        self.assertEqual(_fmt_current("glm_api_key", "abc"), "✓ set")
        self.assertEqual(_fmt_current("glm_api_key", ""), "✗ not set")

    def test_fmt_current_numeric_shows_range(self):
        self.assertEqual(_fmt_current("glm_max_output_tokens", 2500),
                         "2500 · range 100-8000")

    def test_fmt_current_marks_default(self):
        default = SETTINGS_SPEC["glm_max_output_tokens"][0]
        self.assertEqual(_fmt_current("glm_max_output_tokens", default),
                         f"{default} · range 100-8000 *(default)*")

    def test_fmt_current_unset_string(self):
        self.assertEqual(_fmt_current("glm_system_prompt", ""), "(unset)")

    def test_fmt_current_truncates_long_values(self):
        out = _fmt_current("glm_system_prompt", "x" * 200)
        self.assertLessEqual(len(out), 61)
        self.assertTrue(out.endswith("..."))

    def test_field_placeholder_shows_current_and_default_marker(self):
        ph = _field_placeholder("glm_max_output_tokens", 2000)
        self.assertIn("now: 2000 (default)", ph)
        self.assertIn("100-8000", ph)
        self.assertIn("blank = keep", ph)
        ph2 = _field_placeholder("glm_max_output_tokens", 2500)
        self.assertIn("now: 2500", ph2)
        self.assertNotIn("(default)", ph2)

    def test_field_placeholder_secret_and_prompt(self):
        self.assertEqual(_field_placeholder("glm_api_key", ""),
                         "now: not set · blank = keep")
        self.assertEqual(_field_placeholder("glm_api_key", "sk-123"),
                         "now: set · blank = keep")
        self.assertEqual(_field_placeholder("glm_system_prompt", ""),
                         "empty = built-in prompt · blank = keep")

    def test_field_placeholder_length_cap(self):
        ph = _field_placeholder("glm_model", "x" * 500)
        self.assertLessEqual(len(ph), 100)


class PanelCoverageTests(unittest.TestCase):
    def test_groups_and_toggles_cover_all_settings_exactly_once(self):
        grouped = [k for _label, _title, fields in _GROUPS for k in fields]
        toggled = [k for k, _pretty in _TOGGLES]
        # glm_tools_disabled lives in the tools menu, not a group or toggle
        all_keys = grouped + toggled + ["glm_tools_disabled"]
        self.assertEqual(len(all_keys), len(set(all_keys)), "duplicate setting")
        self.assertEqual(set(all_keys), set(SETTINGS_SPEC), "coverage mismatch")

    def test_group_modals_fit_five_fields(self):
        for _label, _title, fields in _GROUPS:
            self.assertLessEqual(len(fields), 5)

    def test_group_labels_unique(self):
        labels = [label for label, _t, _f in _GROUPS]
        self.assertEqual(len(labels), len(set(labels)))

    def test_human_labels_cover_every_setting(self):
        self.assertEqual(set(_HUMAN_LABELS), set(SETTINGS_SPEC))
        for key, label in _HUMAN_LABELS.items():
            self.assertLessEqual(len(label), 45, key)
            self.assertNotEqual(label, key, f"{key} has no human label")


class PanelViewTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cache = AICache(os.path.join(self.tmp.name, "logs"))

        async def _cleanup():
            await self.cache.close()
            self.tmp.cleanup()

        self.addAsyncCleanup(_cleanup)

    async def _panel(self, **kwargs):
        settings = await self.cache.get_all_settings(1, 11)
        return _PanelView(self.cache, 1, 11, settings, **kwargs)

    async def test_panel_layout(self):
        panel = await self._panel()
        buttons = [i for i in panel.children if isinstance(i, discord.ui.Button)]
        selects = [i for i in panel.children if isinstance(i, discord.ui.Select)]
        # 1 scope + 6 toggles + AI access; groups and tools live in menus
        self.assertEqual(len(buttons), 8)
        self.assertEqual(len(selects), 2)
        self.assertEqual(panel.scope_id, 11)

    async def test_toggle_labels_state_the_setting_and_state(self):
        panel = await self._panel()
        labels = [b.label for b in panel.children if isinstance(b, discord.ui.Button)]
        # debug defaults to "off"
        self.assertIn("🔧 Debug line: off ⚪️", labels)
        # glm_show_reasoning defaults to "off"
        self.assertIn("🧠 Reasoning display: off ⚪️", labels)
        # these default to "on"
        self.assertIn("🔧 GLM tools: ON 🟢", labels)
        self.assertIn("📜 History context: ON 🟢", labels)

    async def test_scope_button_flips_server_scope(self):
        panel = await self._panel()
        scope_btn = next(i for i in panel.children
                         if isinstance(i, discord.ui.Button) and "Scope" in i.label)
        interaction = mock_interaction()
        await scope_btn.callback(interaction)
        self.assertTrue(panel.server_scope)
        self.assertIsNone(panel.scope_id)
        self.assertIn("server-wide", scope_btn.label)
        interaction.response.edit_message.assert_awaited_once()

    async def test_toggle_button_flips_setting_and_label(self):
        panel = await self._panel()
        await self.cache.set_setting(1, 11, "debug", "on")
        panel.settings["debug"] = "on"
        toggle = next(i for i in panel.children
                      if isinstance(i, discord.ui.Button) and "Debug line" in i.label)
        interaction = mock_interaction()
        await toggle.callback(interaction)
        self.assertEqual(await self.cache.get_setting(1, 11, "debug"), "off")
        self.assertIn("🔧 Debug line: off ⚪️", toggle.label)
        self.assertEqual(toggle.style, discord.ButtonStyle.secondary)
        interaction.response.edit_message.assert_awaited_once()

    async def test_settings_select_opens_group_modal(self):
        panel = await self._panel()
        select = next(i for i in panel.children
                      if isinstance(i, discord.ui.Select)
                      and i.custom_id == "aiconfig_settings")
        select._values = ["💰 GLM pricing"]
        interaction = mock_interaction()
        await select.callback(interaction)
        interaction.response.send_modal.assert_awaited_once()
        modal = interaction.response.send_modal.await_args.args[0]
        self.assertIsInstance(modal, _GroupModal)
        self.assertEqual(modal.fields,
                         ("glm_price_input", "glm_price_output",
                          "glm_price_cache"))

    async def test_tools_select_shows_state_and_opens_card(self):
        panel = await self._panel()
        select = next(i for i in panel.children
                      if isinstance(i, discord.ui.Select)
                      and i.custom_id == "aiconfig_tools")
        labels = [o.label for o in select.options]
        self.assertIn("web_search · ON 🟢", labels)
        await self.cache.set_setting(1, 11, "glm_tools_disabled", "web_search")
        panel.settings["glm_tools_disabled"] = "web_search"
        select._refresh()
        self.assertIn("web_search · off ⚪️",
                      [o.label for o in select.options])
        select._values = ["get_role_info"]
        interaction = mock_interaction()
        await select.callback(interaction)
        text = interaction.response.send_message.await_args.args[0]
        self.assertIn("**get_role_info**", text)
        self.assertIn("Currently: **on 🟢**", text)

    async def test_tool_menu_descriptions_are_clean_summaries(self):
        panel = await self._panel()
        select = next(i for i in panel.children
                      if getattr(i, "custom_id", None) == "aiconfig_tools")
        self.assertEqual(len(select.options), len(_TOOL_SUMMARIES))
        for option in select.options:
            name = option.label.split(" · ")[0]
            # Human summaries, never mid-word truncations of the schema text
            self.assertEqual(option.description, _TOOL_SUMMARIES[name])
            self.assertLessEqual(len(option.description), 100)

    async def test_tool_card_button_flips_disabled_list(self):
        panel = await self._panel()
        btn = _ToolCardView(panel, "web_search").children[0]
        interaction = mock_interaction()
        await btn.callback(interaction)
        self.assertEqual(await self.cache.get_setting(1, 11, "glm_tools_disabled"),
                         "web_search")
        await btn.callback(interaction)
        self.assertEqual(await self.cache.get_setting(1, 11, "glm_tools_disabled"),
                         "")
        self.assertEqual(interaction.response.edit_message.await_count, 2)

    async def test_modal_placeholders_show_current_values(self):
        panel = await self._panel()
        await self.cache.set_setting(1, 11, "glm_max_output_tokens", "2500")
        panel.settings["glm_max_output_tokens"] = 2500
        modal = _GroupModal(self.cache, 1, 11, "GLM model & output",
                            ("glm_max_output_tokens", "glm_max_thinking_tokens"),
                            panel.settings)
        ph = modal.children[0].placeholder
        self.assertIn("now: 2500", ph)
        self.assertNotIn("(default)", ph)
        # thinking budget untouched -> still at default
        self.assertIn("(default)", modal.children[1].placeholder)


class AclPanelTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cache = AICache(os.path.join(self.tmp.name, "logs"))

        async def _cleanup():
            await self.cache.close()
            self.tmp.cleanup()

        self.addAsyncCleanup(_cleanup)
        self.member = SimpleNamespace(id=606249790522523668,
                                      display_name="Kpampus", name="kpampus")
        self.guild = SimpleNamespace(
            id=1,
            members=[self.member],
            get_member=lambda uid: self.member if uid == self.member.id else None,
            fetch_member=AsyncMock(return_value=self.member))

    def _interaction(self):
        interaction = mock_interaction()
        interaction.guild = self.guild
        interaction.user.id = 99
        return interaction

    async def _panel(self):
        return _PanelView(self.cache, 1, 11, {})

    async def test_acl_button_opens_access_card(self):
        panel = await self._panel()
        btn = next(i for i in panel.children
                   if isinstance(i, discord.ui.Button) and "AI access" in i.label)
        interaction = self._interaction()
        await btn.callback(interaction)
        interaction.response.send_message.assert_awaited_once()
        text = interaction.response.send_message.await_args.args[0]
        view = interaction.response.send_message.await_args.kwargs["view"]
        self.assertIn("AI access", text)
        self.assertIn("Enforcement", text)
        self.assertIsInstance(view, _AclCardView)
        self.assertEqual(len(view.children), 4)

    async def test_enforce_toggle_flips_and_relabels(self):
        panel = await self._panel()
        card = _AclCardView(panel, False)
        btn = card.children[0]
        self.assertIn("OFF", btn.label)
        interaction = self._interaction()
        await btn.callback(interaction)
        self.assertTrue(await self.cache.acl_is_enforced(1))
        self.assertIn("ON", btn.label)
        interaction.response.edit_message.assert_awaited_once()

    async def test_add_and_remove_roundtrip(self):
        panel = await self._panel()
        add = _AclUserModal(panel, "add")
        add.children[0]._values = [str(self.member.id)]  # UserSelect
        add.children[1]._value = "allow"
        interaction = self._interaction()
        await add.on_submit(interaction)
        self.assertIn("Added", interaction.response.send_message.await_args.args[0])
        rules = await self.cache.acl_list_rules(1)
        self.assertEqual(len(rules), 1)
        self.assertIn(self.member.id, rules[0]["user_ids"])
        rm = _AclUserModal(panel, "remove")
        rm.children[0]._value = str(rules[0]["rule_order"])
        await rm.on_submit(interaction)
        self.assertIn("Removed", interaction.response.send_message.await_args.args[0])
        self.assertEqual(await self.cache.acl_list_rules(1), [])

    async def test_add_via_user_select_resolves_member(self):
        # The UserSelect resolves to a Member in the live flow; the modal pulls
        # the id off it and stores the rule, so a later name change can't
        # orphan it. The stored value is the snowflake, not a name string.
        panel = await self._panel()
        modal = _AclUserModal(panel, "add")
        modal.children[0]._values = [self.member]  # a resolved Member, not a string
        modal.children[1]._value = "deny"
        interaction = self._interaction()
        await modal.on_submit(interaction)
        self.assertIn("Added", interaction.response.send_message.await_args.args[0])
        rules = await self.cache.acl_list_rules(1)
        self.assertEqual(len(rules), 1)
        self.assertIn(self.member.id, rules[0]["user_ids"])
        self.assertEqual(rules[0]["action"], "deny")

    async def test_bad_action_rejected(self):
        # The action text input must be allow/deny; anything else is rejected
        # before the rule is written.
        panel = await self._panel()
        modal = _AclUserModal(panel, "add")
        modal.children[0]._values = [str(self.member.id)]
        modal.children[1]._value = "maybe"
        interaction = self._interaction()
        await modal.on_submit(interaction)
        self.assertIn("❌", interaction.response.send_message.await_args.args[0])
        self.assertEqual(await self.cache.acl_list_rules(1), [])

    async def test_list_button_shows_member_names(self):
        panel = await self._panel()
        await self.cache.acl_add_rule(1, [self.member.id], "allow", 99)
        card = _AclCardView(panel, True)
        btn = next(i for i in card.children if "List" in i.label)
        interaction = self._interaction()
        await btn.callback(interaction)
        text = interaction.response.edit_message.await_args.kwargs["content"]
        self.assertIn("Kpampus", text)


class GroupModalTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cache = AICache(os.path.join(self.tmp.name, "logs"))

        async def _cleanup():
            await self.cache.close()
            self.tmp.cleanup()

        self.addAsyncCleanup(_cleanup)

    def _modal(self, fields=("glm_max_output_tokens", "glm_max_thinking_tokens"),
               settings=None):
        return _GroupModal(self.cache, 1, 11, "GLM model & output", fields,
                           settings or {})

    async def test_modal_fields_use_human_labels(self):
        modal = _GroupModal(self.cache, 1, 11, "GLM pricing ($/M tokens)",
                            ("glm_price_input", "glm_price_output",
                             "glm_price_cache"), {})
        self.assertEqual([item.label for item in modal.children],
                         ["Input $/M tokens", "Output $/M tokens",
                          "Cache-read $/M tokens"])

    def test_modal_dispatches_via_on_submit(self):
        # discord.py's Modal dispatcher only calls on_submit; a `callback`
        # hook (the Button/Select one) would be dead code and the submit
        # interaction would time out with a client-side error.
        self.assertIn("on_submit", _GroupModal.__dict__)
        self.assertNotIn("callback", _GroupModal.__dict__)

    async def test_partial_form_changes_only_filled_fields(self):
        modal = self._modal()
        modal.children[0]._value = "2500"
        interaction = mock_interaction()
        await modal.on_submit(interaction)
        self.assertEqual(await self.cache.get_setting(1, 11, "glm_max_output_tokens"), 2500)
        self.assertEqual(await self.cache.get_setting(1, 11, "glm_max_thinking_tokens"),
                         SETTINGS_SPEC["glm_max_thinking_tokens"][0])
        msg = interaction.response.send_message.await_args.args[0]
        self.assertIn("glm_max_output_tokens", msg)
        self.assertNotIn("glm_max_thinking_tokens", msg)

    async def test_all_blank_is_noop(self):
        modal = self._modal()
        for item in modal.children:
            item._value = ""
        interaction = mock_interaction()
        await modal.on_submit(interaction)
        self.assertIn("Nothing changed", interaction.response.send_message.await_args.args[0])

    async def test_reset_word_restores_default(self):
        await self.cache.set_setting(1, 11, "glm_max_output_tokens", "2500")
        modal = self._modal(fields=("glm_max_output_tokens",))
        modal.children[0]._value = "default"
        interaction = mock_interaction()
        await modal.on_submit(interaction)
        self.assertEqual(await self.cache.get_setting(1, 11, "glm_max_output_tokens"),
                         SETTINGS_SPEC["glm_max_output_tokens"][0])

    async def test_invalid_value_reports_error(self):
        modal = self._modal(fields=("glm_max_output_tokens",))
        modal.children[0]._value = "abc"
        interaction = mock_interaction()
        await modal.on_submit(interaction)
        msg = interaction.response.send_message.await_args.args[0]
        self.assertIn("❌", msg)
        self.assertEqual(await self.cache.get_setting(1, 11, "glm_max_output_tokens"),
                         SETTINGS_SPEC["glm_max_output_tokens"][0])

    async def test_scope_server_wide_when_channel_id_none(self):
        modal = _GroupModal(self.cache, 1, None, "t", ("debug",), {})
        modal.children[0]._value = "off"
        interaction = mock_interaction()
        await modal.on_submit(interaction)
        self.assertEqual(await self.cache.get_setting(1, None, "debug"), "off")


class SlashConfigCommandTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cog = AIConfig.__new__(AIConfig)
        self.cog.bot = Mock()
        self.cog.ai_cache = AICache(os.path.join(self.tmp.name, "logs"))

        async def _cleanup():
            await self.cog.ai_cache.close()
            self.tmp.cleanup()

        self.addAsyncCleanup(_cleanup)

    async def test_show_all_lists_settings(self):
        interaction = mock_interaction()
        await self.cog._run_config(interaction, None, None, "AI Settings")
        text = all_sent_text(interaction)
        self.assertIn("AI Settings", text)
        self.assertIn("glm_model", text)
        # descriptions explain what each setting controls
        self.assertIn("`glm_model` — Model name to use for GLM responses", text)
        self.assertIn("now:", text)

    async def test_set_setting(self):
        interaction = mock_interaction()
        await self.cog._run_config(interaction, "glm_price_input", "0.0035", "GLM Settings",
                                   prefix="glm_")
        self.assertEqual(await self.cog.ai_cache.get_setting(1, 11, "glm_price_input"), 0.0035)

    async def test_wrong_prefix_rejected(self):
        interaction = mock_interaction()
        await self.cog._run_config(interaction, "answer_model", "x", "GLM Settings",
                                   prefix="glm_")
        msg = interaction.response.send_message.await_args.args[0]
        self.assertTrue(msg.startswith("❌"))

    async def test_missing_value_shows_usage(self):
        interaction = mock_interaction()
        await self.cog._run_config(interaction, "glm_model", None, "GLM Settings",
                                   prefix="glm_")
        msg = interaction.response.send_message.await_args.args[0]
        self.assertIn("Usage:", msg)


if __name__ == "__main__":
    unittest.main()