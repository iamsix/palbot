"""Discord-native AI settings UI.

/aiconfig opens an ephemeral control panel: scope switch, explicit
instant-flip toggles for the on/off settings, and category buttons that
open grouped multi-field forms — every field shows its current value
(marked when it is the default); blank keeps it, `default` resets it.
/claiconfig and /glmconfig are slash versions of the ! commands with
autocomplete on the setting name. Bot Admin gated, same rule as
!claiconfig.
"""

import discord
from discord import app_commands
from discord.ext import commands

from modules.ai_cache import (AICache, SETTINGS_SPEC, SETTINGS_HELP,
                              GLOBAL_SETTINGS, SECRET_SETTINGS)

BOT_ADMIN_ROLE = "Bot Admin"
_RESET_WORDS = ("none", "reset", "clear", "default")

# Instant-flip on/off settings, shown as labeled toggle buttons.
_TOGGLES = (
    ("debug", "🔧 Debug line"),
    ("glm_show_reasoning", "🧠 Reasoning display"),
    ("glm_tools_enabled", "🔧 GLM tools"),
    ("enabled", "🤖 Clai commands"),
    ("glm_enabled", "✨ GLM commands"),
    ("context", "📜 History context"),
)

# Category buttons → grouped setting forms (max 5 fields per modal).
# Each field's placeholder shows the setting's current value.
_GROUPS = (
    ("💰 GLM pricing", "GLM pricing ($/M tokens)",
     ("glm_price_input", "glm_price_output", "glm_price_cache")),
    ("🧠 GLM model", "GLM model & output",
     ("glm_model", "glm_compact_model", "glm_max_output_tokens",
      "glm_max_thinking_tokens", "glm_thinking_backend")),
    ("📚 GLM context", "GLM context & compaction",
     ("glm_raw_hours", "glm_compact_days", "glm_raw_max_tokens",
      "glm_compact_max_tokens", "glm_recompact_raw_tokens")),
    ("🔌 GLM endpoint", "GLM endpoint & keys",
     ("glm_base_url", "glm_api_key", "glm_system_prompt",
      "glm_max_compaction_input")),
    ("🤖 Clai model", "Clai model & output",
     ("answer_model", "compact_model", "max_output_tokens",
      "max_context_tokens", "max_compaction_input")),
    ("📖 Clai context", "Clai context & compaction",
     ("compact_days", "raw_hours", "raw_max_tokens",
      "compact_max_tokens", "recompact_raw_tokens")),
    ("🎨 Clai misc", "Clai misc",
     ("image_lookback", "search_max_tokens", "system_prompt",
      "brave_api_key")),
)

# Human-readable field labels for the grouped setting forms (≤45 chars).
_HUMAN_LABELS = {
    "enabled": "Allow AI commands here",
    "context": "Feed chat history as context",
    "compact_days": "Days of history to summarize",
    "raw_hours": "Hours of raw recent messages",
    "raw_max_tokens": "Raw recent-chat budget (tokens)",
    "compact_max_tokens": "Summary target size (tokens)",
    "recompact_raw_tokens": "Recompaction overflow trigger",
    "search_max_tokens": "Web search result budget (tokens)",
    "max_output_tokens": "Max answer length (tokens)",
    "image_lookback": "Prior msgs scanned for images",
    "debug": "Show 🔧 usage debug line",
    "answer_model": "Answer model",
    "compact_model": "Compaction/summary model",
    "max_context_tokens": "Main context window cap (tokens)",
    "max_compaction_input": "Max compaction input (tokens)",
    "system_prompt": "Custom system prompt",
    "brave_api_key": "Brave Search API key",
    "glm_enabled": "Allow GLM commands here",
    "glm_tools_enabled": "Let GLM call tools",
    "glm_show_reasoning": "Show GLM reasoning in replies",
    "glm_base_url": "GLM endpoint base URL",
    "glm_model": "GLM answer model",
    "glm_compact_model": "GLM compaction model",
    "glm_api_key": "GLM API key",
    "glm_max_output_tokens": "Max GLM answer length (tokens)",
    "glm_max_thinking_tokens": "GLM thinking budget (tokens)",
    "glm_thinking_backend": "GLM thinking engine",
    "glm_raw_max_tokens": "GLM raw recent-chat budget",
    "glm_compact_max_tokens": "GLM summary target size",
    "glm_raw_hours": "GLM hours of raw messages",
    "glm_compact_days": "GLM days of history summarized",
    "glm_recompact_raw_tokens": "GLM recompaction overflow",
    "glm_max_compaction_input": "Max GLM compaction input",
    "glm_system_prompt": "GLM system prompt override",
    "glm_price_input": "Input $/M tokens",
    "glm_price_output": "Output $/M tokens",
    "glm_price_cache": "Cache-read $/M tokens",
}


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
        text = f"{value} · range {lo}-{_hi}"
    else:
        text = str(value)
        if len(text) > 60:
            text = text[:57] + "..."
    return text + (" *(default)*" if value == default else "")


def _field_placeholder(key, value):
    """Modal placeholder: current value (marked if default), range, blank hint."""
    default, lo, hi = SETTINGS_SPEC[key]
    if key in SECRET_SETTINGS:
        base = "set" if value else "not set"
    elif key.endswith("system_prompt") and value in (None, ""):
        return "empty = built-in prompt · blank = keep"
    elif value is None or value == "":
        base = "unset"
    else:
        text = str(value)
        base = text if len(text) <= 40 else text[:37] + "..."
    ph = f"now: {base}"
    if value == default and key not in SECRET_SETTINGS:
        ph += " (default)"
    if lo is not None:
        ph += f" · {lo}-{hi}"
    return (ph + " · blank = keep")[:100]


def _chunk_lines(lines, limit=3900):
    """Split lines into Discord-message-sized chunks."""
    chunks, cur = [], ""
    for line in lines:
        if cur and len(cur) + len(line) + 1 > limit:
            chunks.append(cur)
            cur = line
        else:
            cur = f"{cur}\n{line}" if cur else line
    if cur:
        chunks.append(cur)
    return chunks


def _confirm_text(key, value, channel_id):
    scope = "server" if key in GLOBAL_SETTINGS or channel_id is None else f"<#{channel_id}>"
    if key in SECRET_SETTINGS:
        return f"✅ `{key}` {'set' if value else 'cleared'} for {scope}"
    return f"✅ `{key}` set to **{value}** for {scope}"


class _GroupModal(discord.ui.Modal):
    """Edit a group of settings in one form. Blank field keeps the current
    value; a reset word (`default`/`none`/`reset`/`clear`) restores the
    setting's default."""

    def __init__(self, cache, guild_id, channel_id, title, fields, settings):
        super().__init__(title=title[:45])
        self.cache = cache
        self.guild_id = guild_id
        self.channel_id = channel_id
        self.fields = fields
        for key in fields:
            self.add_item(discord.ui.TextInput(
                label=_HUMAN_LABELS.get(key, key)[:45],
                placeholder=_field_placeholder(key, settings.get(key)),
                required=False,
                style=(discord.TextStyle.paragraph if key.endswith("system_prompt")
                       else discord.TextStyle.short),
            ))

    async def on_submit(self, interaction: discord.Interaction):
        lines = []
        for idx, key in enumerate(self.fields):
            raw = (self.children[idx].value or "").strip()
            if not raw:
                continue  # blank keeps the current value
            if raw.lower() in _RESET_WORDS:
                raw = str(SETTINGS_SPEC[key][0])
            ok, err = await self.cache.set_setting(self.guild_id, self.channel_id, key, raw)
            lines.append(f"❌ `{key}`: {err}" if not ok
                         else _confirm_text(key, raw, self.channel_id))
        await interaction.response.send_message(
            "\n".join(lines) if lines else "Nothing changed.", ephemeral=True)


class _ScopeButton(discord.ui.Button):
    def __init__(self, panel):
        super().__init__(
            label="🌐 Scope: server-wide" if panel.server_scope else "📍 Scope: this channel",
            style=discord.ButtonStyle.primary)
        self.panel = panel

    def _refresh(self):
        self.label = ("🌐 Scope: server-wide" if self.panel.server_scope
                      else "📍 Scope: this channel")

    async def callback(self, interaction: discord.Interaction):
        self.panel.server_scope = not self.panel.server_scope
        self._refresh()
        await interaction.response.edit_message(view=self.panel)


class _GroupButton(discord.ui.Button):
    def __init__(self, panel, group):
        label, _title, _fields = group
        super().__init__(label=label, style=discord.ButtonStyle.secondary)
        self.panel = panel
        self.group = group

    async def callback(self, interaction: discord.Interaction):
        _label, title, fields = self.group
        await interaction.response.send_modal(_GroupModal(
            self.panel.cache, self.panel.guild_id, self.panel.scope_id,
            title, fields, self.panel.settings))


class _ToggleButton(discord.ui.Button):
    """Instant on/off flip for one toggle setting; label states what it is
    and whether it is currently on."""

    def __init__(self, panel, key, pretty):
        super().__init__(label=self._label(panel, key, pretty),
                         style=self._style(panel, key))
        self.panel = panel
        self.key = key
        self.pretty = pretty

    @staticmethod
    def _is_on(panel, key):
        return str(panel.settings.get(key, "on")).lower() in ("on", "true", "yes", "1")

    @classmethod
    def _label(cls, panel, key, pretty):
        return f"{pretty}: {'ON 🟢' if cls._is_on(panel, key) else 'off ⚪️'}"

    @classmethod
    def _style(cls, panel, key):
        return (discord.ButtonStyle.success if cls._is_on(panel, key)
                else discord.ButtonStyle.secondary)

    def _refresh(self):
        self.label = self._label(self.panel, self.key, self.pretty)
        self.style = self._style(self.panel, self.key)

    async def callback(self, interaction: discord.Interaction):
        new = "off" if self._is_on(self.panel, self.key) else "on"
        ok, err = await self.panel.cache.set_setting(
            self.panel.guild_id, self.panel.scope_id, self.key, new)
        if not ok:
            await interaction.response.send_message(f"❌ {err}", ephemeral=True)
            return
        self.panel.settings[self.key] = new
        self._refresh()
        await interaction.response.edit_message(view=self.panel)


class _PanelView(discord.ui.View):
    def __init__(self, cache, guild_id, channel_id, settings, server_scope=False):
        super().__init__(timeout=600)
        self.cache = cache
        self.guild_id = guild_id
        self.channel_id = channel_id
        self.settings = settings
        self.server_scope = server_scope
        # Row 1: scope + the three most-flicked toggles + pricing
        self.add_item(_ScopeButton(self))
        for key, pretty in _TOGGLES[:3]:
            self.add_item(_ToggleButton(self, key, pretty))
        self.add_item(_GroupButton(self, _GROUPS[0]))
        # Rows 2-3: remaining category forms, then the remaining toggles
        for group in _GROUPS[1:]:
            self.add_item(_GroupButton(self, group))
        for key, pretty in _TOGGLES[3:]:
            self.add_item(_ToggleButton(self, key, pretty))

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
            f"⚙️ **AI settings** — <#{interaction.channel.id}>\n"
            "Toggles flip instantly (green = on). Category buttons open a form: "
            "each field shows its current value — blank keeps it, `default` resets.",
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
                desc = SETTINGS_HELP.get(k, "")
                if desc:
                    lines.append(f"  `{k}` — {desc}")
                if k in SECRET_SETTINGS:
                    lines.append(f"      {'✓ set' if v else '✗ not set'}")
                else:
                    lines.append(f"      now: {_fmt_current(k, v)}")
            chunks = _chunk_lines(lines)
            await interaction.response.send_message(chunks[0], ephemeral=True)
            for extra in chunks[1:]:
                await interaction.followup.send(extra, ephemeral=True)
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