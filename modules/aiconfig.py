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
from modules.copilot import (_GLM_TOOLS, _glm_disabled_tools,
                             render_acl_rules, resolve_ai_member)

BOT_ADMIN_ROLE = "Bot Admin"
_RESET_WORDS = ("none", "reset", "clear", "default")

# Instant-flip on/off settings, shown as labeled toggle buttons.
_TOGGLES = (
    ("glm_enabled", "✨ GLM commands"),
    ("enabled", "🤖 Clai commands"),
    ("glm_tools_enabled", "🔧 GLM tools"),
    ("glm_show_reasoning", "🧠 Reasoning display"),
    ("debug", "🔧 Debug line"),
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
    ("🔁 GLM agent", "GLM agent loop",
     ("glm_max_tool_rounds",)),
    ("🔌 GLM endpoint", "GLM endpoint & keys",
     ("glm_base_url", "glm_api_key", "glm_system_prompt",
      "glm_max_compaction_input")),
    ("🐛 Bug reports", "GitHub issue filing",
     ("github_token",)),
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
    "github_token": "GitHub token (issues only)",
    "glm_enabled": "Allow GLM commands here",
    "glm_tools_enabled": "Let GLM call tools",
    "glm_tools_disabled": "GLM tools to hide (comma-sep)",
    "glm_max_tool_rounds": "Max tool rounds per turn",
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


class _SettingsSelect(discord.ui.Select):
    """One menu replacing the old wall of category buttons: pick a group,
    get its grouped multi-field form."""

    def __init__(self, panel):
        super().__init__(
            custom_id="aiconfig_settings",
            placeholder="⚙️ Edit a settings group…",
            options=[discord.SelectOption(label=title,
                                          description=f"{len(fields)} settings")
                     for title, _modal_title, fields in _GROUPS],
            min_values=1, max_values=1)
        self.panel = panel

    async def callback(self, interaction: discord.Interaction):
        group = next(g for g in _GROUPS if g[0] == self.values[0])
        _label, title, fields = group
        await interaction.response.send_modal(_GroupModal(
            self.panel.cache, self.panel.guild_id, self.panel.scope_id,
            title, fields, self.panel.settings))


def _tool_description(name: str) -> str:
    for tool in _GLM_TOOLS:
        if tool["function"]["name"] == name:
            return tool["function"]["description"]
    return "Unknown tool."


# Human one-line summaries for the tools menu (Discord caps select-option
# descriptions at 100 chars; the schema descriptions get chopped mid-word).
# The full schema description still rides on the tool card.
_TOOL_SUMMARIES = {
    "web_search": "Search the live web for current events and facts beyond the model's training.",
    "fetch_url": "Fetch one http(s) URL and return its readable page text.",
    "search_history": "Search every message ever sent in this Discord server, full history.",
    "query_message_log": "Run a read-only SQL query against this server's logged message archive.",
    "get_user_activity": "Resolve a person by name or mention and report their logged activity stats.",
    "get_bot_logs": "Tail the bot's own debug log (logfiles/debug.log), optionally filtered.",
    "get_recent_errors": "Grouped counts of recent ERROR and traceback records from the debug log.",
    "get_role_info": "Name and properties of a server role, by ID or @&mention.",
    "react_to_message": "Attach an emoji reaction to a message; capped at 2 per turn.",
    "list_server_emoji": "List the server's custom emoji in react-ready <:name:id> form.",
    "file_github_issue": "File a structured bug report as a GitHub issue on iamsix/palbot.",
    "read_source": "Read a file from the bot's own source checkout to confirm a bug is still live.",
}


def _clip(text: str, limit: int = 99) -> str:
    """Truncate on a word boundary with an ellipsis, never mid-word."""
    if len(text) <= limit:
        return text
    return text[:limit].rsplit(" ", 1)[0] + "…"


def _card_text(panel, name: str) -> str:
    on = name not in _glm_disabled_tools(panel.settings)
    scope = "server-wide" if panel.server_scope else f"<#{panel.channel_id}>"
    return (f"🧩 **{name}**\n{_tool_description(name)}\n\n"
            f"Currently: **{'on 🟢' if on else 'off ⚪️'}** for {scope}.")


class _ToolCardButton(discord.ui.Button):
    def __init__(self, card):
        super().__init__(custom_id="aiconfig_tool_flip",
                         style=discord.ButtonStyle.secondary)
        self.card = card
        self._refresh()

    def _refresh(self):
        on = self.card.tool not in _glm_disabled_tools(self.card.panel.settings)
        self.label = "Turn off ⚪️" if on else "Turn on 🟢"
        self.style = (discord.ButtonStyle.secondary if on
                      else discord.ButtonStyle.success)

    async def callback(self, interaction: discord.Interaction):
        panel = self.card.panel
        disabled = _glm_disabled_tools(panel.settings)
        if self.card.tool in disabled:
            disabled.discard(self.card.tool)
        else:
            disabled.add(self.card.tool)
        new_value = ",".join(sorted(disabled))
        ok, err = await panel.cache.set_setting(
            panel.guild_id, panel.scope_id, "glm_tools_disabled", new_value)
        if not ok:
            await interaction.response.send_message(f"❌ {err}", ephemeral=True)
            return
        panel.settings["glm_tools_disabled"] = new_value
        self._refresh()
        await interaction.response.edit_message(
            content=_card_text(panel, self.card.tool), view=self.card)
        panel.tools_select._refresh()
        if panel.message is not None:
            await panel.message.edit(view=panel)


class _ToolCardView(discord.ui.View):
    def __init__(self, panel, tool: str):
        super().__init__(timeout=600)
        self.panel = panel
        self.tool = tool
        self.add_item(_ToolCardButton(self))


class _ToolSelect(discord.ui.Select):
    """Inspect or flip any single !glm tool: options show live on/off state
    and a one-line summary; picking one opens a card with the full
    description and a toggle."""

    def __init__(self, panel):
        super().__init__(custom_id="aiconfig_tools",
                         placeholder="🧩 Inspect or toggle a GLM tool…")
        self.panel = panel
        self._refresh()

    def _refresh(self):
        disabled = _glm_disabled_tools(self.panel.settings)
        self.options = [
            discord.SelectOption(
                label=f"{name} · {'ON 🟢' if name not in disabled else 'off ⚪️'}",
                description=_TOOL_SUMMARIES.get(
                    name) or _clip(_tool_description(name)),
            )
            for name in (t["function"]["name"] for t in _GLM_TOOLS)
        ]

    async def callback(self, interaction: discord.Interaction):
        name = self.values[0]
        await interaction.response.send_message(
            _card_text(self.panel, name),
            view=_ToolCardView(self.panel, name), ephemeral=True)


async def _acl_card_text(panel, guild, include_list=False):
    """Ephemeral card body for the AI access controls (server-wide scope)."""
    enforced = await panel.cache.acl_is_enforced(panel.guild_id)
    rules = await panel.cache.acl_list_rules(panel.guild_id)
    status = "🔒 ON — rules enforced" if enforced else "🔓 OFF — everyone allowed"
    text = (f"🔐 **AI access** (server-wide)\n"
            f"Enforcement: **{status}**\n"
            f"Rules: {len(rules)}")
    if include_list:
        if not rules:
            text += "\n(no rules — fails open, everyone allowed)"
        else:
            text += "\n" + render_acl_rules(rules, guild)
    return text


class _AclUserModal(discord.ui.Modal):
    """Add an AI access rule (user + allow/deny) or remove one by order."""

    def __init__(self, panel, action):
        self.panel = panel
        self.action = action
        if action == "add":
            super().__init__(title="AI access: add rule")
            self.add_item(discord.ui.TextInput(
                label="User — name, mention, ID, or 'wildcard'",
                placeholder="e.g. @someone, a name, or wildcard",
                required=True, max_length=64))
            self.add_item(discord.ui.TextInput(
                label="Action — allow or deny",
                placeholder="allow", required=True, max_length=5))
        else:
            super().__init__(title="AI access: remove rule")
            self.add_item(discord.ui.TextInput(
                label="Rule order (see the list)",
                placeholder="e.g. 1", required=True, max_length=8))

    async def on_submit(self, interaction: discord.Interaction):
        if self.action == "add":
            target = (self.children[0].value or "").strip()
            act = (self.children[1].value or "").strip().lower()
            if act not in ("allow", "deny"):
                await interaction.response.send_message(
                    "❌ Action must be `allow` or `deny`.", ephemeral=True)
                return
            if target.lower() in ("wildcard", "*", "everyone", "@everyone"):
                order = await self.panel.cache.acl_add_rule(
                    self.panel.guild_id, [0], act, interaction.user.id)
                await interaction.response.send_message(
                    f"✅ Added rule #{order}: **everyone** → {act}.", ephemeral=True)
                return
            member = await resolve_ai_member(interaction.guild, target)
            if member is None:
                await interaction.response.send_message(
                    "❌ Couldn't resolve that user — use a mention, ID, or an "
                    "unambiguous name.", ephemeral=True)
                return
            order = await self.panel.cache.acl_add_rule(
                self.panel.guild_id, [member.id], act, interaction.user.id)
            await interaction.response.send_message(
                f"✅ Added rule #{order}: **{member.display_name}** → {act}.",
                ephemeral=True)
        else:
            try:
                order = int((self.children[0].value or "").strip())
            except ValueError:
                await interaction.response.send_message(
                    "❌ Rule order must be a number.", ephemeral=True)
                return
            removed = await self.panel.cache.acl_remove_rule(self.panel.guild_id, order)
            if removed:
                await interaction.response.send_message(
                    f"❌ Removed rule #{order}.", ephemeral=True)
            else:
                await interaction.response.send_message(
                    f"❌ No rule #{order} — check `!clai-acl list`.", ephemeral=True)


class _AclEnforceBtn(discord.ui.Button):
    def __init__(self, card):
        super().__init__(custom_id="aiconfig_acl_enforce")
        self.card = card
        self._sync_label()

    def _sync_label(self):
        enforced = self.card.enforced
        self.label = f"{'🔒' if enforced else '🔓'} Enforce: {'ON' if enforced else 'OFF'}"
        self.style = (discord.ButtonStyle.success if enforced
                      else discord.ButtonStyle.secondary)

    async def callback(self, interaction: discord.Interaction):
        await self.card.panel.cache.acl_set_enforced(
            self.card.panel.guild_id, not self.card.enforced)
        self.card.enforced = not self.card.enforced
        self._sync_label()
        await interaction.response.edit_message(
            content=await _acl_card_text(self.card.panel, interaction.guild,
                                         include_list=True),
            view=self.card)


class _AclListBtn(discord.ui.Button):
    def __init__(self, card):
        super().__init__(label="📋 List", custom_id="aiconfig_acl_list")
        self.card = card

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.edit_message(
            content=await _acl_card_text(self.card.panel, interaction.guild,
                                         include_list=True),
            view=self.card)


class _AclAddBtn(discord.ui.Button):
    def __init__(self, card):
        super().__init__(label="➕ Add user…", custom_id="aiconfig_acl_add")
        self.card = card

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.send_modal(
            _AclUserModal(self.card.panel, "add"))


class _AclRemoveBtn(discord.ui.Button):
    def __init__(self, card):
        super().__init__(label="➖ Remove…", custom_id="aiconfig_acl_remove")
        self.card = card

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.send_modal(
            _AclUserModal(self.card.panel, "remove"))


class _AclCardView(discord.ui.View):
    def __init__(self, panel, enforced):
        super().__init__(timeout=600)
        self.panel = panel
        self.enforced = enforced
        self.add_item(_AclEnforceBtn(self))
        self.add_item(_AclListBtn(self))
        self.add_item(_AclAddBtn(self))
        self.add_item(_AclRemoveBtn(self))


class _AclButton(discord.ui.Button):
    def __init__(self, panel):
        super().__init__(label="🔐 AI access",
                         style=discord.ButtonStyle.secondary)
        self.panel = panel

    async def callback(self, interaction: discord.Interaction):
        enforced = await self.panel.cache.acl_is_enforced(self.panel.guild_id)
        await interaction.response.send_message(
            await _acl_card_text(self.panel, interaction.guild),
            view=_AclCardView(self.panel, enforced), ephemeral=True)


class _PanelView(discord.ui.View):
    def __init__(self, cache, guild_id, channel_id, settings, server_scope=False):
        super().__init__(timeout=600)
        self.cache = cache
        self.guild_id = guild_id
        self.channel_id = channel_id
        self.settings = settings
        self.server_scope = server_scope
        self.message = None  # set by the /aiconfig command for live refresh
        # Row 1: scope + the four most-flicked toggles
        self.add_item(_ScopeButton(self))
        for key, pretty in _TOGGLES[:4]:
            self.add_item(_ToggleButton(self, key, pretty))
        # Row 2: the remaining toggles + AI access controls
        for key, pretty in _TOGGLES[4:]:
            self.add_item(_ToggleButton(self, key, pretty))
        self.add_item(_AclButton(self))
        # Rows 3-4: settings groups and per-tool controls as menus
        self.settings_select = _SettingsSelect(self)
        self.tools_select = _ToolSelect(self)
        self.add_item(self.settings_select)
        self.add_item(self.tools_select)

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
        view = _PanelView(self.ai_cache, interaction.guild.id,
                          interaction.channel.id, settings)
        msg = await interaction.response.send_message(
            f"⚙️ **AI settings** — <#{interaction.channel.id}>\n"
            "Toggles flip instantly (green = on). The menus open grouped "
            "setting forms and tool cards — each shows its current state.",
            view=view, ephemeral=True)
        view.message = msg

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