"""Discord-native AI settings UI.

/aiconfig opens an ephemeral control panel: scope switch (channel vs
server-wide), quick-flip toggles for the on/off settings, a one-form
pricing modal, and setting pickers that show current values — picking one
opens a modal form. /claiconfig and /glmconfig are slash versions of the
! commands with autocomplete on the setting name. Bot Admin gated, same
rule as !claiconfig.
"""

import discord
from discord import app_commands
from discord.ext import commands

from modules.ai_cache import (AICache, SETTINGS_SPEC, SETTINGS_HELP,
                              GLOBAL_SETTINGS, SECRET_SETTINGS)

BOT_ADMIN_ROLE = "Bot Admin"
_RESET_WORDS = ("none", "reset", "clear", "default")


async def _is_bot_admin(bot, user) -> bool:
    """Bot owner OR has the Bot Admin role (same rule as !claiconfig)."""
    if await bot.is_owner(user):
        return True
    return any(role.name == BOT_ADMIN_ROLE for role in getattr(user, "roles", []))


def _fmt_current(key, value):
    """Short human description of a setting's current value."""
    default, lo, _hi = SETTINGS_SPEC[key]
    if key in SECRET_SETTINGS:
        return "✓ set" if value else "✗ not set"
    if value is None or value == "":
        return f"(default: {default})" if default not in (None, "") else "(unset)"
    if lo is not None:
        return f"{value} · range {lo}-{_hi}"
    text = str(value)
    return text if len(text) <= 60 else text[:57] + "..."


def _confirm_text(key, value, channel_id):
    scope = "server" if key in GLOBAL_SETTINGS or channel_id is None else f"<#{channel_id}>"
    if key in SECRET_SETTINGS:
        return f"✅ `{key}` {'set' if value else 'cleared'} for {scope}"
    return f"✅ `{key}` set to **{value}** for {scope}"


class _SettingModal(discord.ui.Modal):
    """Edit one setting; an empty input resets it to the default."""

    def __init__(self, cache, guild_id, channel_id, key):
        default, lo, hi = SETTINGS_SPEC[key]
        super().__init__(title=f"Set {key}"[:45])
        self.cache = cache
        self.guild_id = guild_id
        self.channel_id = channel_id
        self.key = key
        if key.endswith("system_prompt") and default in (None, ""):
            placeholder = "empty = built-in prompt"
        else:
            placeholder = f"default {default}"
            if lo is not None:
                placeholder += f" · range {lo}-{hi}"
        self.add_item(discord.ui.TextInput(
            label=SETTINGS_HELP.get(key, key)[:45],
            placeholder=placeholder[:100],
            required=False,
            style=(discord.TextStyle.paragraph if key.endswith("system_prompt")
                   else discord.TextStyle.short),
        ))

    async def callback(self, interaction: discord.Interaction):
        raw = (self.children[0].value or "").strip()
        if not raw or raw.lower() in _RESET_WORDS:
            value = SETTINGS_SPEC[self.key][0]
        else:
            value = raw
        ok, err = await self.cache.set_setting(self.guild_id, self.channel_id, self.key, value)
        if ok:
            await interaction.response.send_message(
                _confirm_text(self.key, value, self.channel_id), ephemeral=True)
        else:
            await interaction.response.send_message(f"❌ {err}", ephemeral=True)


class _PricingModal(discord.ui.Modal):
    """Set the three glm_price_* rates in one form; blank fields keep current."""

    _KEYS = ("glm_price_input", "glm_price_output", "glm_price_cache")
    _LABELS = ("Input $/M tokens", "Output $/M tokens", "Cache-read $/M tokens")

    def __init__(self, cache, guild_id, channel_id, current):
        super().__init__(title="GLM pricing ($/M tokens)")
        self.cache = cache
        self.guild_id = guild_id
        self.channel_id = channel_id
        for key, label in zip(self._KEYS, self._LABELS):
            self.add_item(discord.ui.TextInput(
                label=label,
                placeholder=f"now: {current.get(key)} · blank = keep"[:100],
                required=False,
            ))

    async def callback(self, interaction: discord.Interaction):
        lines = []
        for idx, key in enumerate(self._KEYS):
            raw = (self.children[idx].value or "").strip()
            if not raw:
                continue
            ok, err = await self.cache.set_setting(self.guild_id, self.channel_id, key, raw)
            lines.append(f"❌ `{key}`: {err}" if not ok else f"✅ `{key}` = {raw}")
        await interaction.response.send_message(
            "\n".join(lines) if lines else "Nothing changed.", ephemeral=True)


class _ScopeButton(discord.ui.Button):
    def __init__(self, panel):
        super().__init__(
            label="🌐 Scope: server-wide" if panel.server_scope else "📍 Scope: this channel",
            style=discord.ButtonStyle.primary)
        self.panel = panel

    async def callback(self, interaction: discord.Interaction):
        panel = self.panel
        panel.server_scope = not panel.server_scope
        self.label = "🌐 Scope: server-wide" if panel.server_scope else "📍 Scope: this channel"
        await interaction.response.edit_message(view=panel)


class _PricingButton(discord.ui.Button):
    def __init__(self, panel):
        super().__init__(label="💰 GLM pricing", style=discord.ButtonStyle.success)
        self.panel = panel

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.send_modal(_PricingModal(
            self.panel.cache, self.panel.guild_id, self.panel.scope_id, self.panel.settings))


class _ToggleButton(discord.ui.Button):
    """Instant on/off flip for one of the quick-toggle settings."""

    _PRETTY = {"debug": "Debug", "glm_show_reasoning": "Reasoning", "glm_tools_enabled": "Tools"}

    def __init__(self, panel, key):
        super().__init__(label=self._label(panel, key), style=discord.ButtonStyle.secondary)
        self.panel = panel
        self.key = key

    @staticmethod
    def _label(panel, key):
        on = str(panel.settings.get(key, "")).lower() in ("on", "true", "yes", "1")
        return f"{'🟢' if on else '⚪️'} {_ToggleButton._PRETTY.get(key, key)}"

    async def callback(self, interaction: discord.Interaction):
        panel = self.panel
        cur = str(panel.settings.get(self.key, "on")).lower()
        new = "off" if cur in ("on", "true", "yes", "1") else "on"
        ok, err = await panel.cache.set_setting(panel.guild_id, panel.scope_id, self.key, new)
        if not ok:
            await interaction.response.send_message(f"❌ {err}", ephemeral=True)
            return
        panel.settings[self.key] = new
        self.label = self._label(panel, self.key)
        await interaction.response.edit_message(view=panel)


class _SettingSelect(discord.ui.Select):
    def __init__(self, panel, placeholder, keys):
        options = [discord.SelectOption(
            label=k[:100], value=k,
            description=_fmt_current(k, panel.settings.get(k))[:100]) for k in keys]
        super().__init__(placeholder=placeholder, options=options,
                         min_values=1, max_values=1)
        self.panel = panel

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.send_modal(_SettingModal(
            self.panel.cache, self.panel.guild_id, self.panel.scope_id, self.values[0]))


class _PanelView(discord.ui.View):
    def __init__(self, cache, guild_id, channel_id, settings, server_scope=False):
        super().__init__(timeout=600)
        self.cache = cache
        self.guild_id = guild_id
        self.channel_id = channel_id
        self.settings = settings
        self.server_scope = server_scope
        self.add_item(_ScopeButton(self))
        self.add_item(_PricingButton(self))
        for key in ("debug", "glm_show_reasoning", "glm_tools_enabled"):
            self.add_item(_ToggleButton(self, key))
        glm_keys = [k for k in SETTINGS_SPEC if k.startswith("glm_")]
        other_keys = [k for k in SETTINGS_SPEC if not k.startswith("glm_")]
        self.add_item(_SettingSelect(self, "⚙️ Pick a GLM setting…", glm_keys))
        self.add_item(_SettingSelect(self, "⚙️ Pick an AI setting…", other_keys))

    @property
    def scope_id(self):
        return None if self.server_scope else self.channel_id


def _make_settings_autocomplete(prefix=""):
    async def _autocomplete(interaction: discord.Interaction, current: str):
        return [app_commands.Choice(name=k, value=k)
                for k in SETTINGS_SPEC
                if k.startswith(prefix) and current.lower() in k.lower()][:25]

    return _autocomplete


_settings_autocomplete = _make_settings_autocomplete()
_glm_settings_autocomplete = _make_settings_autocomplete(prefix="glm_")


class AIConfig(commands.Cog):
    """Slash-command and panel UI for the AI settings."""

    def __init__(self, bot):
        self.bot = bot
        self.ai_cache = AICache()

    async def _gate(self, interaction) -> bool:
        if await _is_bot_admin(self.bot, interaction.user):
            return True
        await interaction.response.send_message("🔒 Bot Admin only.", ephemeral=True)
        return False

    @app_commands.command(name="aiconfig", description="Open the AI settings panel")
    @app_commands.guild_only()
    async def aiconfig(self, interaction: discord.Interaction):
        if not await self._gate(interaction):
            return
        settings = await self.ai_cache.get_all_settings(interaction.guild.id,
                                                        interaction.channel.id)
        await interaction.response.send_message(
            f"⚙️ **AI settings** — <#{interaction.channel.id}>",
            view=_PanelView(self.ai_cache, interaction.guild.id,
                            interaction.channel.id, settings),
            ephemeral=True)

    async def _run_config(self, interaction: discord.Interaction, key, value,
                          title, prefix=""):
        if key is not None and not key.startswith(prefix):
            await interaction.response.send_message(
                f"❌ `{title}` only handles `{prefix or '*'}…` settings.", ephemeral=True)
            return
        if key is None:
            settings = await self.ai_cache.get_all_settings(interaction.guild.id,
                                                            interaction.channel.id)
            lines = [f"⚙️ **{title}** — <#{interaction.channel.id}>"]
            for k, v in settings.items():
                if prefix and not k.startswith(prefix):
                    continue
                if k in SECRET_SETTINGS:
                    lines.append(f"  `{k}`: {'✓ set' if v else '✗ not set'}")
                else:
                    lines.append(f"  `{k}`: {_fmt_current(k, v)}")
            await interaction.response.send_message("\n".join(lines), ephemeral=True)
            return
        if value is None:
            await interaction.response.send_message(
                f"Usage: `/{'glm' if prefix else 'clai'}config {key} <value>` — "
                "or use `/aiconfig` for the point-and-click panel.", ephemeral=True)
            return
        if value.strip().lower() in _RESET_WORDS and SETTINGS_SPEC[key][1] is None:
            value = SETTINGS_SPEC[key][0]
        ok, err = await self.ai_cache.set_setting(interaction.guild.id,
                                                  interaction.channel.id, key, value)
        if ok:
            await interaction.response.send_message(
                _confirm_text(key, value, interaction.channel.id), ephemeral=True)
        else:
            await interaction.response.send_message(f"❌ {err}", ephemeral=True)

    @app_commands.command(name="claiconfig", description="Show or change AI settings")
    @app_commands.autocomplete(key=_settings_autocomplete)
    @app_commands.guild_only()
    async def claiconfig_slash(self, interaction: discord.Interaction,
                               key: str = None, value: str = None):
        if not await self._gate(interaction):
            return
        await self._run_config(interaction, key, value, "AI Settings")

    @app_commands.command(name="glmconfig", description="Show or change GLM settings")
    @app_commands.autocomplete(key=_glm_settings_autocomplete)
    @app_commands.guild_only()
    async def glmconfig_slash(self, interaction: discord.Interaction,
                              key: str = None, value: str = None):
        if not await self._gate(interaction):
            return
        await self._run_config(interaction, key, value, "GLM Settings", prefix="glm_")


async def setup(bot):
    await bot.add_cog(AIConfig(bot))