"""AI config panel v2 + slash commands: python -m unittest discover -s tests -p test_aiconfig.py."""

import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord
from discord.ext import commands

from modules.ai_cache import AICache, SETTINGS_SPEC
from modules.aiconfig import (AIConfig, _AclModal, _BackToAdminButton, _GROUPS,
                              _GroupModal, _HUMAN_LABELS, _ModelPickerButton,
                              _ModelPickerSelect, _ModelPickerView,
                              _MySettingsButton, _PanelView, _ScopeButton,
                              _ToggleButton, _ToolsModal, _TOGGLES,
                              _TOOL_SUMMARIES, _UserPanelView, _UserResetButton,
                              _UserToggleButton, _UserToolsButton,
                              _UserToolsModal, _USER_TOGGLES, _clip,
                              _discover_glm_models, _field_placeholder,
                              _fmt_current, _fresh_panel, _refresh_panel_message,
                              _rehome_picker_view,
                              _glm_settings_autocomplete, _model_option_desc, _settings_autocomplete,
                              _values_table)
from modules.copilot import _GLM_TOOLS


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

    def test_clip_respects_limit(self):
        # The ellipsis counts toward the cap; _clip must never exceed it.
        self.assertLessEqual(len(_clip("word " * 100, 100)), 100)
        self.assertLessEqual(len(_clip("x" * 200, 100)), 100)


class PanelCoverageTests(unittest.TestCase):
    def test_groups_and_toggles_cover_all_settings_exactly_once(self):
        grouped = [k for _label, _title, fields in _GROUPS for k in fields]
        toggled = [k for k, _pretty in _TOGGLES]
        # The tools modal owns the GLM tools master switch + the disabled list.
        tools_modal = ["glm_tools_enabled", "glm_tools_disabled"]
        # `enabled` (Clai commands) is intentionally off-panel — the owner
        # handles CLAI separately and sets it via /claiconfig. It is the one
        # known exception to panel coverage.
        off_panel = ["enabled"]
        covered = grouped + toggled + tools_modal
        self.assertEqual(len(covered), len(set(covered)), "duplicate setting")
        self.assertFalse(set(covered) & set(off_panel), "off-panel setting leaked")
        self.assertEqual(set(covered) | set(off_panel), set(SETTINGS_SPEC),
                         "coverage mismatch")

    def test_group_modals_fit_five_fields(self):
        # Discord caps a modal at 5 top-level components; each field is one.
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

    def test_panel_toggles_are_only_glm_enabled_and_debug(self):
        # Owner adjustment: the panel's instant-flip toggles are ONLY these
        # two. `enabled`, `glm_tools_enabled`, `glm_show_reasoning`, and
        # `context` all live elsewhere (off-panel / tools / agent / context).
        self.assertEqual([k for k, _p in _TOGGLES], ["glm_enabled", "debug"])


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

    async def test_panel_is_components_v2(self):
        panel = await self._panel()
        # One Components V2 message: 3 containers + 2 separators at top level.
        self.assertTrue(panel.has_components_v2())
        self.assertEqual(len(panel.children), 5)

    async def test_panel_layout(self):
        panel = await self._panel()
        buttons = [i for i in panel.walk_children()
                   if isinstance(i, discord.ui.Button)]
        selects = [i for i in panel.walk_children()
                   if isinstance(i, discord.ui.Select)]
        # 1 scope + 2 toggles + my-settings + tools entry + ACL entry + model
        # picker; the nine-ish groups live in the single settings select.
        self.assertEqual(len(buttons), 7)
        self.assertEqual(len(selects), 1)
        self.assertEqual(panel.scope_id, 11)

    async def test_toggle_buttons_use_colour_for_state_only(self):
        panel = await self._panel()
        toggles = {i.key: i for i in panel.walk_children()
                   if isinstance(i, _ToggleButton)}
        # Labels are the plain setting names — no emoji, no ON/off text.
        self.assertEqual(set(toggles), {"glm_enabled", "debug"})
        self.assertEqual(toggles["glm_enabled"].label, "GLM commands")
        self.assertEqual(toggles["debug"].label, "Debug line")
        # State is encoded once — by colour: glm_enabled defaults on (green),
        # debug defaults off (grey).
        self.assertEqual(toggles["glm_enabled"].style,
                         discord.ButtonStyle.success)
        self.assertEqual(toggles["debug"].style, discord.ButtonStyle.secondary)

    async def test_scope_button_flips_server_scope(self):
        panel = await self._panel()
        scope_btn = next(i for i in panel.walk_children()
                         if isinstance(i, _ScopeButton))
        interaction = mock_interaction()
        interaction.response.defer = AsyncMock()
        interaction.edit_original_response = AsyncMock()
        await scope_btn.callback(interaction)
        self.assertTrue(panel.server_scope)
        self.assertIsNone(panel.scope_id)
        self.assertIn("server-wide", scope_btn.label)
        interaction.response.defer.assert_awaited_once()
        interaction.edit_original_response.assert_awaited_once_with(
            view=panel)
        interaction.response.edit_message.assert_not_awaited()

    async def test_toggle_button_flips_setting_and_colour(self):
        # Build the panel with debug already on so the toggle's colour reflects
        # the current state (state is encoded by colour, computed at build).
        await self.cache.set_setting(1, 11, "debug", "on")
        panel = await self._panel()
        toggle = next(i for i in panel.walk_children()
                      if isinstance(i, _ToggleButton) and i.key == "debug")
        self.assertEqual(toggle.style, discord.ButtonStyle.success)  # on -> green
        interaction = mock_interaction()
        await toggle.callback(interaction)
        self.assertEqual(await self.cache.get_setting(1, 11, "debug"), "off")
        self.assertEqual(toggle.style, discord.ButtonStyle.secondary)  # off -> grey
        interaction.response.edit_message.assert_awaited_once()

    async def test_settings_select_descriptions_carry_live_values(self):
        panel = await self._panel()
        select = panel.settings_select
        # One option per settings group, each with a live-values description.
        self.assertEqual(len(select.options), len(_GROUPS))
        pricing = next(o for o in select.options if o.label == "💰 GLM pricing")
        self.assertIn("glm_price_input", pricing.description)
        self.assertLessEqual(len(pricing.description), 100)

    async def test_settings_select_opens_group_modal(self):
        panel = await self._panel()
        select = panel.settings_select
        select._values = ["💰 GLM pricing"]
        interaction = mock_interaction()
        await select.callback(interaction)
        interaction.response.send_modal.assert_awaited_once()
        modal = interaction.response.send_modal.await_args.args[0]
        self.assertIsInstance(modal, _GroupModal)
        self.assertEqual(modal.fields,
                         ("glm_price_input", "glm_price_output",
                           "glm_price_cache"))

    async def test_values_table_shows_every_group_at_zero_clicks(self):
        panel = await self._panel()
        table = _values_table(panel.settings)
        self.assertTrue(table.startswith("```"))
        # Every group's short name appears in the monospace readout.
        for label, _t, _f in _GROUPS:
            short = " ".join(label.split(" ")[1:])
            self.assertIn(short, table)
        # The tools-off line is present.
        self.assertIn("GLM tools off", table)
        # Secrets are masked to ✓/✗, never the raw value (defaults unset -> ✗).
        self.assertIn("✗", table)

    async def test_group_modal_prefills_current_values(self):
        panel = await self._panel()
        await self.cache.set_setting(1, 11, "glm_max_output_tokens", "2500")
        panel.settings["glm_max_output_tokens"] = 2500
        modal = _GroupModal(self.cache, 1, 11, "GLM model & output",
                            ("glm_max_output_tokens", "glm_max_thinking_tokens"),
                            panel.settings)
        # The numeric field is pre-filled with the current value.
        self.assertEqual(modal._components["glm_max_output_tokens"].default,
                         "2500")
        # Thinking budget untouched -> pre-filled with its default.
        self.assertEqual(
            modal._components["glm_max_thinking_tokens"].default,
            str(SETTINGS_SPEC["glm_max_thinking_tokens"][0]))

    async def test_group_modal_submit_updates_panel_settings(self):
        # Submitting a group modal must keep the in-memory panel settings in
        # sync so the rebuilt values-table isn't stale.
        panel = await self._panel()
        modal = _GroupModal(self.cache, 1, 11, "GLM pricing ($/M tokens)",
                            ("glm_price_input",), panel.settings, panel=panel)
        modal._components["glm_price_input"]._value = "0.75"
        interaction = mock_interaction()
        await modal.on_submit(interaction)
        self.assertEqual(panel.settings["glm_price_input"], "0.75")
        self.assertEqual(await self.cache.get_setting(1, 11, "glm_price_input"),
                         0.75)

    async def test_group_modal_uses_radio_group_for_enum(self):
        panel = await self._panel()
        modal = _GroupModal(self.cache, 1, 11, "GLM model & output",
                            ("glm_thinking_backend",), panel.settings)
        comp = modal._components["glm_thinking_backend"]
        self.assertIsInstance(comp, discord.ui.RadioGroup)
        # Options are the enum values, current one pre-selected.
        self.assertEqual([o.value for o in comp._underlying.options],
                         ["off", "strata"])


class ToolsModalTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cache = AICache(os.path.join(self.tmp.name, "logs"))

        async def _cleanup():
            await self.cache.close()
            self.tmp.cleanup()

        self.addAsyncCleanup(_cleanup)

    async def _panel(self):
        settings = await self.cache.get_all_settings(1, 11)
        return _PanelView(self.cache, 1, 11, settings)

    async def test_tools_modal_covers_all_tools_plus_master(self):
        panel = await self._panel()
        modal = _ToolsModal(panel)
        # The master enable checkbox is present (owner adjustment #2).
        cbs = [i for i in modal.walk_children()
               if isinstance(i, discord.ui.Checkbox)]
        self.assertEqual([c.custom_id for c in cbs], ["cb::glm_tools_enabled"])
        # The two checkbox groups together cover all 12 GLM tools.
        covered = set()
        for g in modal._groups:
            covered.update(o.value for o in g._underlying.options)
        self.assertEqual(covered, {t["function"]["name"] for t in _GLM_TOOLS})

    async def test_tools_modal_checkbox_groups_have_distinct_custom_ids(self):
        # Both Checkbox Groups need unique custom_ids or discord.py dispatches
        # both submits onto the first group and the second never populates.
        panel = await self._panel()
        modal = _ToolsModal(panel)
        ids = [g.custom_id for g in modal._groups]
        self.assertEqual(len(ids), len(set(ids)))

    async def test_tool_option_descriptions_are_clean_summaries(self):
        panel = await self._panel()
        modal = _ToolsModal(panel)
        for g in modal._groups:
            for opt in g._underlying.options:
                # Human summaries, never mid-word truncations of the schema.
                self.assertEqual(opt.description,
                                 _clip(_TOOL_SUMMARIES[opt.value], 100))
                self.assertLessEqual(len(opt.description), 100)

    async def test_tools_modal_submit_recomputes_disabled(self):
        panel = await self._panel()
        modal = _ToolsModal(panel)
        # Keep every tool enabled except web_search.
        for g in modal._groups:
            g._values = [o.value for o in g._underlying.options
                         if o.value != "web_search"]
        interaction = mock_interaction()
        await modal.on_submit(interaction)
        self.assertEqual(await self.cache.get_setting(1, 11, "glm_tools_disabled"),
                         "web_search")
        text = interaction.response.send_message.await_args.args[0]
        self.assertIn("glm_tools_disabled", text)


class AclModalTests(unittest.IsolatedAsyncioTestCase):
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

    async def test_acl_modal_shows_rule_list_inline(self):
        panel = await self._panel()
        await self.cache.acl_add_rule(1, [self.member.id], "allow", 99)
        rules = await self.cache.acl_list_rules(1)
        modal = _AclModal(panel, True, rules, self.guild)
        # The modal is capped at five components, so the rule list rides on
        # the remove-select option descriptions rather than a Text Display.
        descs = [o.description for o in modal._remove_select._underlying.options]
        self.assertTrue(any("Kpampus" in d for d in descs))

    async def test_acl_modal_add_rule_via_user_select_and_radio(self):
        panel = await self._panel()
        modal = _AclModal(panel, False, [], self.guild)
        modal.enforce._value = False  # unchanged -> no enforcement write
        modal._user_select._values = [self.member]
        modal._action_group._value = "deny"
        interaction = self._interaction()
        await modal.on_submit(interaction)
        rules = await self.cache.acl_list_rules(1)
        self.assertEqual(len(rules), 1)
        self.assertIn(self.member.id, rules[0]["user_ids"])
        self.assertEqual(rules[0]["action"], "deny")
        self.assertIn("Added", interaction.response.send_message.await_args.args[0])

    async def test_acl_modal_wildcard_checkbox_adds_everyone_rule(self):
        # A User Select can't pick @everyone, so the wildcard rule (user 0)
        # comes from its own checkbox.
        panel = await self._panel()
        modal = _AclModal(panel, False, [], self.guild)
        modal.enforce._value = False
        modal._wildcard._value = True
        modal._action_group._value = "allow"
        interaction = self._interaction()
        await modal.on_submit(interaction)
        rules = await self.cache.acl_list_rules(1)
        self.assertEqual(len(rules), 1)
        self.assertTrue(rules[0]["wildcard"])
        self.assertEqual(rules[0]["user_ids"], [])
        self.assertEqual(rules[0]["action"], "allow")

    async def test_acl_modal_enforce_checkbox_flips(self):
        panel = await self._panel()
        modal = _AclModal(panel, False, [], self.guild)
        modal.enforce._value = True  # flip enforcement on
        interaction = self._interaction()
        await modal.on_submit(interaction)
        self.assertTrue(await self.cache.acl_is_enforced(1))
        self.assertIn("ON", interaction.response.send_message.await_args.args[0])

    async def test_acl_modal_remove_rule_by_order(self):
        panel = await self._panel()
        await self.cache.acl_add_rule(1, [self.member.id], "allow", 99)
        rules = await self.cache.acl_list_rules(1)
        modal = _AclModal(panel, False, rules, self.guild)
        modal.enforce._value = False
        modal._remove_select._values = [str(rules[0]["rule_order"])]
        interaction = self._interaction()
        await modal.on_submit(interaction)
        self.assertEqual(await self.cache.acl_list_rules(1), [])
        self.assertIn("Removed", interaction.response.send_message.await_args.args[0])

    async def test_acl_button_label_reflects_live_state(self):
        panel = await self._panel()
        await panel.refresh_acl_button()
        self.assertIn("OFF", panel.acl_button.label)
        self.assertIn("0 rules", panel.acl_button.label)
        await self.cache.acl_set_enforced(1, True)
        await self.cache.acl_add_rule(1, [self.member.id], "allow", 99)
        await panel.refresh_acl_button()
        self.assertIn("ON", panel.acl_button.label)
        self.assertIn("1 rules", panel.acl_button.label)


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
        # Each field is a Label-wrapped Text Input; the Label carries the
        # human-readable name.
        self.assertEqual([item.text for item in modal.children],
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
        modal._components["glm_max_output_tokens"]._value = "2500"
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
        for comp in modal._components.values():
            comp._value = ""
        interaction = mock_interaction()
        await modal.on_submit(interaction)
        self.assertIn("Nothing changed", interaction.response.send_message.await_args.args[0])

    async def test_reset_word_restores_default(self):
        await self.cache.set_setting(1, 11, "glm_max_output_tokens", "2500")
        modal = self._modal(fields=("glm_max_output_tokens",))
        modal._components["glm_max_output_tokens"]._value = "default"
        interaction = mock_interaction()
        await modal.on_submit(interaction)
        self.assertEqual(await self.cache.get_setting(1, 11, "glm_max_output_tokens"),
                          SETTINGS_SPEC["glm_max_output_tokens"][0])

    async def test_invalid_value_reports_error(self):
        modal = self._modal(fields=("glm_max_output_tokens",))
        modal._components["glm_max_output_tokens"]._value = "abc"
        interaction = mock_interaction()
        await modal.on_submit(interaction)
        msg = interaction.response.send_message.await_args.args[0]
        self.assertIn("❌", msg)
        self.assertEqual(await self.cache.get_setting(1, 11, "glm_max_output_tokens"),
                          SETTINGS_SPEC["glm_max_output_tokens"][0])

    async def test_scope_server_wide_when_channel_id_none(self):
        modal = _GroupModal(self.cache, 1, None, "t", ("debug",), {})
        # debug is a boolean -> Checkbox; unchecked means "off".
        self.assertIsInstance(modal._components["debug"], discord.ui.Checkbox)
        modal._components["debug"]._value = False
        interaction = mock_interaction()
        await modal.on_submit(interaction)
        self.assertEqual(await self.cache.get_setting(1, None, "debug"), "off")

    async def test_boolean_settings_render_as_checkboxes(self):
        # Owner adjustments #3/#4: glm_show_reasoning and context are booleans
        # that moved into group modals; they render as Checkboxes, not text.
        modal = _GroupModal(self.cache, 1, 11, "GLM agent loop",
                            ("glm_show_reasoning",), {})
        self.assertIsInstance(modal._components["glm_show_reasoning"],
                              discord.ui.Checkbox)
        modal = _GroupModal(self.cache, 1, 11, "GLM context window",
                            ("context",), {})
        self.assertIsInstance(modal._components["context"], discord.ui.Checkbox)
        # A numeric setting is still a pre-filled Text Input, not a Checkbox.
        modal = _GroupModal(self.cache, 1, 11, "t",
                            ("glm_max_output_tokens",), {})
        self.assertIsInstance(modal._components["glm_max_output_tokens"],
                              discord.ui.TextInput)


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


class UserPanelTests(unittest.IsolatedAsyncioTestCase):
    """The non-admin /aiconfig panel (issue #295): per-user toggles that write
    the user's own overrides and never touch the shared channel setting."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cache = AICache(os.path.join(self.tmp.name, "logs"))

        async def _cleanup():
            await self.cache.close()
            self.tmp.cleanup()

        self.addAsyncCleanup(_cleanup)

    async def _user_panel(self, user_id=42):
        effective = await self.cache.get_effective_settings(1, 11, user_id)
        return _UserPanelView(self.cache, 1, 11, user_id, effective)

    async def test_user_panel_is_components_v2(self):
        panel = await self._user_panel()
        self.assertTrue(panel.has_components_v2())
        # A single container holding the toggles.
        self.assertEqual(len(panel.children), 1)

    async def test_user_toggle_writes_override_not_channel_setting(self):
        panel = await self._user_panel()
        toggle = next(i for i in panel.walk_children()
                      if isinstance(i, _UserToggleButton) and i.key == "context")
        interaction = mock_interaction()
        await toggle.callback(interaction)
        # The user's personal override flipped (context defaults on -> off)...
        self.assertEqual(await self.cache.get_user_setting(1, 42, "context"), "off")
        # ...and the shared channel setting is untouched.
        self.assertEqual(await self.cache.get_setting(1, 11, "context"), "on")
        interaction.response.edit_message.assert_awaited_once()

    async def test_user_toggle_colour_reflects_effective_state(self):
        panel = await self._user_panel()
        toggle = next(i for i in panel.walk_children()
                      if isinstance(i, _UserToggleButton) and i.key == "context")
        # context defaults on -> green; after the flip the override is off -> grey.
        self.assertEqual(toggle.style, discord.ButtonStyle.success)
        await toggle.callback(mock_interaction())
        self.assertEqual(toggle.style, discord.ButtonStyle.secondary)

    async def test_user_reset_clears_overrides(self):
        await self.cache.set_user_setting(1, 42, "context", "off")
        await self.cache.set_user_setting(1, 42, "glm_show_reasoning", "on")
        panel = await self._user_panel()
        reset = next(i for i in panel.walk_children()
                     if isinstance(i, _UserResetButton))
        await reset.callback(mock_interaction())
        self.assertIsNone(await self.cache.get_user_setting(1, 42, "context"))
        self.assertIsNone(
            await self.cache.get_user_setting(1, 42, "glm_show_reasoning"))
        # The panel's colours refresh to the channel defaults: context on
        # (green), show_reasoning off (grey).
        toggles = {t.key: t for t in panel.toggles}
        self.assertEqual(toggles["context"].style, discord.ButtonStyle.success)
        self.assertEqual(toggles["glm_show_reasoning"].style,
                         discord.ButtonStyle.secondary)

    async def test_panel_covers_all_user_overridable_settings(self):
        # The personal panel must expose every setting the cache will accept
        # as a per-user override: the two toggles plus the tools modal (which
        # owns glm_tools_enabled / glm_tools_disabled).
        from modules.ai_cache import USER_OVERRIDABLE_SETTINGS
        toggle_keys = {k for k, _ in _USER_TOGGLES}
        self.assertEqual(toggle_keys | {"glm_tools_enabled",
                                        "glm_tools_disabled"},
                         USER_OVERRIDABLE_SETTINGS)

    async def test_admin_my_settings_button_opens_personal_panel(self):
        # A Bot Admin can flip to their own per-user view to test it (#295).
        settings = await self.cache.get_all_settings(1, 11)
        admin_panel = _PanelView(self.cache, 1, 11, settings)
        my_btn = next(i for i in admin_panel.walk_children()
                      if isinstance(i, _MySettingsButton))
        interaction = mock_interaction()
        interaction.user = SimpleNamespace(id=42)
        await my_btn.callback(interaction)
        view = interaction.response.edit_message.await_args.kwargs["view"]
        self.assertIsInstance(view, _UserPanelView)
        self.assertTrue(view.is_admin)

    async def test_admin_personal_panel_has_back_button(self):
        effective = await self.cache.get_effective_settings(1, 11, 42)
        panel = _UserPanelView(self.cache, 1, 11, 42, effective, is_admin=True)
        back = next(i for i in panel.walk_children()
                    if isinstance(i, _BackToAdminButton))
        interaction = mock_interaction()
        await back.callback(interaction)
        view = interaction.response.edit_message.await_args.kwargs["view"]
        self.assertIsInstance(view, _PanelView)

    async def test_nonadmin_personal_panel_has_no_back_button(self):
        effective = await self.cache.get_effective_settings(1, 11, 42)
        panel = _UserPanelView(self.cache, 1, 11, 42, effective)
        backs = [i for i in panel.walk_children()
                 if isinstance(i, _BackToAdminButton)]
        self.assertEqual(backs, [])

    async def test_user_tools_button_opens_tools_modal(self):
        effective = await self.cache.get_effective_settings(1, 11, 42)
        panel = _UserPanelView(self.cache, 1, 11, 42, effective)
        tools_btn = next(i for i in panel.walk_children()
                         if isinstance(i, _UserToolsButton))
        interaction = mock_interaction()
        await tools_btn.callback(interaction)
        interaction.response.send_modal.assert_awaited_once()
        modal = interaction.response.send_modal.await_args.args[0]
        self.assertIsInstance(modal, _UserToolsModal)

    async def test_user_tools_modal_covers_all_tools_plus_master(self):
        effective = await self.cache.get_effective_settings(1, 11, 42)
        panel = _UserPanelView(self.cache, 1, 11, 42, effective)
        modal = _UserToolsModal(panel)
        cbs = [i for i in modal.walk_children()
               if isinstance(i, discord.ui.Checkbox)]
        self.assertEqual([c.custom_id for c in cbs],
                         ["cb::user_glm_tools_enabled"])
        covered = set()
        for g in modal._groups:
            covered.update(o.value for o in g._underlying.options)
        self.assertEqual(covered, {t["function"]["name"] for t in _GLM_TOOLS})

    async def test_user_tools_modal_submit_writes_user_override_not_channel(self):
        effective = await self.cache.get_effective_settings(1, 11, 42)
        panel = _UserPanelView(self.cache, 1, 11, 42, effective)
        modal = _UserToolsModal(panel)
        # Keep every tool enabled except the two history tools.
        for g in modal._groups:
            g._values = [o.value for o in g._underlying.options
                         if o.value not in ("search_history",
                                            "query_message_log")]
        await modal.on_submit(mock_interaction())
        # The user's personal override now disables the history tools...
        self.assertEqual(
            await self.cache.get_user_setting(1, 42, "glm_tools_disabled"),
            "query_message_log,search_history")
        # ...and the shared channel setting is untouched.
        self.assertEqual(
            await self.cache.get_setting(1, 11, "glm_tools_disabled"), "")


class AiconfigRoutingTests(unittest.IsolatedAsyncioTestCase):
    """/aiconfig routes by role (issue #295): Bot Admin -> the admin panel,
    an ACL'd non-admin -> the personal panel, anyone else -> the lockout."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cog = AIConfig.__new__(AIConfig)
        self.cog.bot = Mock()
        self.cog.ai_cache = AICache(os.path.join(self.tmp.name, "logs"))

        async def _cleanup():
            await self.cog.ai_cache.close()
            self.tmp.cleanup()

        self.addAsyncCleanup(_cleanup)

    def _interaction(self, is_owner=False):
        interaction = mock_interaction()
        interaction.user = SimpleNamespace(id=42, roles=[])
        # The shared mock_interaction leaves response.defer a plain Mock; the
        # command awaits it, so give it an AsyncMock to assert on.
        interaction.response.defer = AsyncMock()
        interaction.response.is_done = Mock(return_value=False)
        self.cog.bot.is_owner = AsyncMock(return_value=is_owner)
        return interaction

    async def test_bot_admin_gets_admin_panel(self):
        interaction = self._interaction(is_owner=True)
        await AIConfig.aiconfig.callback(self.cog, interaction)
        interaction.response.defer.assert_awaited_once()
        sent = interaction.followup.send.await_args.kwargs["view"]
        self.assertIsInstance(sent, _PanelView)

    async def test_acl_nonadmin_gets_user_panel(self):
        self.cog.ai_cache.acl_check = AsyncMock(return_value=True)
        interaction = self._interaction(is_owner=False)
        await AIConfig.aiconfig.callback(self.cog, interaction)
        interaction.response.defer.assert_awaited_once()
        sent = interaction.followup.send.await_args.kwargs["view"]
        self.assertIsInstance(sent, _UserPanelView)

    async def test_no_access_gets_lockout(self):
        self.cog.ai_cache.acl_check = AsyncMock(return_value=False)
        interaction = self._interaction(is_owner=False)
        await AIConfig.aiconfig.callback(self.cog, interaction)
        interaction.response.send_message.assert_awaited_once()
        msg = interaction.response.send_message.await_args.args[0]
        self.assertIn("🔒", msg)
        interaction.followup.send.assert_not_awaited()


class ModelPickerTests(unittest.IsolatedAsyncioTestCase):
    """The /aiconfig model picker: discovery feeds a dropdown of the real
    endpoint models, and each dropdown writes its GLM model setting."""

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

    def test_model_option_desc_joins_metadata(self):
        desc = _model_option_desc({"id": "m", "name": "Model M",
                                   "context_length": 262144,
                                   "availability": "available"})
        self.assertIn("Model M", desc)
        self.assertIn("262,144 ctx", desc)
        self.assertIn("available", desc)
        self.assertLessEqual(len(desc), 100)

    def test_model_option_desc_none_when_bare(self):
        self.assertIsNone(_model_option_desc({"id": "m"}))

    def test_model_option_desc_string_context_fields(self):
        # Gateways may advertise context sizes as JSON strings; formatting
        # must coerce them, not raise ValueError on f"{ctx:,}".
        for field in ("context_length", "max_model_len", "max_prompt_tokens"):
            with self.subTest(field=field):
                desc = _model_option_desc({"id": "m", field: "262144"})
                self.assertIn("262,144 ctx", desc)

    def test_model_option_desc_skips_non_numeric_context(self):
        # A non-numeric value falls through to the next field instead of
        # crashing or rendering garbage.
        desc = _model_option_desc({"id": "m", "context_length": "many",
                                    "max_model_len": 131072})
        self.assertIn("131,072 ctx", desc)
        self.assertIsNone(_model_option_desc({"id": "m",
                                               "context_length": True}))

    def test_model_option_desc_skips_overflow_context(self):
        # JSON 1e999 parses to float("inf"); int(inf) raises OverflowError,
        # which must fall through to the next field, not crash the picker.
        desc = _model_option_desc({"id": "m", "context_length": float("inf"),
                                   "max_model_len": 131072})
        self.assertIn("131,072 ctx", desc)
        self.assertIsNone(_model_option_desc({"id": "m",
                                              "context_length": float("nan")}))

    async def test_discover_glm_models_returns_catalog(self):
        fake = Mock()
        fake.refresh_context_limits = AsyncMock()
        fake.model_catalog = Mock(return_value=[{"id": "m1"}])
        with patch("modules.llm_providers.OpenAIProvider",
                   return_value=fake) as cls:
            models = await _discover_glm_models(None, self.cache, 1, 11)
        self.assertEqual(models, [{"id": "m1"}])
        fake.refresh_context_limits.assert_awaited_once_with(force=True)
        # The configured endpoint is what gets probed.
        self.assertEqual(cls.call_args.kwargs["base_url"],
                         "https://llm.00id.net/v1")

    async def test_discover_glm_models_api_key_is_guild_scoped_only(self):
        # glm_api_key is GLOBAL (writes force channel_id=None), so
        # discovery must not waste a scope-scoped retry for it.
        cache = Mock()
        cache.get_setting = AsyncMock(side_effect=lambda guild, channel, key: {
            "glm_base_url": "https://gw.test/v1",
            "glm_api_key": "k"}.get(key))
        fake = Mock()
        fake.refresh_context_limits = AsyncMock()
        fake.model_catalog = Mock(return_value=[])
        with patch("modules.llm_providers.OpenAIProvider", return_value=fake):
            await _discover_glm_models(None, cache, 1, 11)
        key_calls = [c for c in cache.get_setting.await_args_list
                     if c.args[2] == "glm_api_key"]
        self.assertEqual(len(key_calls), 1)
        self.assertIsNone(key_calls[0].args[1])

    async def test_picker_select_options_mirror_catalog(self):
        panel = await self._panel()
        await self.cache.set_setting(1, 11, "glm_model", "m2")
        panel.settings["glm_model"] = "m2"
        sel = _ModelPickerSelect(panel, [{"id": "m1"}, {"id": "m2"}],
                                 "glm_model", "pick")
        self.assertEqual([o.value for o in sel.options], ["m0", "m1"])
        # The currently-set model is pre-selected in the dropdown.
        self.assertTrue(next(o for o in sel.options if o.value == "m1").default)

    async def test_picker_select_dedupes_duplicate_ids(self):
        # A catalog repeating the current id would otherwise produce two
        # default=True options, which the Discord API rejects with a 400.
        panel = await self._panel()
        panel.settings["glm_model"] = "m2"
        sel = _ModelPickerSelect(
            panel, [{"id": "m1"}, {"id": "m2"}, {"id": "m2"}, {"id": "m1"}],
            "glm_model", "pick")
        self.assertEqual([o.value for o in sel.options], ["m0", "m1"])
        self.assertEqual(len([o for o in sel.options if o.default]), 1)
        self.assertEqual(sel._model_by_token, {"m0": "m1", "m1": "m2"})

    async def test_picker_select_dedupe_over_25_first_occurrence_wins(self):
        # Dedupe runs before the 25-option cap, and the first occurrence's
        # metadata wins: a duplicate must neither eat a slot nor overwrite
        # the entry that made it into the picker.
        panel = await self._panel()
        models = [{"id": "m1", "context_length": 111111},
                  {"id": "m1", "context_length": 222222}]
        models += [{"id": f"m{i}"} for i in range(2, 32)]  # 30 unique ids
        sel = _ModelPickerSelect(panel, models, "glm_model", "pick")
        self.assertEqual(len(sel.options), 25)
        self.assertEqual(sel._model_by_token["m0"], "m1")
        self.assertEqual(sel._model_by_token["m24"], "m25")
        self.assertIn("111,111 ctx", sel.options[0].description)
        self.assertNotIn("222,222", sel.options[0].description)

    async def test_picker_button_string_context_catalog_sends_view(self):
        # A string-typed context field in the catalog must not crash the
        # picker build or hang the deferred interaction.
        panel = await self._panel()
        btn = _ModelPickerButton(panel)
        interaction = mock_interaction()
        interaction.response.defer = AsyncMock()
        with patch("modules.aiconfig._discover_glm_models", AsyncMock(
                return_value=[{"id": "m1", "context_length": "262144"}])):
            await btn.callback(interaction)
        view = interaction.followup.send.await_args.kwargs["view"]
        self.assertIsInstance(view, _ModelPickerView)

    async def test_picker_button_view_build_failure_still_answers(self):
        # If building/sending the picker view raises, the deferred
        # interaction must still be answered — never a hanging spinner.
        panel = await self._panel()
        btn = _ModelPickerButton(panel)
        interaction = mock_interaction()
        interaction.response.defer = AsyncMock()
        with patch("modules.aiconfig._discover_glm_models",
                   AsyncMock(return_value=[{"id": "m1"}])), \
             patch("modules.aiconfig._ModelPickerView",
                   side_effect=RuntimeError("boom")):
            await btn.callback(interaction)
        interaction.response.defer.assert_awaited_once()
        msg = interaction.followup.send.await_args.args[0]
        self.assertIn("couldn't be built", msg)
        self.assertNotIn("view", interaction.followup.send.await_args.kwargs)

    async def test_picker_button_discovery_error_fallback_send_failure(self):
        # Even the discovery-failure fallback answer can raise (expired
        # interaction); the callback must swallow it, not hang or crash.
        panel = await self._panel()
        btn = _ModelPickerButton(panel)
        interaction = mock_interaction()
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock(side_effect=RuntimeError("gone"))
        with patch("modules.aiconfig._discover_glm_models",
                    AsyncMock(side_effect=RuntimeError("boom"))):
            await btn.callback(interaction)  # must not raise
        interaction.followup.send.assert_awaited_once()

    async def test_picker_button_view_build_fallback_send_failure(self):
        # The inner guarded try: the view send raises, then the fallback
        # send raises too — the callback must still complete.
        panel = await self._panel()
        btn = _ModelPickerButton(panel)
        interaction = mock_interaction()
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock(side_effect=RuntimeError("gone"))
        with patch("modules.aiconfig._discover_glm_models",
                    AsyncMock(return_value=[{"id": "m1"}])), \
             patch("modules.aiconfig._ModelPickerView",
                    side_effect=RuntimeError("boom")):
            await btn.callback(interaction)  # must not raise
        # First attempt is the fallback answer (view build failed before
        # any send); it raised, so exactly one attempt was made.
        interaction.followup.send.assert_awaited_once()

    async def test_picker_button_empty_catalog_fallback_send_failure(self):
        panel = await self._panel()
        btn = _ModelPickerButton(panel)
        interaction = mock_interaction()
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock(side_effect=RuntimeError("gone"))
        with patch("modules.aiconfig._discover_glm_models",
                    AsyncMock(return_value=[])):
            await btn.callback(interaction)  # must not raise
        interaction.followup.send.assert_awaited_once()

    async def test_picker_select_writes_setting(self):
        panel = await self._panel()
        sel = _ModelPickerSelect(panel, [{"id": "m1"}, {"id": "m2"}],
                                 "glm_model", "pick")
        sel._values = ["m1"]  # token for "m2"
        interaction = mock_interaction()
        await sel.callback(interaction)
        self.assertEqual(await self.cache.get_setting(1, 11, "glm_model"), "m2")
        self.assertIn("glm_model",
                      interaction.response.send_message.await_args.args[0])

    async def test_picker_button_defers_then_sends_view(self):
        panel = await self._panel()
        btn = _ModelPickerButton(panel)
        interaction = mock_interaction()
        interaction.response.defer = AsyncMock()
        with patch("modules.aiconfig._discover_glm_models",
                   AsyncMock(return_value=[{"id": "m1"}])):
            await btn.callback(interaction)
        interaction.response.defer.assert_awaited_once()
        view = interaction.followup.send.await_args.kwargs["view"]
        self.assertIsInstance(view, _ModelPickerView)

    async def test_picker_button_empty_catalog_falls_back_to_text(self):
        panel = await self._panel()
        btn = _ModelPickerButton(panel)
        interaction = mock_interaction()
        interaction.response.defer = AsyncMock()
        with patch("modules.aiconfig._discover_glm_models",
                   AsyncMock(return_value=[])):
            await btn.callback(interaction)
        interaction.response.defer.assert_awaited_once()
        msg = interaction.followup.send.await_args.args[0]
        self.assertIn("didn't advertise", msg)
        self.assertNotIn("view", interaction.followup.send.await_args.kwargs)

    async def test_picker_button_catalog_without_ids_falls_back_to_text(self):
        # Entries with no usable id can't fill a dropdown; the picker must
        # degrade to the text hint rather than send an empty select.
        panel = await self._panel()
        btn = _ModelPickerButton(panel)
        interaction = mock_interaction()
        interaction.response.defer = AsyncMock()
        with patch("modules.aiconfig._discover_glm_models",
                   AsyncMock(return_value=[{"name": "no id"}])):
            await btn.callback(interaction)
        msg = interaction.followup.send.await_args.args[0]
        self.assertIn("didn't advertise", msg)
        self.assertNotIn("view", interaction.followup.send.await_args.kwargs)

    async def test_picker_button_discovery_error_still_answers(self):
        # The interaction is deferred before discovery, so a discovery
        # crash must still produce a followup — never a hanging spinner.
        panel = await self._panel()
        btn = _ModelPickerButton(panel)
        interaction = mock_interaction()
        interaction.response.defer = AsyncMock()
        with patch("modules.aiconfig._discover_glm_models",
                   AsyncMock(side_effect=RuntimeError("boom"))):
            await btn.callback(interaction)
        interaction.response.defer.assert_awaited_once()
        msg = interaction.followup.send.await_args.args[0]
        self.assertIn("failed", msg)
        self.assertNotIn("view", interaction.followup.send.await_args.kwargs)

    async def test_picker_select_skips_idless_entries_and_caps_at_25(self):
        panel = await self._panel()
        models = [{"id": None}] + [{"id": f"m{i}"} for i in range(30)]
        sel = _ModelPickerSelect(panel, models, "glm_model", "pick")
        values = [o.value for o in sel.options]
        # The idless entry must not eat one of the 25 option slots.
        self.assertEqual(len(values), 25)
        self.assertEqual(values[0], "m0")
        self.assertEqual(values[-1], "m24")

    async def test_picker_select_server_scope_confirms_server(self):
        # In server scope the write goes guild-wide (scope_id is None), so
        # the confirmation must say "server" — not name the channel.
        panel = await self._panel()
        panel.server_scope = True
        sel = _ModelPickerSelect(panel, [{"id": "m1"}], "glm_model", "pick")
        sel._values = ["m0"]
        interaction = mock_interaction()
        await sel.callback(interaction)
        self.assertEqual(
            await self.cache.get_setting(1, None, "glm_model"), "m1")
        msg = interaction.response.send_message.await_args.args[0]
        self.assertIn("server", msg)
        self.assertNotIn("<#11>", msg)

    async def test_picker_select_long_id_uses_short_token(self):
        # A model id over Discord's 100-char option-value limit must not
        # break the picker: the option carries a short token, and the
        # callback writes the full id.
        long_id = "model-" + "x" * 150
        panel = await self._panel()
        sel = _ModelPickerSelect(panel, [{"id": long_id}], "glm_model", "pick")
        self.assertLessEqual(len(sel.options[0].value), 100)
        self.assertLessEqual(len(sel.options[0].label), 100)
        self.assertNotEqual(sel.options[0].value, long_id)
        sel._values = [sel.options[0].value]
        interaction = mock_interaction()
        await sel.callback(interaction)
        self.assertEqual(await self.cache.get_setting(1, 11, "glm_model"),
                         long_id)

    async def test_picker_select_unknown_token_writes_nothing(self):
        panel = await self._panel()
        sel = _ModelPickerSelect(panel, [{"id": "m1"}], "glm_model", "pick")
        await self.cache.set_setting(1, 11, "glm_model", "sentinel")
        sel._values = ["bogus"]
        interaction = mock_interaction()
        await sel.callback(interaction)
        self.assertEqual(await self.cache.get_setting(1, 11, "glm_model"), "sentinel")
        self.assertIn("no longer valid",
                      interaction.response.send_message.await_args.args[0])

    async def test_picker_button_discovers_from_scope(self):
        # Server scope must discover from the server default (scope_id
        # None), not from a channel override.
        panel = await self._panel()
        panel.server_scope = True
        btn = _ModelPickerButton(panel)
        interaction = mock_interaction()
        interaction.response.defer = AsyncMock()
        with patch("modules.aiconfig._discover_glm_models",
                   AsyncMock(return_value=[{"id": "m1"}])) as discover:
            await btn.callback(interaction)
        self.assertIsNone(discover.await_args.args[3])

    async def test_panel_refresh_invalidates_open_picker(self):
        # A rebuilt panel may have a different scope; an open picker bound
        # to the old panel must be disabled rather than write stale scope.
        panel = await self._panel()
        panel.message = Mock()
        panel.message.edit = AsyncMock()
        view = _ModelPickerView(panel, [{"id": "m1"}])
        panel._picker_views.append(view)
        await _refresh_panel_message(panel)
        panel.message.edit.assert_awaited_once()
        selects = [i for i in view.walk_children()
                   if isinstance(i, _ModelPickerSelect)]
        self.assertEqual(len(selects), 2)
        self.assertTrue(all(s.disabled for s in selects))

    async def test_invalidation_resends_picker_message_disabled(self):
        # Disabling selects locally is invisible until the ephemeral
        # picker message is re-sent; invalidation must edit it.
        panel = await self._panel()
        panel.message = Mock()
        panel.message.edit = AsyncMock()
        view = _ModelPickerView(panel, [{"id": "m1"}])
        view.message = Mock()
        view.message.edit = AsyncMock()
        panel._picker_views.append(view)
        await _refresh_panel_message(panel)
        view.message.edit.assert_awaited_once_with(view=view)

    async def test_invalidation_survives_picker_message_edit_failure(self):
        # Re-sending the disabled picker is best-effort: a failed edit
        # must not abort the panel rebuild or leave selects enabled.
        panel = await self._panel()
        panel.message = Mock()
        panel.message.edit = AsyncMock()
        view = _ModelPickerView(panel, [{"id": "m1"}])
        view.message = Mock()
        view.message.edit = AsyncMock(side_effect=RuntimeError("edit failed"))
        panel._picker_views.append(view)
        await _refresh_panel_message(panel)
        panel.message.edit.assert_awaited_once()
        selects = [i for i in view.walk_children()
                   if isinstance(i, _ModelPickerSelect)]
        self.assertTrue(all(s.disabled for s in selects))

    async def test_invalidation_disables_all_before_first_picker_edit(self):
        # With two open pickers, awaiting the first message edit must not
        # leave the second picker dispatchable: every view is disabled
        # and unregistered before any edit is awaited.
        panel = await self._panel()
        panel.message = Mock()
        panel.message.edit = AsyncMock()
        first = _ModelPickerView(panel, [{"id": "m1"}])
        second = _ModelPickerView(panel, [{"id": "m1"}])
        snapshots = []

        async def first_edit(*args, **kwargs):
            snapshots.append({
                "second_disabled": all(
                    s.disabled for s in second.walk_children()
                    if isinstance(s, _ModelPickerSelect)),
                "panel_views": list(panel._picker_views),
            })

        first.message = Mock()
        first.message.edit = AsyncMock(side_effect=first_edit)
        second.message = Mock()
        second.message.edit = AsyncMock()
        panel._picker_views.extend([first, second])
        await _refresh_panel_message(panel)
        self.assertEqual(len(snapshots), 1)
        self.assertTrue(snapshots[0]["second_disabled"])
        self.assertEqual(snapshots[0]["panel_views"], [])
        first.message.edit.assert_awaited_once()
        second.message.edit.assert_awaited_once()

    async def test_refresh_registers_survivor_before_publishing(self):
        # At the moment the fresh panel is published, the surviving
        # picker must already be registered on it and bound to it, and
        # stale pickers must already be disabled.
        panel = await self._panel()
        panel.message = Mock()
        survivor = _ModelPickerView(panel, [{"id": "m1"}])
        stale = _ModelPickerView(panel, [{"id": "m1"}])
        stale.message = Mock()
        stale.message.edit = AsyncMock()
        panel._picker_views.extend([survivor, stale])
        published = []

        async def publish(*args, **kwargs):
            fresh = kwargs["view"]
            published.append({
                "survivor_registered": survivor in fresh._picker_views,
                "survivor_bound": all(
                    s.panel is fresh for s in survivor.walk_children()
                    if isinstance(s, _ModelPickerSelect)),
                "stale_disabled": all(
                    s.disabled for s in stale.walk_children()
                    if isinstance(s, _ModelPickerSelect)),
            })

        panel.message.edit = AsyncMock(side_effect=publish)
        await _refresh_panel_message(panel, exclude_view=survivor)
        self.assertEqual(len(published), 1)
        self.assertTrue(published[0]["survivor_registered"])
        self.assertTrue(published[0]["survivor_bound"])
        self.assertTrue(published[0]["stale_disabled"])
        stale.message.edit.assert_awaited_once()

    async def test_refresh_publish_failure_rehomes_survivor_back(self):
        # If publishing the fresh panel fails, the old panel is still on
        # display, so the survivor must go back to it (not stay bound to
        # an unpublished panel), while stale pickers stay disabled.
        panel = await self._panel()
        survivor = _ModelPickerView(panel, [{"id": "m1"}])
        stale = _ModelPickerView(panel, [{"id": "m1"}])
        panel._picker_views.extend([survivor, stale])
        seen_fresh = []

        async def failing_publish(*args, **kwargs):
            seen_fresh.append(kwargs["view"])
            raise RuntimeError("publish failed")

        panel.message = Mock()
        panel.message.edit = AsyncMock(side_effect=failing_publish)
        with self.assertRaises(RuntimeError):
            await _refresh_panel_message(panel, exclude_view=survivor)
        self.assertIn(survivor, panel._picker_views)
        self.assertNotIn(survivor, seen_fresh[0]._picker_views)
        self.assertTrue(all(
            s.panel is panel for s in survivor.walk_children()
            if isinstance(s, _ModelPickerSelect)))
        self.assertTrue(all(
            s.disabled for s in stale.walk_children()
            if isinstance(s, _ModelPickerSelect)))

    async def test_scope_flip_defers_before_picker_edits(self):
        # The scope interaction must be acknowledged before any picker
        # message edit is awaited, and the original message edited only
        # after invalidation.
        panel = await self._panel()
        view = _ModelPickerView(panel, [{"id": "m1"}])
        view.message = Mock()
        order = []
        view.message.edit = AsyncMock(
            side_effect=lambda *a, **k: order.append("picker_edit"))
        panel._picker_views.append(view)
        scope_btn = next(i for i in panel.walk_children()
                         if isinstance(i, _ScopeButton))
        interaction = mock_interaction()
        interaction.response.defer = AsyncMock(
            side_effect=lambda *a, **k: order.append("defer"))
        interaction.edit_original_response = AsyncMock(
            side_effect=lambda *a, **k: order.append("original_edit"))
        await scope_btn.callback(interaction)
        self.assertEqual(order, ["defer", "picker_edit", "original_edit"])
        interaction.response.edit_message.assert_not_awaited()
        self.assertTrue(panel.server_scope)
        self.assertTrue(all(
            s.disabled for s in view.walk_children()
            if isinstance(s, _ModelPickerSelect)))

    async def test_scope_flip_invalidates_open_picker(self):
        # A picker discovered against the channel endpoint must not write
        # after the panel flips to server-wide scope.
        panel = await self._panel()
        view = _ModelPickerView(panel, [{"id": "m1"}])
        panel._picker_views.append(view)
        scope_btn = next(i for i in panel.walk_children()
                         if isinstance(i, _ScopeButton))
        interaction = mock_interaction()
        interaction.response.defer = AsyncMock()
        interaction.edit_original_response = AsyncMock()
        await scope_btn.callback(interaction)
        self.assertIsNone(panel.scope_id)
        selects = [i for i in view.walk_children()
                   if isinstance(i, _ModelPickerSelect)]
        self.assertTrue(all(s.disabled for s in selects))
        interaction.response.defer.assert_awaited_once()
        interaction.edit_original_response.assert_awaited_once_with(
            view=panel)

    async def test_scope_flip_attempts_picker_message_edit(self):
        # The scope-flip invalidation path must actually attempt the
        # picker-message edit, not just disable selects locally.
        panel = await self._panel()
        view = _ModelPickerView(panel, [{"id": "m1"}])
        view.message = Mock()
        view.message.edit = AsyncMock()
        panel._picker_views.append(view)
        scope_btn = next(i for i in panel.walk_children()
                         if isinstance(i, _ScopeButton))
        interaction = mock_interaction()
        interaction.response.defer = AsyncMock()
        interaction.edit_original_response = AsyncMock()
        await scope_btn.callback(interaction)
        interaction.response.defer.assert_awaited_once()
        view.message.edit.assert_awaited_once_with(view=view)

    async def test_picker_pick_keeps_sibling_select_enabled(self):
        # Picking one model refreshes the panel, but the sibling dropdown
        # in the same picker is still bound to the same panel and scope.
        panel = await self._panel()
        panel.message = Mock()
        panel.message.edit = AsyncMock()
        view = _ModelPickerView(panel, [{"id": "m1"}, {"id": "m2"}])
        panel._picker_views.append(view)
        selects = [i for i in view.walk_children()
                   if isinstance(i, _ModelPickerSelect)]
        self.assertEqual(len(selects), 2)
        selects[0]._values = ["m0"]
        interaction = mock_interaction()
        await selects[0].callback(interaction)
        self.assertEqual(await self.cache.get_setting(1, 11, "glm_model"), "m1")
        self.assertFalse(selects[1].disabled)
        # The surviving picker is re-homed onto the fresh panel now on
        # display, so a later scope flip on that panel can invalidate it.
        fresh = panel.message.edit.await_args.kwargs["view"]
        self.assertIn(view, fresh._picker_views)
        self.assertNotIn(view, panel._picker_views)
        self.assertTrue(all(s.panel is fresh for s in selects))

    async def test_rehome_picker_view_transfers_ownership(self):
        # Re-homing must remove the view from the old panel's list, not
        # just add it to the new one — otherwise both panels own it and a
        # later invalidation via the old panel double-handles it.
        panel = await self._panel()
        fresh = _fresh_panel(panel)
        view = _ModelPickerView(panel, [{"id": "m1"}])
        panel._picker_views.append(view)
        _rehome_picker_view(view, panel, fresh)
        self.assertNotIn(view, panel._picker_views)
        self.assertIn(view, fresh._picker_views)
        selects = [i for i in view.walk_children()
                   if isinstance(i, _ModelPickerSelect)]
        self.assertTrue(all(s.panel is fresh for s in selects))
        # Re-homing again must not duplicate the view on the new panel.
        _rehome_picker_view(view, panel, fresh)
        self.assertEqual(fresh._picker_views.count(view), 1)

    async def test_rehomed_picker_invalidated_by_scope_flip(self):
        # End-to-end stale-scope guard: after a pick re-homes the picker
        # to the fresh panel, flipping scope on the fresh panel disables
        # both of its dropdowns.
        panel = await self._panel()
        panel.message = Mock()
        panel.message.edit = AsyncMock()
        view = _ModelPickerView(panel, [{"id": "m1"}, {"id": "m2"}])
        panel._picker_views.append(view)
        selects = [i for i in view.walk_children()
                   if isinstance(i, _ModelPickerSelect)]
        selects[0]._values = ["m0"]
        await selects[0].callback(mock_interaction())
        fresh = panel.message.edit.await_args.kwargs["view"]
        scope_btn = next(i for i in fresh.walk_children()
                         if isinstance(i, _ScopeButton))
        interaction = mock_interaction()
        interaction.response.defer = AsyncMock()
        interaction.edit_original_response = AsyncMock()
        await scope_btn.callback(interaction)
        interaction.response.defer.assert_awaited_once()
        self.assertIsNone(fresh.scope_id)
        self.assertTrue(all(s.disabled for s in selects))

    async def test_picker_confirmation_disables_mentions(self):
        # The confirmation echoes an endpoint-supplied model id; it must
        # never be able to ping @everyone or a user/role.
        panel = await self._panel()
        sel = _ModelPickerSelect(panel, [{"id": "@everyone"}], "glm_model",
                                 "pick")
        sel._values = ["m0"]
        interaction = mock_interaction()
        await sel.callback(interaction)
        mentions = interaction.response.send_message.await_args.kwargs[
            "allowed_mentions"]
        self.assertFalse(mentions.everyone)
        self.assertFalse(mentions.users)
        self.assertFalse(mentions.roles)

    async def test_bot_survives_panel_rebuild_paths(self):
        # The picker needs the bot on every rebuilt panel: _fresh_panel and
        # the admin-panel round trip (admin -> my settings -> back) must all
        # carry it through, or discovery silently loses its bot.
        sentinel = object()
        panel = await self._panel(bot=sentinel)
        self.assertIs(_fresh_panel(panel).bot, sentinel)

        interaction = mock_interaction()
        interaction.user.id = 99
        my_settings = next(i for i in panel.walk_children()
                           if isinstance(i, _MySettingsButton))
        await my_settings.callback(interaction)
        user_panel = interaction.response.edit_message.await_args.kwargs["view"]
        self.assertIsInstance(user_panel, _UserPanelView)
        self.assertIs(user_panel.bot, sentinel)

        back_interaction = mock_interaction()
        back = next(i for i in user_panel.walk_children()
                    if isinstance(i, _BackToAdminButton))
        await back.callback(back_interaction)
        admin_panel = back_interaction.response.edit_message.await_args.kwargs["view"]
        self.assertIsInstance(admin_panel, _PanelView)
        self.assertIs(admin_panel.bot, sentinel)


if __name__ == "__main__":
    unittest.main()