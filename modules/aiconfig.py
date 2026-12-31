"""Discord-native AI settings UI (Components V2).

/aiconfig opens an ephemeral Components V2 control panel: a monospace
values-table showing every settings group's current state at zero clicks,
one-tap toggle buttons for the two panel toggles (state by colour only),
a settings-group select whose option descriptions carry live values, and
entry buttons for the GLM tools and AI access modals. The forms are
Label-wrapped modals: Radio Group for enums, pre-filled Text Input for
numeric/free-form fields, Checkbox for booleans, User Select for ACL
members. /claiconfig and /glmconfig are slash versions of the ! commands
with autocomplete on the setting name. Bot Admin gated, same rule as
!claiconfig.
"""

import discord
from discord import app_commands
from discord.ext import commands

from modules.ai_cache import (AICache, SETTINGS_SPEC, SETTINGS_HELP,
                              GLOBAL_SETTINGS, SECRET_SETTINGS, ENUM_SETTINGS)
from modules.copilot import _GLM_TOOLS, _glm_disabled_tools
from modules.llm_providers.openai import _coerce_int

BOT_ADMIN_ROLE = "Bot Admin"
_RESET_WORDS = ("none", "reset", "clear", "default")

# One-tap toggles on the main panel. State is encoded once — by colour:
# green = on, grey = off. No emoji, no ON/off text.
# `enabled` (Clai commands) is intentionally NOT on the panel; set it via
# /claiconfig. `glm_tools_enabled` lives in the tools modal,
# `glm_show_reasoning` in the GLM agent group, `context` in the GLM
# context group.
_TOGGLES = (
    ("glm_enabled", "GLM commands"),
    ("debug", "Debug line"),
)

# Per-user toggles on the non-admin /aiconfig panel (issue #295). These are
# the settings a single user may override for themselves; the panel writes
# via set_user_setting, not set_setting, so nothing here touches the shared
# channel/server config.
_USER_TOGGLES = (
    ("context", "Chat history"),
    ("glm_show_reasoning", "Show reasoning"),
)

# Settings groups → grouped setting forms (opened by the panel's select).
# Each group's fields become Label-wrapped modal fields, and Discord caps a
# modal at 5 top-level components — so no group may exceed 5 fields. The GLM
# context settings are split into a raw-window group (with the `context`
# on/off switch) and a compaction group so both modals stay within the cap.
_GROUPS = (
    ("💰 GLM pricing", "GLM pricing ($/M tokens)",
     ("glm_price_input", "glm_price_output", "glm_price_cache")),
    ("🧠 GLM model", "GLM model & output",
     ("glm_model", "glm_compact_model", "glm_max_output_tokens",
      "glm_max_thinking_tokens", "glm_thinking_backend")),
    ("📚 GLM context", "GLM context window",
     ("context", "glm_raw_hours", "glm_raw_max_tokens")),
    ("🗜️ GLM compaction", "GLM compaction & budgets",
     ("glm_compact_days", "glm_compact_max_tokens",
      "glm_recompact_raw_tokens")),
    ("🔁 GLM agent", "GLM agent loop",
     ("glm_max_tool_rounds", "glm_show_reasoning")),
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
     ("image_lookback", "search_provider", "search_max_tokens", "system_prompt",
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
    "search_provider": "Web search provider (Clai and GLM)",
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

# Section accent colours for the panel containers (informational identity,
# never decorative): blurple = identity/entry points, grey = data.
_ACCENT_IDENTITY = 0x5865F2
_ACCENT_DATA = 0x7F8C8D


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


def _prefill(key, value):
    """Text Input pre-fill: the current value, so the operator edits a known
    value Instead of re-typing from memory. Secrets are never pre-filled."""
    if key in SECRET_SETTINGS or value is None or value == "":
        return None
    return str(value)[:4000]


def _is_boolean_setting(key):
    """True for the on/off toggle settings, which the group modal renders as
    a Checkbox rather than a text field. `glm_thinking_backend` is an enum,
    not a boolean, so it is excluded even though its default is 'off'."""
    return (key not in ENUM_SETTINGS
            and SETTINGS_SPEC[key][0] in ("on", "off"))


def _group_short_name(label):
    """Group display label without its leading emoji, for the values table."""
    return " ".join(label.split(" ")[1:]) or label


def _compact_value(key, value):
    """Very short value string for the panel's values table and select
    descriptions. Secrets show as ✓/✗ only, never the value."""
    if key in SECRET_SETTINGS:
        return "✓" if value else "✗"
    if value is None or value == "":
        return "—"
    text = str(value)
    return text if len(text) <= 24 else text[:21] + "…"


def _values_table(settings):
    """Monospace readout: one line per settings group with its current
    values, plus the tools-off line. The whole system state at zero clicks."""
    lines = []
    for label, _title, fields in _GROUPS:
        vals = " · ".join(_compact_value(k, settings.get(k)) for k in fields)
        lines.append(f"{_group_short_name(label):<12} {vals}")
    disabled = _glm_disabled_tools(settings)
    tools = ", ".join(sorted(disabled)) if disabled else "none — all 12 enabled"
    lines.append(f"{'GLM tools off':<12} {tools}")
    return "```\n" + "\n".join(lines) + "\n```"


def _group_summary(fields, settings):
    """Live per-group values for a select-option description (≤100 chars)."""
    return _clip(" · ".join(f"{k}={_compact_value(k, settings.get(k))}"
                            for k in fields), 100)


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


def _fresh_panel(panel):
    """A new panel view reflecting current settings. V2 messages can't be
    patched in place, so anything that changes the data rebuilds the panel."""
    fresh = _PanelView(panel.cache, panel.guild_id, panel.channel_id,
                       panel.settings, panel.server_scope,
                       bot=getattr(panel, "bot", None))
    fresh.message = panel.message
    return fresh


def _disable_picker_views(panel, exclude=None):
    """Synchronously disable and stop picker views bound to a panel.

    No awaits: every non-excluded view is disabled and stopped before
    the caller awaits anything, so no picker can dispatch while message
    edits are in flight. Returns the stale views whose messages still
    need a (best-effort) edit; the excluded view, if any, stays in
    ``panel._picker_views`` for the caller to re-home.
    """
    stale = []
    remaining = []
    for view in list(getattr(panel, "_picker_views", [])):
        if view is exclude:
            remaining.append(view)
            continue
        stale.append(view)
        for item in view.walk_children():
            if isinstance(item, _ModelPickerSelect):
                item.disabled = True
        view.stop()
    if hasattr(panel, "_picker_views"):
        panel._picker_views = remaining
    return stale


async def _edit_disabled_picker_views(views):
    """Re-send disabled picker messages so the disabled state is visible.

    Best-effort only: discord.py View does not track its message, so the
    button callback captures the followup message on the view, and the
    local disabled flags plus view.stop() already prevent dispatch, so
    a failed edit must not abort the panel rebuild.
    """
    for view in views:
        message = getattr(view, "message", None)
        if message is not None and hasattr(message, "edit"):
            try:
                await message.edit(view=view)
            except Exception:
                pass


async def _invalidate_picker_views(panel, exclude=None):
    """Disable picker views bound to a panel that is being rebuilt.

    A picker select writes via its panel's scope_id; once the panel message
    is re-rendered with a fresh panel, the old panel may no longer match
    the scope the user sees. Invalidate instead of letting a still-open
    picker write to a stale scope; reopening from the fresh panel binds
    to the current one. The view that just handled an interaction is
    excluded: its sibling dropdown is still bound to the same panel and
    scope, so it may keep working. All views are disabled and stopped
    before any message edit is awaited.
    """
    await _edit_disabled_picker_views(_disable_picker_views(panel, exclude))


def _rehome_picker_view(view, old_panel, fresh_panel):
    """Bind a surviving picker view to the panel now on display.

    The excluded view from a panel refresh keeps working only if its
    selects point at the fresh panel: a later scope flip invalidates
    `fresh_panel._picker_views`, which would otherwise never see it.
    Ownership transfers: the view must leave the old panel's list, or a
    later invalidation via the old panel would handle it a second time.
    """
    for item in view.walk_children():
        if isinstance(item, _ModelPickerSelect):
            item.panel = fresh_panel
    if old_panel is not None:
        old_views = getattr(old_panel, "_picker_views", [])
        if view in old_views:
            old_views.remove(view)
    if view not in getattr(fresh_panel, "_picker_views", []):
        fresh_panel._picker_views.append(view)


async def _refresh_panel_message(panel, exclude_view=None):
    """Re-render the panel message after a modal changed settings."""
    if panel is None or panel.message is None:
        return
    fresh = _fresh_panel(panel)
    await fresh.refresh_acl_button()
    # Disable stale pickers and re-home the survivor synchronously, before
    # the fresh panel is published or any picker message is edited: a
    # scope flip on the displayed panel must already find the survivor
    # in fresh._picker_views, and stale pickers must be undispatchable
    # while edits are in flight.
    stale = _disable_picker_views(panel, exclude=exclude_view)
    if exclude_view is not None:
        _rehome_picker_view(exclude_view, panel, fresh)
    try:
        await panel.message.edit(view=fresh)
    except Exception:
        # Publishing failed, so the old panel is still on display: put
        # the survivor back on it rather than leave it bound to an
        # unpublished fresh panel.
        if exclude_view is not None:
            _rehome_picker_view(exclude_view, fresh, panel)
        raise
    await _edit_disabled_picker_views(stale)


class _GroupModal(discord.ui.Modal):
    """Edit a group of settings in one Label-wrapped form. Enum settings get
    a Radio Group; everything else a pre-filled Text Input. Blank field keeps
    the current value; a reset word (`default`/`none`/`reset`/`clear`)
    restores the setting's default."""

    def __init__(self, cache, guild_id, channel_id, title, fields, settings,
                 panel=None):
        super().__init__(title=title[:45])
        self.cache = cache
        self.guild_id = guild_id
        self.channel_id = channel_id
        self.fields = fields
        self.panel = panel
        self.settings = settings
        self._components = {}
        for key in fields:
            label_wrap, comp = self._field(key, settings.get(key))
            self._components[key] = comp
            self.add_item(label_wrap)

    def _field(self, key, value):
        """Build one Label-wrapped field. Returns (label_wrapper, inner
        component) so the caller can keep a handle on the Radio Group /
        Text Input itself for reading the submitted value."""
        label = _HUMAN_LABELS.get(key, key)[:45]
        if key in ENUM_SETTINGS:
            allowed = ENUM_SETTINGS[key]
            comp = discord.ui.RadioGroup(
                custom_id=f"rg::{key}",
                required=False,
                options=[discord.RadioGroupOption(
                    label=v, value=v, default=(value == v))
                    for v in allowed])
            return (discord.ui.Label(text=label,
                                     description=(SETTINGS_HELP[key] if key == "search_provider"
                                                  else f"now: {value or 'unset'}"),
                                     component=comp), comp)
        if _is_boolean_setting(key):
            comp = discord.ui.Checkbox(
                custom_id=f"cb::{key}",
                default=str(value).lower() in ("on", "true", "yes", "1"))
            return (discord.ui.Label(text=label,
                                     description="checked = on · unchecked = off",
                                     component=comp), comp)
        comp = discord.ui.TextInput(
            custom_id=f"ti::{key}",
            placeholder=_field_placeholder(key, value),
            required=False,
            style=(discord.TextStyle.paragraph if key.endswith("system_prompt")
                   else discord.TextStyle.short),
            default=_prefill(key, value),
        )
        return (discord.ui.Label(text=label,
                                 description=_field_placeholder(key, value),
                                 component=comp), comp)

    async def on_submit(self, interaction: discord.Interaction):
        lines = []
        for key in self.fields:
            comp = self._components[key]
            if isinstance(comp, discord.ui.RadioGroup):
                raw = comp.value
            elif isinstance(comp, discord.ui.Checkbox):
                raw = "on" if comp.value else "off"
            else:
                raw = (comp.value or "").strip()
            if not raw:
                continue  # blank keeps the current value
            if raw.lower() in _RESET_WORDS:
                raw = str(SETTINGS_SPEC[key][0])
            ok, err = await self.cache.set_setting(self.guild_id, self.channel_id, key, raw)
            if ok:
                # Keep the in-memory panel settings in sync so the rebuilt
                # panel's values-table reflects the change, not stale data.
                self.settings[key] = raw
            lines.append(f"❌ `{key}`: {err}" if not ok
                         else _confirm_text(key, raw, self.channel_id))
        await interaction.response.send_message(
            "\n".join(lines) if lines else "Nothing changed.", ephemeral=True)
        await _refresh_panel_message(self.panel)


class _ScopeButton(discord.ui.Button):
    def __init__(self, panel):
        super().__init__(label=self._label(panel),
                         style=discord.ButtonStyle.primary,
                         custom_id="aiconfig_scope")
        self.panel = panel

    @staticmethod
    def _label(panel):
        return "Scope: server-wide" if panel.server_scope else "Scope: this channel"

    def _refresh(self):
        self.label = self._label(self.panel)

    async def callback(self, interaction: discord.Interaction):
        # Acknowledge first: invalidation awaits an HTTP edit per open
        # picker, and a slow edit must not blow the three-second window
        # for this interaction. The original message is then edited
        # after invalidation, via edit_original_response (the deferred
        # response can no longer be answered with response.edit_message).
        await interaction.response.defer()
        self.panel.server_scope = not self.panel.server_scope
        self._refresh()
        # Open pickers were discovered against the old scope's endpoint;
        # they must not write to the new scope.
        await _invalidate_picker_views(self.panel)
        await interaction.edit_original_response(view=self.panel)


class _MySettingsButton(discord.ui.Button):
    """Switches a Bot Admin's panel to their OWN per-user settings view, so an
    admin can see and test exactly what a regular user gets (issue #295). The
    personal panel then carries a button back to this admin view."""

    def __init__(self, panel):
        super().__init__(label="My settings",
                         style=discord.ButtonStyle.secondary,
                         custom_id="aiconfig_my_settings")
        self.panel = panel

    async def callback(self, interaction: discord.Interaction):
        effective = await self.panel.cache.get_effective_settings(
            self.panel.guild_id, self.panel.channel_id, interaction.user.id)
        user_panel = _UserPanelView(
            self.panel.cache, self.panel.guild_id, self.panel.channel_id,
            interaction.user.id, effective, is_admin=True,
            bot=getattr(self.panel, "bot", None))
        user_panel.message = self.panel.message
        await interaction.response.edit_message(view=user_panel)


class _ToggleButton(discord.ui.Button):
    """Instant on/off flip for one panel toggle. The label states what it
    is; the state is encoded once — by colour: green = on, grey = off."""

    def __init__(self, panel, key, pretty):
        super().__init__(label=pretty, style=self._style(panel, key),
                         custom_id=f"aiconfig_toggle_{key}")
        self.panel = panel
        self.key = key
        self.pretty = pretty

    @staticmethod
    def _is_on(panel, key):
        return str(panel.settings.get(key, "on")).lower() in ("on", "true", "yes", "1")

    @classmethod
    def _style(cls, panel, key):
        return (discord.ButtonStyle.success if cls._is_on(panel, key)
                else discord.ButtonStyle.secondary)

    def _refresh(self):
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
    """Pick a settings group to open its form. Each option's description
    carries that group's live values, so the select itself is a second data
    surface — the operator reads before opening."""

    def __init__(self, panel):
        super().__init__(
            custom_id="aiconfig_settings",
            placeholder="Edit a settings group…",
            options=[discord.SelectOption(
                label=title,
                description=_group_summary(fields, panel.settings))
                for title, _modal_title, fields in _GROUPS],
            min_values=1, max_values=1)
        self.panel = panel

    async def callback(self, interaction: discord.Interaction):
        group = next(g for g in _GROUPS if g[0] == self.values[0])
        _label, title, fields = group
        await interaction.response.send_modal(_GroupModal(
            self.panel.cache, self.panel.guild_id, self.panel.scope_id,
            title, fields, self.panel.settings, panel=self.panel))


# Human one-line summaries for the tools modal (Checkbox Group option
# descriptions; Discord caps them at 100 chars).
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
    """Truncate on a word boundary with an ellipsis, never mid-word. The
    returned string, ellipsis included, never exceeds `limit`."""
    if len(text) <= limit:
        return text
    return text[:limit - 1].rsplit(" ", 1)[0] + "…"


def _tool_names():
    return [t["function"]["name"] for t in _GLM_TOOLS]


class _ToolsModal(discord.ui.Modal):
    """The GLM tools form: the master enable plus every tool as a checkbox,
    pre-checked from the current state. One submit flips any number of
    tools — no throwaway cards. 12 tools exceed the 10-option Checkbox Group
    cap, so they render as two groups."""

    def __init__(self, panel):
        super().__init__(title="GLM tools")
        self.panel = panel
        disabled = _glm_disabled_tools(panel.settings)
        names = _tool_names()
        half = (len(names) + 1) // 2
        self._groups = []
        enabled = discord.ui.Checkbox(
            custom_id="cb::glm_tools_enabled",
            default=str(panel.settings.get("glm_tools_enabled", "on")).lower()
            in ("on", "true", "yes", "1"))
        self.add_item(discord.ui.Label(text="GLM tools enabled",
                                       description="Master switch for tool calling",
                                       component=enabled))
        self._enabled = enabled
        for idx, part in enumerate((names[:half], names[half:])):
            group = discord.ui.CheckboxGroup(
                custom_id=f"cbg::glm_tools_{idx}",
                required=False,
                min_values=0, max_values=len(part),
                options=[discord.CheckboxGroupOption(
                    label=name,
                    description=_clip(_TOOL_SUMMARIES.get(name, ""), 100),
                    default=(name not in disabled))
                    for name in part])
            self._groups.append(group)
            self.add_item(discord.ui.Label(
                text="Tools — checked = enabled",
                description="Unchecked tools are added to glm_tools_disabled",
                component=group))

    async def on_submit(self, interaction: discord.Interaction):
        checked = set()
        for group in self._groups:
            checked.update(group.values)
        names = _tool_names()
        disabled = sorted(set(names) - checked)
        new_value = ",".join(disabled)
        ok, err = await self.panel.cache.set_setting(
            self.panel.guild_id, self.panel.scope_id,
            "glm_tools_disabled", new_value)
        if not ok:
            await interaction.response.send_message(f"❌ {err}", ephemeral=True)
            return
        self.panel.settings["glm_tools_disabled"] = new_value
        lines = [_confirm_text("glm_tools_disabled", new_value or "(none)",
                               self.panel.channel_id)]
        enabled_new = "on" if self._enabled.value else "off"
        ok2, err2 = await self.panel.cache.set_setting(
            self.panel.guild_id, self.panel.scope_id,
            "glm_tools_enabled", enabled_new)
        if ok2:
            self.panel.settings["glm_tools_enabled"] = enabled_new
            lines.append(_confirm_text("glm_tools_enabled", enabled_new,
                                       self.panel.channel_id))
        else:
            lines.append(f"❌ `glm_tools_enabled`: {err2}")
        await interaction.response.send_message("\n".join(lines), ephemeral=True)
        await _refresh_panel_message(self.panel)


def _rule_line(rule, guild) -> str:
    """One-line rendering of an ACL rule for the modal's inline list and
    remove-select descriptions. Unknown members fall back to the raw id."""
    if rule["wildcard"]:
        target = "everyone"
    else:
        names = []
        for uid in rule["user_ids"]:
            user = guild.get_member(uid) if guild is not None else None
            names.append(user.display_name if user else str(uid))
        target = ", ".join(names)
    return f"#{rule['rule_order']}: {target} → {rule['action']}"


class _AclModal(discord.ui.Modal):
    """AI access controls in one form: enforcement checkbox, the rule list
    inline, a User Select + Radio Group to add a rule without typing, and a
    String Select to remove an existing rule by order."""

    def __init__(self, panel, enforced, rules, guild=None):
        super().__init__(title="AI access")
        self.panel = panel
        self.enforce_default = enforced
        self.enforce = discord.ui.Checkbox(
            custom_id="cb::acl_enforce", default=enforced)
        self.add_item(discord.ui.Label(
            text="Enforce rules",
            description="Off = everyone allowed; on = only rules apply",
            component=self.enforce))
        # A User Select can only pick real members, so the wildcard rule
        # (user 0 = everyone) gets its own checkbox. The modal is capped at
        # five components, so the rules list rides on the remove-select
        # option descriptions rather than a separate Text Display.
        self._wildcard = discord.ui.Checkbox(
            custom_id="cb::acl_wildcard", default=False)
        self.add_item(discord.ui.Label(
            text="New rule applies to everyone",
            description="Adds a wildcard rule; the member picker is ignored",
            component=self._wildcard))
        self._user_select = discord.ui.UserSelect(
            custom_id="sel::acl_users",
            placeholder="Members for the new rule…",
            min_values=0, max_values=10)
        self.add_item(discord.ui.Label(
            text="Add a rule — pick members",
            description="Choose who the rule applies to",
            component=self._user_select))
        self._action_group = discord.ui.RadioGroup(
            custom_id="rg::acl_action",
            options=[discord.RadioGroupOption(label="allow", value="allow",
                                              default=True),
                     discord.RadioGroupOption(label="deny", value="deny")],
            required=False)
        self.add_item(discord.ui.Label(
            text="Action",
            component=self._action_group))
        self._remove_select = None
        if rules:
            # required=False: removing is optional. A modal select defaults to
            # required=True, which would block submitting an add-only or
            # enforce-only change until a rule is picked for removal.
            self._remove_select = discord.ui.Select(
                custom_id="sel::acl_remove",
                placeholder="Remove an existing rule…",
                required=False,
                options=[discord.SelectOption(
                    label=f"Rule #{r['rule_order']}",
                    value=str(r["rule_order"]),
                    description=_clip(_rule_line(r, guild), 100))
                    for r in rules])
            self.add_item(discord.ui.Label(
                text="Remove a rule",
                description="Pick an existing rule to delete",
                component=self._remove_select))

    async def on_submit(self, interaction: discord.Interaction):
        lines = []
        enforced_new = bool(self.enforce.value)
        if enforced_new != self.enforce_default:
            await self.panel.cache.acl_set_enforced(self.panel.guild_id, enforced_new)
            lines.append(f"✅ Enforcement {'ON' if enforced_new else 'OFF'}")
        action = self._action_group.value
        if self._wildcard.value and action:
            order = await self.panel.cache.acl_add_rule(
                self.panel.guild_id, [0], action, interaction.user.id)
            lines.append(f"✅ Added rule #{order}: **everyone** → {action}")
        users = list(self._user_select.values or [])
        if users and action:
            for member in users:
                order = await self.panel.cache.acl_add_rule(
                    self.panel.guild_id, [member.id], action,
                    interaction.user.id)
                lines.append(f"✅ Added rule #{order}: **{member.display_name}**"
                             f" → {action}")
        if self._remove_select is not None and self._remove_select.values:
            order = int(self._remove_select.values[0])
            removed = await self.panel.cache.acl_remove_rule(self.panel.guild_id, order)
            lines.append(f"✅ Removed rule #{order}." if removed
                         else f"❌ No rule #{order} — check `!clai-acl list`.")
        await interaction.response.send_message(
            "\n".join(lines) if lines else "Nothing changed.", ephemeral=True)
        await _refresh_panel_message(self.panel)


class _ToolsButton(discord.ui.Button):
    def __init__(self, panel):
        super().__init__(label=f"GLM tools… ({len(_GLM_TOOLS)})",
                         style=discord.ButtonStyle.secondary,
                         custom_id="aiconfig_tools_modal")
        self.panel = panel

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.send_modal(_ToolsModal(self.panel))


class _AclButton(discord.ui.Button):
    def __init__(self, panel):
        super().__init__(label="AI access…",
                         style=discord.ButtonStyle.secondary,
                         custom_id="aiconfig_acl_modal")
        self.panel = panel

    async def callback(self, interaction: discord.Interaction):
        enforced = await self.panel.cache.acl_is_enforced(self.panel.guild_id)
        rules = await self.panel.cache.acl_list_rules(self.panel.guild_id)
        await interaction.response.send_modal(
            _AclModal(self.panel, enforced, rules, interaction.guild))


async def _discover_glm_models(bot, cache, guild_id, scope_id):
    """Best-effort: the model catalog the configured GLM endpoint advertises.

    Returns a list of raw /v1/models entries; empty when the endpoint is
    unreachable or advertises nothing. Reuses the provider's discovery so the
    picker and the context-cap logic stay in sync. Discovery runs against
    `scope_id` (None for server-wide scope) so the catalog offered matches
    the scope the selection will be written to, not a channel override.
    """
    from modules.llm_providers import OpenAIProvider
    base_url = await cache.get_setting(guild_id, scope_id, "glm_base_url")
    # glm_api_key is a GLOBAL setting: set_setting forces channel_id=None,
    # so the guild-scoped lookup below already finds every stored row; a
    # scope-scoped retry can never hit anything it missed.
    api_key = await cache.get_setting(guild_id, None, "glm_api_key")
    provider = OpenAIProvider(bot, base_url=base_url, api_key=api_key)
    await provider.refresh_context_limits(force=True)
    return provider.model_catalog()


def _model_option_desc(model):
    """Short human description for a discovered-model select option (<=100)."""
    bits = []
    name = model.get("name")
    if name and name != model.get("id"):
        bits.append(str(name))
    # Endpoint-supplied numbers may arrive as JSON strings (e.g. "262144");
    # _coerce_int rejects bools, None, non-numeric and overflowing values.
    for field in ("context_length", "max_model_len", "max_prompt_tokens"):
        ctx = _coerce_int(model.get(field))
        if ctx is not None and ctx > 0:
            bits.append(f"{ctx:,} ctx")
            break
    if model.get("availability"):
        bits.append(str(model["availability"]))
    return _clip(" · ".join(bits), 100) if bits else None


class _ModelPickerSelect(discord.ui.Select):
    """One dropdown of the endpoint's advertised models; picking an entry
    writes the bound GLM model setting (answer or compaction)."""

    def __init__(self, panel, models, setting_key, placeholder):
        self.panel = panel
        self.setting_key = setting_key
        current = panel.settings.get(setting_key)
        options = []
        # Entries without an id are unusable, so filter before the cap —
        # Discord caps a select at 25 options. Option values are short
        # index tokens, never the endpoint-supplied model id: Discord caps
        # values at 100 chars, and a longer id would break the whole
        # picker. The token maps back to the full id in the callback.
        self._model_by_token = {}
        # Dedupe by id (first occurrence wins) before the 25-option cap:
        # a repeated id matching the current setting would otherwise
        # produce two default=True options, which the Discord API rejects.
        unique_models = []
        seen_ids = []
        for model in models:
            if not model.get("id") or model["id"] in seen_ids:
                continue
            seen_ids.append(model["id"])
            unique_models.append(model)
        for index, model in enumerate(unique_models[:25]):
            model_id = model["id"]
            token = f"m{index}"
            self._model_by_token[token] = model_id
            options.append(discord.SelectOption(
                label=str(model_id)[:100], value=token,
                description=_model_option_desc(model),
                default=(model_id == current)))
        super().__init__(custom_id=f"aiconfig_modelpick_{setting_key}",
                         placeholder=placeholder, options=options,
                         min_values=1, max_values=1)

    async def callback(self, interaction: discord.Interaction):
        if not self.values:
            await interaction.response.send_message(
                "❌ No model selected. Reopen the picker.",
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none())
            return
        value = self._model_by_token.get(self.values[0])
        if value is None:
            await interaction.response.send_message(
                "❌ That model option is no longer valid. Reopen the picker.",
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none())
            return
        ok, err = await self.panel.cache.set_setting(
            self.panel.guild_id, self.panel.scope_id, self.setting_key, value)
        if not ok:
            await interaction.response.send_message(f"❌ {err}", ephemeral=True)
            return
        self.panel.settings[self.setting_key] = value
        # Confirm against the scope the write actually used (scope_id is
        # None in server scope), not the channel the panel was opened in.
        await interaction.response.send_message(
            _confirm_text(self.setting_key, value, self.panel.scope_id),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none())
        # Keep this picker alive for its sibling dropdown; other open
        # pickers bound to this panel are invalidated by the refresh.
        await _refresh_panel_message(
            self.panel, exclude_view=getattr(self, "view", None))


class _ModelPickerView(discord.ui.LayoutView):
    """Ephemeral picker: one dropdown per GLM model setting, both populated
    from the endpoint's advertised catalog. Each writes its setting on pick."""

    def __init__(self, panel, models):
        super().__init__(timeout=600)
        current = panel.settings.get("glm_model")
        self.add_item(discord.ui.Container(
            discord.ui.TextDisplay("🔎 Pick a GLM model"),
            discord.ui.TextDisplay(
                "From the configured endpoint's catalog. Current answer "
                f"model: `{current or 'unset'}`"),
            discord.ui.ActionRow(_ModelPickerSelect(
                panel, models, "glm_model", "Answer model…")),
            discord.ui.ActionRow(_ModelPickerSelect(
                panel, models, "glm_compact_model", "Compaction model…")),
            accent_color=_ACCENT_IDENTITY))


class _ModelPickerButton(discord.ui.Button):
    """Opens the model picker: discovers the endpoint's catalog, then offers a
    dropdown of the real models. Deferred first so discovery latency can't blow
    the interaction window."""

    def __init__(self, panel):
        super().__init__(label="🔎 Pick model…",
                         style=discord.ButtonStyle.secondary,
                         custom_id="aiconfig_model_picker")
        self.panel = panel

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        try:
            models = await _discover_glm_models(
                getattr(self.panel, "bot", None), self.panel.cache,
                self.panel.guild_id, self.panel.scope_id)
        except Exception:
            # The interaction is already deferred, so it must still be
            # answered — never leave the user with a hanging spinner.
            logger = getattr(getattr(self.panel, "bot", None), "logger", None)
            if logger is not None:
                logger.exception("model picker discovery failed")
            try:
                await interaction.followup.send(
                    "🔎 Model discovery failed — check the bot logs.",
                    ephemeral=True)
            except Exception:
                # Even the fallback answer can fail (e.g. the interaction
                # expired); nothing more can be sent, so swallow it.
                pass
            return
        if not models or not any(m.get("id") for m in models):
            try:
                await interaction.followup.send(
                    "🔎 The configured GLM endpoint didn't advertise a model "
                    "catalog. Check `glm_base_url` / `glm_api_key`, or set the "
                    "model in the GLM model group.", ephemeral=True)
            except Exception:
                pass
            return
        try:
            view = _ModelPickerView(self.panel, models)
            # Track the open picker so a panel rebuild can invalidate it: its
            # selects are bound to this panel object, and a rebuilt panel may
            # have a different scope.
            if not hasattr(self.panel, "_picker_views"):
                self.panel._picker_views = []
            self.panel._picker_views.append(view)
            sent = await interaction.followup.send(view=view, ephemeral=True)
        except Exception:
            # Building/sending the picker can fail on malformed catalog
            # entries; the interaction is already deferred, so answer it
            # instead of leaving a hanging spinner.
            logger = getattr(getattr(self.panel, "bot", None), "logger", None)
            if logger is not None:
                logger.exception("model picker view failed")
            try:
                await interaction.followup.send(
                    "🔎 The model picker couldn't be built — check the bot logs.",
                    ephemeral=True)
            except Exception:
                pass
            return
        # discord.py View does not track its message; capture it so a
        # later invalidation can re-send the picker in disabled form.
        view.message = sent


class _PanelView(discord.ui.LayoutView):
    """The /aiconfig panel: one Components V2 message. Container 1 = identity
    + scope + the two one-tap toggles; Container 2 = the zero-click values
    table; Container 3 = the settings select, the modal entry points, and the
    model picker."""

    def __init__(self, cache, guild_id, channel_id, settings, server_scope=False,
                 bot=None):
        super().__init__(timeout=600)
        self.cache = cache
        self.guild_id = guild_id
        self.channel_id = channel_id
        self.settings = settings
        self.server_scope = server_scope
        self.bot = bot  # for the model-picker discovery; may be None in tests
        self.message = None  # set by the /aiconfig command for live refresh
        self._picker_views = []  # open model-picker views bound to this panel
        self._build()

    def _build(self):
        controls = discord.ui.ActionRow(_ScopeButton(self))
        for key, pretty in _TOGGLES:
            controls.add_item(_ToggleButton(self, key, pretty))
        controls.add_item(_MySettingsButton(self))
        identity = discord.ui.Container(
            discord.ui.TextDisplay(f"AI settings — <#{self.channel_id}>"),
            discord.ui.TextDisplay(
                "Toggles — green = on · grey = off · one tap to flip."),
            controls,
            accent_color=_ACCENT_IDENTITY)
        data = discord.ui.Container(
            discord.ui.TextDisplay(_values_table(self.settings)),
            accent_color=_ACCENT_DATA)
        self.settings_select = _SettingsSelect(self)
        self.tools_button = _ToolsButton(self)
        self.acl_button = _AclButton(self)
        self.model_button = _ModelPickerButton(self)
        edit = discord.ui.Container(
            discord.ui.ActionRow(self.settings_select),
            discord.ui.ActionRow(self.tools_button, self.acl_button,
                                 self.model_button),
            accent_color=_ACCENT_IDENTITY)
        self.add_item(identity)
        self.add_item(discord.ui.Separator())
        self.add_item(data)
        self.add_item(discord.ui.Separator())
        self.add_item(edit)

    async def refresh_acl_button(self):
        """Live state on the entry button: enforcement + rule count."""
        enforced = await self.cache.acl_is_enforced(self.guild_id)
        rules = await self.cache.acl_list_rules(self.guild_id)
        self.acl_button.label = (f"AI access — {'ON' if enforced else 'OFF'}"
                                f" · {len(rules)} rules")

    @property
    def scope_id(self):
        return None if self.server_scope else self.channel_id


class _UserToggleButton(discord.ui.Button):
    """Per-user on/off flip. State is encoded once — by colour: green = on,
    grey = off. Tapping writes the user's OWN override via set_user_setting;
    it never touches the shared channel/server setting."""

    def __init__(self, panel, key, pretty):
        super().__init__(label=pretty, style=self._style(panel, key),
                         custom_id=f"aiconfig_user_toggle_{key}")
        self.panel = panel
        self.key = key
        self.pretty = pretty

    @staticmethod
    def _is_on(panel, key):
        default = SETTINGS_SPEC[key][0]
        return str(panel.effective.get(key, default)).lower() in ("on", "true", "yes", "1")

    @classmethod
    def _style(cls, panel, key):
        return (discord.ButtonStyle.success if cls._is_on(panel, key)
                else discord.ButtonStyle.secondary)

    def _refresh(self):
        self.style = self._style(self.panel, self.key)

    async def callback(self, interaction: discord.Interaction):
        # Re-fetch so the flip is computed against the TRUE current state: the
        # panel can live up to 600s and the channel setting or the user's own
        # override (!mycontext, another panel, an admin) can change underneath.
        self.panel.effective = await self.panel.cache.get_effective_settings(
            self.panel.guild_id, self.panel.channel_id, self.panel.user_id)
        new = "off" if self._is_on(self.panel, self.key) else "on"
        ok, err = await self.panel.cache.set_user_setting(
            self.panel.guild_id, self.panel.user_id, self.key, new)
        if not ok:
            await interaction.response.send_message(f"❌ {err}", ephemeral=True)
            return
        self.panel.effective[self.key] = new
        self._refresh()
        await interaction.response.edit_message(view=self.panel)


class _UserResetButton(discord.ui.Button):
    """Clear the user's personal overrides so they follow the channel setting
    again."""

    def __init__(self, panel):
        super().__init__(label="Follow channel defaults",
                         style=discord.ButtonStyle.secondary,
                         custom_id="aiconfig_user_reset")
        self.panel = panel

    async def callback(self, interaction: discord.Interaction):
        for key, _ in _USER_TOGGLES:
            await self.panel.cache.clear_user_setting(
                self.panel.guild_id, self.panel.user_id, key)
        self.panel.effective = await self.panel.cache.get_effective_settings(
            self.panel.guild_id, self.panel.channel_id, self.panel.user_id)
        for toggle in self.panel.toggles:
            toggle._refresh()
        await interaction.response.edit_message(view=self.panel)


class _BackToAdminButton(discord.ui.Button):
    """Returns a Bot Admin from their personal settings view to the admin
    panel. Only shown when the personal panel is opened by an admin (via the
    admin panel's "My settings" button)."""

    def __init__(self, panel):
        super().__init__(label="Admin settings",
                         style=discord.ButtonStyle.primary,
                         custom_id="aiconfig_user_back")
        self.panel = panel

    async def callback(self, interaction: discord.Interaction):
        settings = await self.panel.cache.get_all_settings(
            self.panel.guild_id, self.panel.channel_id)
        admin_panel = _PanelView(
            self.panel.cache, self.panel.guild_id, self.panel.channel_id,
            settings, bot=getattr(self.panel, "bot", None))
        await admin_panel.refresh_acl_button()
        admin_panel.message = self.panel.message
        await interaction.response.edit_message(view=admin_panel)


class _UserToolsModal(discord.ui.Modal):
    """The per-user GLM tools form: the master enable plus every tool as a
    checkbox, pre-checked from the user's effective state. One submit writes
    the user's personal glm_tools_enabled / glm_tools_disabled overrides —
    never the shared channel settings (issue #295)."""

    def __init__(self, panel):
        super().__init__(title="Your tools")
        self.panel = panel
        disabled = _glm_disabled_tools(panel.effective)
        names = _tool_names()
        half = (len(names) + 1) // 2
        self._groups = []
        enabled = discord.ui.Checkbox(
            custom_id="cb::user_glm_tools_enabled",
            default=str(panel.effective.get("glm_tools_enabled", "on")).lower()
            in ("on", "true", "yes", "1"))
        self.add_item(discord.ui.Label(text="Tools enabled",
                                       description="Master switch for your tool calls",
                                       component=enabled))
        self._enabled = enabled
        for idx, part in enumerate((names[:half], names[half:])):
            group = discord.ui.CheckboxGroup(
                custom_id=f"cbg::user_glm_tools_{idx}",
                required=False,
                min_values=0, max_values=len(part),
                options=[discord.CheckboxGroupOption(
                    label=name,
                    description=_clip(_TOOL_SUMMARIES.get(name, ""), 100),
                    default=(name not in disabled))
                    for name in part])
            self._groups.append(group)
            self.add_item(discord.ui.Label(
                text="Tools — checked = enabled",
                description="Unchecked tools are hidden from the model for you",
                component=group))

    async def on_submit(self, interaction: discord.Interaction):
        checked = set()
        for group in self._groups:
            checked.update(group.values)
        names = _tool_names()
        disabled = sorted(set(names) - checked)
        new_value = ",".join(disabled)
        ok, err = await self.panel.cache.set_user_setting(
            self.panel.guild_id, self.panel.user_id,
            "glm_tools_disabled", new_value)
        if not ok:
            await interaction.response.send_message(f"❌ {err}", ephemeral=True)
            return
        self.panel.effective["glm_tools_disabled"] = new_value
        enabled_new = "on" if self._enabled.value else "off"
        ok2, err2 = await self.panel.cache.set_user_setting(
            self.panel.guild_id, self.panel.user_id,
            "glm_tools_enabled", enabled_new)
        if ok2:
            self.panel.effective["glm_tools_enabled"] = enabled_new
        n_enabled = len(names) - len(disabled)
        lines = [f"✅ Your tools: {n_enabled}/{len(names)} enabled"
                 f" (master {enabled_new})"]
        if not ok2:
            lines.append(f"❌ `glm_tools_enabled`: {err2}")
        await interaction.response.send_message("\n".join(lines), ephemeral=True)


class _UserToolsButton(discord.ui.Button):
    """Opens the per-user tools form from the personal settings panel."""

    def __init__(self, panel):
        super().__init__(label="Tools…",
                         style=discord.ButtonStyle.secondary,
                         custom_id="aiconfig_user_tools")
        self.panel = panel

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.send_modal(_UserToolsModal(self.panel))


class _UserPanelView(discord.ui.LayoutView):
    """The non-admin /aiconfig panel: two personal toggles plus a reset.

    Every write goes through set_user_setting / clear_user_setting, so nothing
    here ever mutates the shared channel or server settings (issue #295)."""

    def __init__(self, cache, guild_id, channel_id, user_id, effective,
                  is_admin=False, bot=None):
        super().__init__(timeout=600)
        self.cache = cache
        self.guild_id = guild_id
        self.channel_id = channel_id
        self.user_id = user_id
        self.effective = effective
        self.is_admin = is_admin
        self.bot = bot
        self.message = None
        self.toggles = []
        self._build()

    def _build(self):
        toggles_row = discord.ui.ActionRow()
        for key, pretty in _USER_TOGGLES:
            toggle = _UserToggleButton(self, key, pretty)
            self.toggles.append(toggle)
            toggles_row.add_item(toggle)
        actions_row = discord.ui.ActionRow(_UserResetButton(self),
                                           _UserToolsButton(self))
        if self.is_admin:
            # An admin opened this from the admin panel; offer the way back.
            actions_row.add_item(_BackToAdminButton(self))
        container = discord.ui.Container(
            discord.ui.TextDisplay("Your AI settings (all channels)"),
            discord.ui.TextDisplay(
                "Green = on · grey = off · tap to flip YOUR personal setting. "
                "These only apply to you."),
            toggles_row,
            actions_row,
            accent_color=_ACCENT_IDENTITY)
        self.add_item(container)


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
        try:
            if await _is_bot_admin(self.bot, interaction.user):
                settings = await self.ai_cache.get_all_settings(interaction.guild.id,
                                                                interaction.channel.id)
                view = _PanelView(self.ai_cache, interaction.guild.id,
                                  interaction.channel.id, settings,
                                  bot=self.bot)
                await view.refresh_acl_button()
                # response.send_message returns an InteractionCallbackResponse (no
                # .edit), so defer and send via followup to hold a real Message we
                # can re-render in place after a modal submit.
                await interaction.response.defer(ephemeral=True)
                view.message = await interaction.followup.send(view=view, ephemeral=True)
                return
            # Non-admin: a personal panel of the settings they may override for
            # themselves. Gated on the server ACL (the first check the AI commands
            # run), not the channel's on/off toggle — the panel is harmless even
            # where AI is toggled off. No access, no panel.
            if not await self.ai_cache.acl_check(interaction.guild.id, interaction.user.id):
                await interaction.response.send_message(
                    "🔒 You don't have access to AI commands. Ask a Bot Admin to run "
                    "`!clai-acl add <your-mention> allow`.", ephemeral=True)
                return
            effective = await self.ai_cache.get_effective_settings(
                interaction.guild.id, interaction.channel.id, interaction.user.id)
            view = _UserPanelView(self.ai_cache, interaction.guild.id,
                                  interaction.channel.id, interaction.user.id, effective)
            await interaction.response.defer(ephemeral=True)
            view.message = await interaction.followup.send(view=view, ephemeral=True)
        except Exception:
            # Never leave the interaction unacknowledged ("The application did
            # not respond"); fall back to a plain error message.
            self.bot.logger.exception("aiconfig panel failed")
            if interaction.response.is_done():
                await interaction.followup.send(
                    "❌ Something went wrong opening the panel.", ephemeral=True)
            else:
                await interaction.response.send_message(
                    "❌ Something went wrong opening the panel.", ephemeral=True)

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