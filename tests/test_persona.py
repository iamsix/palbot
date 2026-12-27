"""Persona management panel (/personas): python -m unittest discover -s tests -p test_persona.py."""

import unittest
from unittest.mock import AsyncMock, Mock

import discord
from discord.ext import commands

from modules.persona import (
    Persona,
    _PersonaCreateModal,
    _PersonaManageModal,
    _PersonaPanelView,
    _PersonaSelect,
)


def mock_interaction():
    interaction = Mock()
    interaction.response.send_message = AsyncMock()
    interaction.response.edit_message = AsyncMock()
    interaction.response.send_modal = AsyncMock()
    interaction.followup.send = AsyncMock()
    return interaction


def _persona(name="test", tokens=50000, provider="copilot"):
    return {
        "persona_name": name,
        "user_id": 42,
        "display": "Test User",
        "sample_tokens": tokens,
        "provider": provider,
        "created_by": 42,
    }


def _cog(persona=None):
    """A stand-in cog: the panel only needs _get_persona for the select path."""
    cog = Mock()
    cog._get_persona = AsyncMock(return_value=persona)
    return cog


class RegistrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_cog_registers_personas_slash_command(self):
        bot = commands.Bot(command_prefix="!", intents=discord.Intents.none())
        cog = Persona(bot)
        try:
            await bot.add_cog(cog)
            names = {c.name for c in bot.tree.get_commands()}
            self.assertIn("personas", names)
        finally:
            # cog_load opens an aiosqlite connection via AICache; its worker
            # thread is non-daemon, so without closing it the test process
            # would never exit. bot.close() only closes the HTTP session.
            await cog.ai_cache.close()
            await bot.close()


class PersonaPanelViewTests(unittest.TestCase):
    def test_panel_is_components_v2_with_three_containers(self):
        view = _PersonaPanelView(_cog(), 1, [])
        self.assertTrue(view.has_components_v2())
        # Identity (create), Data (roster), Edit (select) containers.
        self.assertEqual(len(view.children), 3)

    def test_create_button_opens_create_modal(self):
        import asyncio
        view = _PersonaPanelView(_cog(), 1, [])
        button = next(i for i in view.walk_children()
                      if isinstance(i, discord.ui.Button))
        interaction = mock_interaction()
        asyncio.run(button.callback(interaction))
        interaction.response.send_modal.assert_awaited_once()
        modal = interaction.response.send_modal.await_args.args[0]
        self.assertIsInstance(modal, _PersonaCreateModal)

    def test_select_opens_manage_modal_for_chosen_persona(self):
        import asyncio
        persona = _persona()
        view = _PersonaPanelView(_cog(persona), 1, [persona])
        select = next(i for i in view.walk_children()
                      if isinstance(i, _PersonaSelect))
        select._values = ["test"]
        interaction = mock_interaction()
        asyncio.run(select.callback(interaction))
        interaction.response.send_modal.assert_awaited_once()
        modal = interaction.response.send_modal.await_args.args[0]
        self.assertIsInstance(modal, _PersonaManageModal)
        self.assertEqual(modal.persona["persona_name"], "test")

    def test_select_disabled_when_no_personas(self):
        view = _PersonaPanelView(_cog(), 1, [])
        select = next(i for i in view.walk_children()
                      if isinstance(i, _PersonaSelect))
        self.assertTrue(select.disabled)


class PersonaModalTests(unittest.TestCase):
    def test_create_modal_has_four_labelled_fields(self):
        modal = _PersonaCreateModal(_cog(), 1)
        self.assertEqual([item.text for item in modal.children],
                         ["Persona name", "Target user",
                          "Voice sample tokens", "LLM provider"])

    def test_manage_modal_prefills_tokens_and_provider(self):
        modal = _PersonaManageModal(_cog(), 1, _persona(tokens=25000, provider="glm"))
        self.assertEqual([item.text for item in modal.children],
                         ["Voice sample tokens", "LLM provider", "Action"])
        # Tokens field is pre-filled with the persona's current budget.
        self.assertEqual(modal.tokens.default, "25000")
        # The persona's provider is the pre-selected radio option.
        selected = {o.value for o in modal.provider._underlying.options if o.default}
        self.assertEqual(selected, {"glm"})

    def test_manage_modal_dispatches_via_on_submit(self):
        # discord.py's Modal only calls on_submit; a `callback` hook would be
        # dead code and the submit interaction would time out.
        self.assertIn("on_submit", _PersonaManageModal.__dict__)
        self.assertNotIn("callback", _PersonaManageModal.__dict__)
        self.assertIn("on_submit", _PersonaCreateModal.__dict__)


if __name__ == "__main__":
    unittest.main()
