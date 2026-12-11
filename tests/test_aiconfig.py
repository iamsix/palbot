"""AI config panel + slash commands: python -m unittest discover -s tests -p test_aiconfig.py."""

import os
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

import discord
from discord.ext import commands

from modules.ai_cache import AICache, SETTINGS_SPEC
from modules.aiconfig import (AIConfig, _PanelView, _PricingModal, _SettingModal,
                              _fmt_current, _glm_settings_autocomplete,
                              _settings_autocomplete)


def mock_interaction(guild_id=1, channel_id=11):
    interaction = Mock()
    interaction.guild.id = guild_id
    interaction.channel.id = channel_id
    interaction.response.send_message = AsyncMock()
    interaction.response.edit_message = AsyncMock()
    interaction.response.send_modal = AsyncMock()
    return interaction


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

    def test_fmt_current_unset_string(self):
        self.assertEqual(_fmt_current("glm_system_prompt", ""), "(unset)")

    def test_fmt_current_truncates_long_values(self):
        out = _fmt_current("glm_system_prompt", "x" * 200)
        self.assertLessEqual(len(out), 61)
        self.assertTrue(out.endswith("..."))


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
        self.assertEqual(len(buttons), 5)  # scope, pricing, 3 toggles
        self.assertEqual(len(selects), 2)
        glm_select = next(s for s in selects if "GLM" in s.placeholder)
        self.assertTrue(all(o.value.startswith("glm_") for o in glm_select.options))
        self.assertEqual(panel.scope_id, 11)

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
        await self.cache.close()

    async def test_toggle_button_flips_setting(self):
        panel = await self._panel()
        await self.cache.set_setting(1, 11, "debug", "off")
        panel.settings["debug"] = "off"
        toggle = next(i for i in panel.children
                      if isinstance(i, discord.ui.Button) and "Debug" in i.label)
        interaction = mock_interaction()
        await toggle.callback(interaction)
        self.assertEqual(await self.cache.get_setting(1, 11, "debug"), "on")
        self.assertIn("🟢", toggle.label)
        interaction.response.edit_message.assert_awaited_once()
        await self.cache.close()

    async def test_pricing_button_opens_modal(self):
        panel = await self._panel()
        btn = next(i for i in panel.children
                   if isinstance(i, discord.ui.Button) and "pricing" in i.label)
        interaction = mock_interaction()
        await btn.callback(interaction)
        interaction.response.send_modal.assert_awaited_once()
        modal = interaction.response.send_modal.await_args.args[0]
        self.assertIsInstance(modal, _PricingModal)
        await self.cache.close()

    async def test_setting_select_opens_modal(self):
        panel = await self._panel()
        select = next(i for i in panel.children if isinstance(i, discord.ui.Select))
        interaction = mock_interaction()
        with patch.object(type(select), "values", ["glm_max_output_tokens"]):
            await select.callback(interaction)
        interaction.response.send_modal.assert_awaited_once()
        modal = interaction.response.send_modal.await_args.args[0]
        self.assertIsInstance(modal, _SettingModal)
        self.assertEqual(modal.key, "glm_max_output_tokens")
        await self.cache.close()


class ModalTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cache = AICache(os.path.join(self.tmp.name, "logs"))

        async def _cleanup():
            await self.cache.close()
            self.tmp.cleanup()

        self.addAsyncCleanup(_cleanup)

    async def test_setting_modal_saves_value(self):
        modal = _SettingModal(self.cache, 1, 11, "glm_max_output_tokens")
        modal.children[0]._value = "2500"
        interaction = mock_interaction()
        await modal.callback(interaction)
        self.assertEqual(await self.cache.get_setting(1, 11, "glm_max_output_tokens"), 2500)
        msg = interaction.response.send_message.await_args.args[0]
        self.assertIn("✅", msg)
        await self.cache.close()

    async def test_setting_modal_empty_resets_to_default(self):
        await self.cache.set_setting(1, 11, "glm_max_output_tokens", "2500")
        modal = _SettingModal(self.cache, 1, 11, "glm_max_output_tokens")
        modal.children[0]._value = ""
        interaction = mock_interaction()
        await modal.callback(interaction)
        self.assertEqual(await self.cache.get_setting(1, 11, "glm_max_output_tokens"),
                         SETTINGS_SPEC["glm_max_output_tokens"][0])
        await self.cache.close()

    async def test_setting_modal_invalid_reports_error(self):
        modal = _SettingModal(self.cache, 1, 11, "glm_max_output_tokens")
        modal.children[0]._value = "abc"
        interaction = mock_interaction()
        await modal.callback(interaction)
        msg = interaction.response.send_message.await_args.args[0]
        self.assertTrue(msg.startswith("❌"))
        self.assertEqual(await self.cache.get_setting(1, 11, "glm_max_output_tokens"),
                         SETTINGS_SPEC["glm_max_output_tokens"][0])
        await self.cache.close()

    async def test_pricing_modal_only_touches_filled_fields(self):
        await self.cache.set_setting(1, None, "glm_price_output", "3.0")
        modal = _PricingModal(self.cache, 1, 11, {"glm_price_input": 0.5,
                                                  "glm_price_output": 3.0,
                                                  "glm_price_cache": 0.0})
        modal.children[0]._value = "0.0035"
        modal.children[1]._value = ""
        modal.children[2]._value = " 0 "
        interaction = mock_interaction()
        await modal.callback(interaction)
        self.assertEqual(await self.cache.get_setting(1, 11, "glm_price_input"), 0.0035)
        self.assertEqual(await self.cache.get_setting(1, 11, "glm_price_output"), 3.0)
        self.assertEqual(await self.cache.get_setting(1, 11, "glm_price_cache"), 0.0)
        msg = interaction.response.send_message.await_args.args[0]
        self.assertIn("glm_price_input", msg)
        self.assertNotIn("glm_price_output", msg)
        await self.cache.close()

    async def test_pricing_modal_all_blank_is_noop(self):
        modal = _PricingModal(self.cache, 1, 11, {})
        for item in modal.children:
            item._value = ""
        interaction = mock_interaction()
        await modal.callback(interaction)
        self.assertIn("Nothing changed", interaction.response.send_message.await_args.args[0])
        await self.cache.close()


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
        msg = interaction.response.send_message.await_args.args[0]
        self.assertIn("AI Settings", msg)
        self.assertIn("glm_model", msg)
        await self.cog.ai_cache.close()

    async def test_set_setting(self):
        interaction = mock_interaction()
        await self.cog._run_config(interaction, "glm_price_input", "0.0035", "GLM Settings",
                                   prefix="glm_")
        self.assertEqual(await self.cog.ai_cache.get_setting(1, 11, "glm_price_input"), 0.0035)
        await self.cog.ai_cache.close()

    async def test_wrong_prefix_rejected(self):
        interaction = mock_interaction()
        await self.cog._run_config(interaction, "answer_model", "x", "GLM Settings",
                                   prefix="glm_")
        msg = interaction.response.send_message.await_args.args[0]
        self.assertTrue(msg.startswith("❌"))
        await self.cog.ai_cache.close()

    async def test_missing_value_shows_usage(self):
        interaction = mock_interaction()
        await self.cog._run_config(interaction, "glm_model", None, "GLM Settings",
                                   prefix="glm_")
        msg = interaction.response.send_message.await_args.args[0]
        self.assertIn("Usage:", msg)
        await self.cog.ai_cache.close()


if __name__ == "__main__":
    unittest.main()