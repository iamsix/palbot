"""Persona management panel (/personas): python -m unittest discover -s tests -p test_persona.py."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
from discord.ext import commands

from modules.persona import (
    Persona,
    _PersonaCreateModal,
    _PersonaManageModal,
    _PersonaPanelView,
    _PersonaSelect,
    _refresh_persona_panel,
)


def mock_interaction():
    interaction = Mock()
    interaction.response.send_message = AsyncMock()
    interaction.response.edit_message = AsyncMock()
    interaction.response.send_modal = AsyncMock()
    interaction.response.is_done = Mock(return_value=False)
    interaction.followup.send = AsyncMock()
    return interaction


def _persona(name="test", tokens=50000, provider="copilot"):
    # Mirrors the dict shape _get_persona / _get_personas actually return
    # (the key is "name", not "persona_name").
    return {
        "name": name,
        "user_id": 42,
        "sample_tokens": tokens,
        "provider": provider,
        "created_by": 42,
        "created_at": 1000.0,
    }


def _guild():
    member = SimpleNamespace(display_name="Test User")
    return SimpleNamespace(id=1, get_member=lambda uid: member if uid == 42 else None)


def _cog(persona=None):
    cog = Mock()
    cog._get_persona = AsyncMock(return_value=persona)
    cog._get_personas = AsyncMock(return_value=[persona] if persona else [])
    cog._create_persona = AsyncMock()
    cog._delete_persona = AsyncMock()
    # These two are synchronous on the cog, so they are plain Mocks.
    cog._register_persona_command = Mock()
    cog._unregister_persona_command = Mock()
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
        view = _PersonaPanelView(_cog(), _guild(), [])
        self.assertTrue(view.has_components_v2())
        # Identity (create), Data (roster), Edit (select) containers.
        self.assertEqual(len(view.children), 3)

    def test_panel_resolves_display_names_from_the_guild(self):
        view = _PersonaPanelView(_cog(), _guild(), [_persona()])
        self.assertEqual(view.personas[0]["display"], "Test User")

    def test_interactive_components_ride_inside_action_rows(self):
        # Components V2 containers reject bare buttons/selects; Discord only
        # accepts them wrapped in an ActionRow. Guard the payload shape so the
        # panel is not rejected at send time.
        view = _PersonaPanelView(_cog(_persona()), _guild(), [_persona()])
        for container in view.children:
            for child in container.children:
                self.assertNotIsInstance(child, (discord.ui.Button, discord.ui.Select))
        self.assertTrue(any(isinstance(i, discord.ui.ActionRow)
                            for i in view.walk_children()))
        self.assertTrue(any(isinstance(i, discord.ui.Button)
                            for i in view.walk_children()))
        self.assertTrue(any(isinstance(i, _PersonaSelect)
                            for i in view.walk_children()))

    def test_overflow_note_and_select_cap_past_25_personas(self):
        # Discord string selects cap at 25 options; the panel must not build an
        # oversized payload, and must tell the admin how to reach the rest.
        personas = [_persona(name=f"p{i}") for i in range(26)]
        view = _PersonaPanelView(_cog(), _guild(), personas)
        select = next(i for i in view.walk_children()
                      if isinstance(i, _PersonaSelect))
        self.assertEqual(len(select._underlying.options), 25)
        contents = [i.content for i in view.walk_children()
                    if isinstance(i, discord.ui.TextDisplay)]
        self.assertTrue(any("first 25" in c for c in contents))

    def test_create_button_opens_create_modal(self):
        import asyncio
        view = _PersonaPanelView(_cog(), _guild(), [])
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
        view = _PersonaPanelView(_cog(persona), _guild(), [persona])
        select = next(i for i in view.walk_children()
                      if isinstance(i, _PersonaSelect))
        select._values = ["test"]
        interaction = mock_interaction()
        asyncio.run(select.callback(interaction))
        interaction.response.send_modal.assert_awaited_once()
        modal = interaction.response.send_modal.await_args.args[0]
        self.assertIsInstance(modal, _PersonaManageModal)
        self.assertEqual(modal.persona["name"], "test")

    def test_select_disabled_when_no_personas(self):
        view = _PersonaPanelView(_cog(), _guild(), [])
        select = next(i for i in view.walk_children()
                      if isinstance(i, _PersonaSelect))
        self.assertTrue(select.disabled)


class PersonaModalSubmitTests(unittest.IsolatedAsyncioTestCase):
    """Exercise on_submit, the path the review found the contract bugs on."""

    def _panel(self, cog):
        return SimpleNamespace(cog=cog, guild_id=1, message=None)

    async def test_create_modal_lowercases_name_and_registers_command(self):
        cog = _cog()
        modal = _PersonaCreateModal(self._panel(cog))
        modal.name_field._value = "  Ryan  "
        modal.target._values = [SimpleNamespace(id=42)]
        modal.tokens._value = "50000"
        modal.provider._value = "copilot"
        interaction = mock_interaction()
        await modal.on_submit(interaction)
        # Name is stripped + lowercased to match the DB row and the command.
        args = cog._create_persona.await_args.args
        self.assertEqual(args[1], "ryan")
        # The command is registered synchronously with (guild_id, name).
        cog._register_persona_command.assert_called_once_with(1, "ryan")
        self.assertIn("created", interaction.response.send_message.await_args.args[0])

    async def test_create_modal_clamps_token_budget(self):
        cog = _cog()
        modal = _PersonaCreateModal(self._panel(cog))
        modal.name_field._value = "test"
        modal.target._values = [SimpleNamespace(id=42)]
        modal.tokens._value = "9999999"  # over the ceiling
        modal.provider._value = "glm"
        await modal.on_submit(mock_interaction())
        args = cog._create_persona.await_args.args
        self.assertEqual(args[4], 200000)  # token budget clamped to the max
        self.assertEqual(args[5], "glm")

    async def test_create_modal_rejects_invalid_name(self):
        cog = _cog()
        modal = _PersonaCreateModal(self._panel(cog))
        modal.name_field._value = "Two Words!"  # space + punctuation
        modal.target._values = [SimpleNamespace(id=42)]
        interaction = mock_interaction()
        await modal.on_submit(interaction)
        cog._create_persona.assert_not_awaited()
        self.assertIn("lowercase alphanumeric",
                      interaction.response.send_message.await_args.args[0])

    async def test_create_modal_rejects_reserved_name(self):
        cog = _cog()
        modal = _PersonaCreateModal(self._panel(cog))
        modal.name_field._value = "ai"  # reserved
        modal.target._values = [SimpleNamespace(id=42)]
        interaction = mock_interaction()
        await modal.on_submit(interaction)
        cog._create_persona.assert_not_awaited()
        self.assertIn("reserved", interaction.response.send_message.await_args.args[0])

    async def test_manage_modal_delete_unregisters_command(self):
        cog = _cog()
        modal = _PersonaManageModal(self._panel(cog), _persona(name="test"))
        modal.action._value = "delete"
        interaction = mock_interaction()
        await modal.on_submit(interaction)
        cog._delete_persona.assert_awaited_once_with(1, "test")
        cog._unregister_persona_command.assert_called_once_with(1, "test")
        self.assertIn("deleted", interaction.response.send_message.await_args.args[0])

    async def test_manage_modal_save_preserves_created_at(self):
        cog = _cog()
        persona = _persona(name="test", tokens=10000)
        modal = _PersonaManageModal(self._panel(cog), persona)
        modal.action._value = "save"
        modal.tokens._value = "25000"
        modal.provider._value = "glm"
        await modal.on_submit(mock_interaction())
        kwargs = cog._create_persona.await_args.kwargs
        self.assertEqual(kwargs["created_at"], persona["created_at"])
        args = cog._create_persona.await_args.args
        self.assertEqual(args[4], 25000)  # new token budget
        self.assertEqual(args[5], "glm")  # new provider


class RefreshPanelTests(unittest.IsolatedAsyncioTestCase):
    async def test_refresh_rebuilds_and_edits_the_message_in_place(self):
        cog = _cog()
        cog._get_personas = AsyncMock(return_value=[_persona(name="a"), _persona(name="b")])
        message = Mock()
        message.edit = AsyncMock()
        panel = _PersonaPanelView(cog, _guild(), [_persona()])
        panel.message = message
        await _refresh_persona_panel(panel)
        message.edit.assert_awaited_once()
        new_view = message.edit.await_args.kwargs["view"]
        self.assertIsInstance(new_view, _PersonaPanelView)
        self.assertIs(new_view.message, message)
        self.assertEqual([p["name"] for p in new_view.personas], ["a", "b"])

    async def test_refresh_is_a_noop_without_a_message(self):
        cog = _cog()
        panel = _PersonaPanelView(cog, _guild(), [])
        panel.message = None
        await _refresh_persona_panel(panel)  # must not raise
        cog._get_personas.assert_not_awaited()


class PersonaModalStructureTests(unittest.TestCase):
    def test_create_modal_has_four_labelled_fields(self):
        modal = _PersonaCreateModal(SimpleNamespace(cog=_cog(), guild_id=1, message=None))
        self.assertEqual([item.text for item in modal.children],
                         ["Persona name", "Target user",
                          "Voice sample tokens", "LLM provider"])

    def test_manage_modal_prefills_tokens_and_provider(self):
        modal = _PersonaManageModal(SimpleNamespace(cog=_cog(), guild_id=1, message=None),
                                    _persona(tokens=25000, provider="glm"))
        self.assertEqual([item.text for item in modal.children],
                         ["Voice sample tokens", "LLM provider", "Action"])
        self.assertEqual(modal.tokens.default, "25000")
        selected = {o.value for o in modal.provider._underlying.options if o.default}
        self.assertEqual(selected, {"glm"})

    def test_modals_dispatch_via_on_submit(self):
        # discord.py's Modal only calls on_submit; a `callback` hook would be
        # dead code and the submit interaction would time out.
        for cls in (_PersonaCreateModal, _PersonaManageModal):
            self.assertIn("on_submit", cls.__dict__)
            self.assertNotIn("callback", cls.__dict__)


class CreatePersonaDbTests(unittest.IsolatedAsyncioTestCase):
    """Real-DB regression test for the manage modal's save path.

    The mock-based tests above stub _create_persona with an AsyncMock, which
    silently accepts any keyword argument. That is exactly how the original
    bug slipped through: the modal passed created_at= to a method that did
    not have the parameter. This test drives the real method, so a signature
    mismatch fails here.
    """

    async def test_create_persona_accepts_and_preserves_created_at(self):
        import tempfile
        from modules.ai_cache import AICache

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cog = Persona.__new__(Persona)  # skip the bot-dependent __init__
        cog.ai_cache = AICache(tmp.name)
        try:
            await cog._create_persona(1, "test", 42, 42, 50000, "copilot")
            # The manage modal's save path: update provider/tokens while
            # preserving the original created_at.
            await cog._create_persona(1, "test", 42, 42, 60000, "glm",
                                      created_at=1234.5)
            persona = await cog._get_persona(1, "test")
            self.assertEqual(persona["provider"], "glm")
            self.assertEqual(persona["sample_tokens"], 60000)
            self.assertEqual(persona["created_at"], 1234.5)
        finally:
            await cog.ai_cache.close()


if __name__ == "__main__":
    unittest.main()
