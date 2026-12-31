"""AI Cache module for context compaction.

Manages compaction cache, per-channel settings, and usage logging
in a separate SQLite database (logfiles/ai_cache.db).
"""

import aiosqlite
import os
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS compaction_cache (
    channel_id INTEGER PRIMARY KEY,
    guild_id INTEGER NOT NULL,
    oldest_snowflake INTEGER NOT NULL,
    newest_snowflake INTEGER NOT NULL,
    summary_text TEXT NOT NULL,
    model_used TEXT NOT NULL,
    token_count INTEGER,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    guild_id INTEGER,
    channel_id INTEGER,
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (guild_id, channel_id, key)
);

CREATE TABLE IF NOT EXISTS user_prompts (
    guild_id INTEGER NOT NULL,
    channel_id INTEGER,
    user_id INTEGER NOT NULL,
    prompt TEXT NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (guild_id, channel_id, user_id)
);

CREATE TABLE IF NOT EXISTS usage_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_id INTEGER NOT NULL,
    guild_id INTEGER NOT NULL,
    command TEXT NOT NULL,
    input_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    cost_usd REAL,
    model TEXT NOT NULL,
    timestamp REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS ai_acl (
    guild_id INTEGER NOT NULL,
    rule_order INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    action TEXT NOT NULL DEFAULT 'allow',
    added_by INTEGER,
    added_at REAL NOT NULL,
    PRIMARY KEY (guild_id, rule_order, user_id)
);

CREATE TABLE IF NOT EXISTS ai_acl_config (
    guild_id INTEGER PRIMARY KEY,
    enforced INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS ai_user_settings (
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (guild_id, user_id, key)
);
"""

# Default $/M-token pricing for local GLM models (!glm/!sglm): electricity
# cost on an RTX 4090 (~$2-3/M tokens). Prompt eval is ~4x faster than
# generation, so input is cheaper than output. Override per guild/channel
# with the glm_price_* settings below.
GLM_DEFAULT_PRICING = (0.50, 3.00, 0.0)

# Settings defaults and validation bounds
# key: (default, min, max)  — min/max are None for string settings
# Float bounds (e.g. glm_price_*) mark a setting as float-coerced.
SETTINGS_SPEC = {
    "enabled":            ("on",  None, None),
    "context":            ("on",  None, None),
    "compact_days":       (7,    1,    30),
    "raw_hours":          (6,    1,    48),
    "raw_max_tokens":     (5000, 500,  50000),
    "compact_max_tokens": (2000, 500,  10000),
    "recompact_raw_tokens": (15000, 2000, 100000),
    "search_provider":    ("auto", None, None),
    "search_max_tokens":  (8000, 1000, 50000),
    "max_output_tokens":  (500,  100,  4000),
    "image_lookback":     (10,   0,    50),
    "debug":              ("off", None, None),
    "answer_model":       ("claude-opus-4.6", None, None),
    "compact_model":      ("claude-sonnet-4.5", None, None),
    "max_context_tokens": (20000, 5000, 500000),  # Fallback cap for main context
    "max_compaction_input": (120000, 50000, 200000),  # Max tokens for compaction model input
    "system_prompt":      ("", None, None),
    "brave_api_key":      ("", None, None),
    "github_token":       ("", None, None),
    "glm_enabled":        ("on",  None, None),
    "glm_tools_enabled":  ("on",  None, None),
    "glm_tools_disabled": ("", None, None),
    "glm_max_tool_rounds": (20, 1, 50),
    "glm_show_reasoning": ("off", None, None),
    "glm_base_url":       ("https://llm.00id.net/v1", None, None),
    "glm_model":         ("GLM-4.7-Flash-Q5_K_M.gguf", None, None),
    "glm_compact_model":  ("GLM-4.7-Flash-Q5_K_M.gguf", None, None),  # Optional: GLM model to use for compaction
    "glm_api_key":       ("", None, None),
    "glm_max_output_tokens": (2000, 100, 8000),
    "glm_max_thinking_tokens": (8000, 0, 32000),
    "glm_thinking_backend": ("off", None, None),
    "glm_raw_max_tokens":    (10000, 500, 50000),
    "glm_compact_max_tokens": (4000, 500, 20000),
    "glm_raw_hours":         (6, 1, 168),
    "glm_compact_days":      (7, 1, 30),
    "glm_recompact_raw_tokens": (6000, 500, 50000),
    "glm_max_compaction_input": (40000, 1000, 120000),
    "glm_system_prompt":      ("", None, None),
    "glm_price_input":       (GLM_DEFAULT_PRICING[0], 0.0, 1000.0),
    "glm_price_output":      (GLM_DEFAULT_PRICING[1], 0.0, 1000.0),
    "glm_price_cache":       (GLM_DEFAULT_PRICING[2], 0.0, 1000.0),
}

# Settings that are stored guild-wide (channel_id=NULL), not per-channel
GLOBAL_SETTINGS = {"brave_api_key", "glm_api_key", "github_token"}

# Settings whose values should be hidden in !claiconfig output
SECRET_SETTINGS = {"brave_api_key", "glm_api_key", "github_token"}

# Settings with a fixed set of allowed values; validated and normalized (strip/lower) on store
ENUM_SETTINGS = {"glm_thinking_backend": ("off", "strata"),
                 "search_provider": ("auto", "parallel")}

# Settings a user may override for themselves on top of the guild/channel
# setting (issue #295: per-user light customization, e.g. opting out of
# rolled-up channel history). Deliberately small — these are the knobs a
# single user can meaningfully flip for their own AI commands: personal
# preferences with no shared state, plus which GLM tools the model may call
# (so the history tools can't re-inject the context a user opted out of).
USER_OVERRIDABLE_SETTINGS = {"context", "glm_show_reasoning",
                             "glm_tools_enabled", "glm_tools_disabled"}

SETTINGS_HELP = {
    "enabled":            "Enable/disable !clai and !sclai in this channel (on/off)",
    "context":            "Include channel conversation history as context (on/off)",
    "compact_days":       "How many days of history to summarize (older is discarded)",
    "raw_hours":          "Hours of recent chat kept as raw messages (not summarized)",
    "raw_max_tokens":     "Max tokens for the raw message window — trims oldest if exceeded",
    "compact_max_tokens": "Target size for the compaction summary",
    "recompact_raw_tokens":"Overflow token threshold before re-compaction triggers",
    "search_provider":    "Auto uses Brave/Google. Parallel receives queries. Avoid private data. Anonymous rate limits apply.",
    "search_max_tokens":  "Max tokens for web search results",
    "max_output_tokens":  "Max tokens the bot can generate per response",
    "image_lookback":     "For clai/sclai/glm/sglm: scan this many prior messages plus the command message for images; 0 or context off disables all images",
    "debug":              "Show token debug info to bot admins (on/off)",
    "answer_model":       "Model used for answering questions",
    "compact_model":      "Model used for compaction/summarization",
    "max_context_tokens":  "Maximum tokens for main context window (fallback cap)",
    "max_compaction_input": "Maximum tokens for compaction model input",
    "system_prompt":      "Custom system prompt (replaces default when set)",
    "brave_api_key":      "Brave Search API key for !sclai (global, falls back to Google if unset)",
    "github_token":       "GitHub fine-grained PAT for the !glm file_github_issue tool (global; needs issue access to iamsix/palbot)",
    "glm_enabled":        "Enable/disable !glm command in this channel (on/off)",
    "glm_tools_enabled":  "Master switch: let !glm call any tools at all (on/off)",
    "glm_tools_disabled": "Comma-separated !glm tool names to hide from the model (empty = all enabled)",
    "glm_max_tool_rounds": "Max agentic tool rounds per !glm turn before forcing a final answer",
    "glm_show_reasoning": "Show GLM reasoning content in output (on/off)",
    "glm_base_url":       "Base URL for GLM API (OpenAI-compatible endpoint)",
    "glm_model":          "Model name to use for GLM responses",
    "glm_compact_model":  "Model name to use for GLM compaction/summarization",
    "glm_api_key":        "GLM API key for !glm command (global, required for GLM)",
    "glm_max_output_tokens": "Desired answer allowance per GLM response (default 2000)",
    "glm_max_thinking_tokens": "Thinking allowance per GLM response when glm_thinking_backend is strata (default 8000; 0 disables thinking)",
    "glm_thinking_backend": "Engine extension for thinking controls: off (plain OpenAI-compat, no reasoning fields) or strata (verified thinking-budget support)",
    "glm_raw_max_tokens":    "Max tokens for raw (recent) messages in GLM context (default 10000)",
    "glm_compact_max_tokens": "Max tokens for compacted summary in GLM context (default 4000)",
    "glm_raw_hours":         "Hours of recent messages to keep raw for GLM (default 6)",
    "glm_compact_days":      "Days of history to include in GLM compaction (default 7)",
    "glm_recompact_raw_tokens": "Overflow token threshold to trigger GLM recompaction (default 6000)",
    "glm_max_compaction_input": "Max tokens to send to GLM for compaction (default 40000, fits 64K context)",
    "glm_system_prompt":      "Custom system prompt for GLM (overrides default; empty = use built-in GLM prompt)",
    "glm_price_input":        "$/M input tokens used to cost !glm/!sglm calls (default 0.50)",
    "glm_price_output":       "$/M output tokens used to cost !glm/!sglm calls (default 3.00)",
    "glm_price_cache":        "$/M cache-read tokens used to cost !glm/!sglm calls (default 0.00)",
}

# Hardcoded model pricing: (input $/M tokens, output $/M tokens, cache_read $/M tokens)
MODEL_PRICING = {
    "claude-opus-4.6":    (5.0,  25.0, 0.50),
    "claude-sonnet-4.5":  (3.0,  15.0, 0.30),
}
DEFAULT_PRICING = (10.0, 30.0, 1.0)


def _is_float_setting(spec_entry) -> bool:
    """True if a SETTINGS_SPEC entry uses float bounds (e.g. glm_price_*)."""
    return any(isinstance(v, float) for v in spec_entry)


def glm_pricing_from_settings(settings: dict) -> tuple[float, float, float]:
    """Resolve configured (input, output, cache-read) $/M-token pricing for
    GLM calls from a resolved settings dict (AICache.get_all_settings).
    Unset or invalid values fall back to GLM_DEFAULT_PRICING.
    """
    def _num(key: str, default: float) -> float:
        try:
            return float(settings.get(key, default))
        except (TypeError, ValueError):
            return default

    return (
        _num("glm_price_input", GLM_DEFAULT_PRICING[0]),
        _num("glm_price_output", GLM_DEFAULT_PRICING[1]),
        _num("glm_price_cache", GLM_DEFAULT_PRICING[2]),
    )


def estimate_tokens(text: str) -> int:
    """Rough token count heuristic."""
    return int(len(text) / 4)


def calculate_cost(model: str, input_tokens: int, output_tokens: int,
                   cached_tokens: int = 0, pricing: tuple | None = None) -> float:
    """Calculate USD cost for an API call.
    cached_tokens are subtracted from input_tokens and charged at the
    discounted cache-read rate instead of the full input rate.
    pricing: optional (input, output, cache-read) $/M-token override (e.g.
    configured GLM rates); when omitted, rates are selected by model name.
    """
    if pricing is None:
        pricing = MODEL_PRICING.get(model, DEFAULT_PRICING)
    price_in, price_out, price_cache = pricing
    uncached_in = max(0, input_tokens - cached_tokens)
    return (uncached_in * price_in + cached_tokens * price_cache +
            output_tokens * price_out) / 1_000_000


class AICache:
    """Async helper for compaction cache, settings, and usage logging."""

    def __init__(self, logdir: str = "logfiles"):
        self.logdir = logdir
        self.db_path = os.path.join(logdir, "ai_cache.db")
        self._db = None

    async def get_db(self) -> aiosqlite.Connection:
        if self._db is None:
            os.makedirs(self.logdir, exist_ok=True)
            self._db = await aiosqlite.connect(self.db_path)
            self._db.row_factory = aiosqlite.Row
            await self._db.executescript(SCHEMA)
            await self._db.commit()
            await self._migrate_costs()
            await self._reset_legacy_acl()
        return self._db

    async def close(self):
        if self._db is not None:
            await self._db.close()
            self._db = None

    async def _migrate_costs(self):
        """One-time migration: recalculate cost_usd using current MODEL_PRICING.
        Fixes rows written with old Opus $15/$75 pricing (now $5/$25).
        Runs once then marks itself done via a schema version table."""
        db = self._db
        await db.execute(
            "CREATE TABLE IF NOT EXISTS migrations (name TEXT PRIMARY KEY)")
        await db.commit()
        cursor = await db.execute(
            "SELECT 1 FROM migrations WHERE name = 'recalc_costs_v1'")
        if await cursor.fetchone():
            return  # Already migrated

        cursor = await db.execute(
            "SELECT id, model, input_tokens, output_tokens FROM usage_log")
        rows = await cursor.fetchall()
        for row in rows:
            new_cost = calculate_cost(row["model"], row["input_tokens"],
                                      row["output_tokens"])
            await db.execute(
                "UPDATE usage_log SET cost_usd = ? WHERE id = ?",
                [new_cost, row["id"]])
        await db.execute(
            "INSERT INTO migrations (name) VALUES ('recalc_costs_v1')")
        await db.commit()

    async def _reset_legacy_acl(self):
        """Drop a pre-rules ai_acl table so the ACL starts empty.

        Installs that predate the router-style rules have the old shape
        (guild_id, user_id, allowed), whose PRIMARY KEY (guild_id, user_id)
        can't even express a user in two rules. CREATE TABLE IF NOT EXISTS is
        a no-op on an existing table, so a column add won't fix it. There is
        no data migration: the legacy table is dropped and SCHEMA recreates it
        empty, so every guild's rule list starts with no rules and no default
        deny. An empty list fails open (everyone allowed) under acl_check, and
        an unenforced guild is unaffected either way. The check is self-guarding
        (the recreated table has rule_order), so it never runs twice.
        """
        db = self._db
        cursor = await db.execute("PRAGMA table_info(ai_acl)")
        cols = {row[1] for row in await cursor.fetchall()}
        if cols and "rule_order" not in cols:
            await db.execute("DROP TABLE ai_acl")
            await db.executescript(SCHEMA)  # recreate ai_acl empty, new shape
            await db.commit()

    # ── Cache CRUD ──────────────────────────────────────────────

    async def get_cache(self, channel_id: int):
        """Return cache row as dict, or None."""
        db = await self.get_db()
        cursor = await db.execute(
            "SELECT * FROM compaction_cache WHERE channel_id = ?",
            [channel_id],
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        return dict(row)

    async def set_cache(self, channel_id: int, guild_id: int,
                        oldest_snowflake: int, newest_snowflake: int,
                        summary_text: str, model_used: str,
                        token_count: int | None = None):
        """Insert or replace a compaction cache entry."""
        db = await self.get_db()
        now = time.time()
        if token_count is None:
            token_count = estimate_tokens(summary_text)
        await db.execute(
            """INSERT OR REPLACE INTO compaction_cache
               (channel_id, guild_id, oldest_snowflake, newest_snowflake,
                summary_text, model_used, token_count, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [channel_id, guild_id, oldest_snowflake, newest_snowflake,
             summary_text, model_used, token_count, now, now],
        )
        await db.commit()

    async def delete_cache(self, channel_id: int):
        """Delete cache for a single channel."""
        db = await self.get_db()
        await db.execute(
            "DELETE FROM compaction_cache WHERE channel_id = ?",
            [channel_id],
        )
        await db.commit()

    async def delete_guild_caches(self, guild_id: int):
        """Delete all caches for a guild."""
        db = await self.get_db()
        await db.execute(
            "DELETE FROM compaction_cache WHERE guild_id = ?",
            [guild_id],
        )
        await db.commit()

    async def list_caches(self, guild_id: int):
        """Return all cache entries for a guild."""
        db = await self.get_db()
        cursor = await db.execute(
            "SELECT * FROM compaction_cache WHERE guild_id = ? ORDER BY updated_at DESC",
            [guild_id],
        )
        rows = await cursor.fetchall()
        return [dict(r) for r in rows]

    # ── Settings CRUD ───────────────────────────────────────────

    async def get_setting(self, guild_id: int, channel_id: int | None, key: str):
        """Get a setting value with channel→guild fallback.

        Returns the Python-typed value (int/float/str) or the default.
        """
        if key not in SETTINGS_SPEC:
            return None

        db = await self.get_db()
        default_val = SETTINGS_SPEC[key][0]

        # Try channel-specific first
        if channel_id is not None:
            cursor = await db.execute(
                "SELECT value FROM settings WHERE guild_id = ? AND channel_id = ? AND key = ?",
                [guild_id, channel_id, key],
            )
            row = await cursor.fetchone()
            if row is not None:
                return self._cast_setting(key, row["value"])

        # Fallback to guild-wide (channel_id IS NULL)
        cursor = await db.execute(
            "SELECT value FROM settings WHERE guild_id = ? AND channel_id IS NULL AND key = ?",
            [guild_id, key],
        )
        row = await cursor.fetchone()
        if row is not None:
            return self._cast_setting(key, row["value"])

        return default_val

    async def set_setting(self, guild_id: int, channel_id: int | None, key: str, value):
        """Validate and store a setting. Returns (success, error_msg)."""
        if key not in SETTINGS_SPEC:
            return False, f"Unknown setting `{key}`. Valid: {', '.join(SETTINGS_SPEC.keys())}"

        # Global settings are always stored guild-wide
        if key in GLOBAL_SETTINGS:
            channel_id = None

        default_val, min_val, max_val = SETTINGS_SPEC[key]

        # Validate
        ok, err, value = self._validate_setting_value(key, value)
        if not ok:
            return False, err

        db = await self.get_db()
        # DELETE + INSERT instead of INSERT OR REPLACE because
        # PRIMARY KEY (guild_id, channel_id, key) doesn't match on
        # NULL channel_id (NULL != NULL in SQL), causing duplicates
        # for global settings.
        if channel_id is None:
            await db.execute(
                "DELETE FROM settings WHERE guild_id = ? AND channel_id IS NULL AND key = ?",
                [guild_id, key],
            )
        else:
            await db.execute(
                "DELETE FROM settings WHERE guild_id = ? AND channel_id = ? AND key = ?",
                [guild_id, channel_id, key],
            )
        await db.execute(
            """INSERT INTO settings (guild_id, channel_id, key, value, updated_at)
               VALUES (?, ?, ?, ?, ?)""",
            [guild_id, channel_id, key, str(value), time.time()],
        )
        await db.commit()
        return True, None

    def _validate_setting_value(self, key: str, value):
        """Validate and normalize a setting value against SETTINGS_SPEC.

        Returns (ok, error_msg, normalized_value). Shared by set_setting and
        set_user_setting so both tiers validate identically.
        """
        default_val, min_val, max_val = SETTINGS_SPEC[key]
        if min_val is not None and max_val is not None:
            # Numeric setting (float bounds mark a float setting, e.g. glm_price_*)
            if _is_float_setting((default_val, min_val, max_val)):
                try:
                    value = float(value)
                except (ValueError, TypeError):
                    return False, f"`{key}` must be a number.", value
            else:
                try:
                    value = int(value)
                except (ValueError, TypeError):
                    return False, f"`{key}` must be an integer.", value
            if value < min_val or value > max_val:
                return False, f"`{key}` must be between {min_val} and {max_val}.", value
        else:
            # String setting; enum settings are validated and normalized
            value = str(value)
            if key in ENUM_SETTINGS:
                value = value.strip().lower()
                if value not in ENUM_SETTINGS[key]:
                    return False, f"`{key}` must be one of: {', '.join(ENUM_SETTINGS[key])}.", value
        return True, None, value

    async def get_all_settings(self, guild_id: int, channel_id: int | None = None):
        """Return dict of all effective settings for a channel."""
        result = {}
        for key in SETTINGS_SPEC:
            result[key] = await self.get_setting(guild_id, channel_id, key)
        return result

    # ── Per-user settings overrides ─────────────────────────────

    async def get_user_setting(self, guild_id: int, user_id: int, key: str):
        """Get a user's personal override for a setting. None if unset."""
        if key not in SETTINGS_SPEC:
            return None
        db = await self.get_db()
        cursor = await db.execute(
            "SELECT value FROM ai_user_settings WHERE guild_id = ? AND user_id = ? AND key = ?",
            [guild_id, user_id, key])
        row = await cursor.fetchone()
        if row is None:
            return None
        return self._cast_setting(key, row["value"])

    async def set_user_setting(self, guild_id: int, user_id: int, key: str, value):
        """Store a user's personal override. Returns (success, error_msg)."""
        if key not in SETTINGS_SPEC:
            return False, (f"Unknown setting `{key}`. User-overridable: "
                           f"{', '.join(sorted(USER_OVERRIDABLE_SETTINGS))}")
        if key not in USER_OVERRIDABLE_SETTINGS:
            return False, f"`{key}` is not user-overridable."
        ok, err, value = self._validate_setting_value(key, value)
        if not ok:
            return False, err
        db = await self.get_db()
        # PK (guild_id, user_id, key) has no NULLs, so INSERT OR REPLACE is safe
        # here (unlike the settings table's NULL channel_id).
        await db.execute(
            """INSERT OR REPLACE INTO ai_user_settings
               (guild_id, user_id, key, value, updated_at)
               VALUES (?, ?, ?, ?, ?)""",
            [guild_id, user_id, key, str(value), time.time()])
        await db.commit()
        return True, None

    async def clear_user_setting(self, guild_id: int, user_id: int, key: str):
        """Remove a user's personal override so they follow the channel setting."""
        db = await self.get_db()
        await db.execute(
            "DELETE FROM ai_user_settings WHERE guild_id = ? AND user_id = ? AND key = ?",
            [guild_id, user_id, key])
        await db.commit()

    async def get_effective_settings(self, guild_id: int, channel_id: int | None, user_id: int):
        """Channel settings with the user's personal overrides layered on top.

        Only keys in USER_OVERRIDABLE_SETTINGS can differ from
        get_all_settings; everything else is identical.
        """
        settings = await self.get_all_settings(guild_id, channel_id)
        for key in USER_OVERRIDABLE_SETTINGS:
            override = await self.get_user_setting(guild_id, user_id, key)
            if override is not None:
                settings[key] = override
        return settings

    def _cast_setting(self, key: str, raw: str):
        """Cast a raw setting value to the correct type."""
        default_val, min_val, max_val = SETTINGS_SPEC[key]
        if min_val is not None:
            try:
                if _is_float_setting((default_val, min_val, max_val)):
                    return float(raw)
                return int(raw)
            except (ValueError, TypeError):
                return default_val
        return raw

    # ── User Prompts CRUD ──────────────────────────────────────

    async def get_user_prompt(self, guild_id: int, channel_id: int | None, user_id: int) -> str | None:
        """Get a user-specific system prompt for a channel. Returns None if unset."""
        db = await self.get_db()
        # Try channel-specific first
        if channel_id is not None:
            cursor = await db.execute(
                "SELECT prompt FROM user_prompts WHERE guild_id = ? AND channel_id = ? AND user_id = ?",
                [guild_id, channel_id, user_id])
            row = await cursor.fetchone()
            if row:
                return row["prompt"]
        # Fallback to guild-wide
        cursor = await db.execute(
            "SELECT prompt FROM user_prompts WHERE guild_id = ? AND channel_id IS NULL AND user_id = ?",
            [guild_id, user_id])
        row = await cursor.fetchone()
        return row["prompt"] if row else None

    async def set_user_prompt(self, guild_id: int, channel_id: int | None, user_id: int, prompt: str):
        """Set a per-user system prompt."""
        db = await self.get_db()
        if channel_id is None:
            await db.execute(
                "DELETE FROM user_prompts WHERE guild_id = ? AND channel_id IS NULL AND user_id = ?",
                [guild_id, user_id])
        else:
            await db.execute(
                "DELETE FROM user_prompts WHERE guild_id = ? AND channel_id = ? AND user_id = ?",
                [guild_id, channel_id, user_id])
        await db.execute(
            "INSERT INTO user_prompts (guild_id, channel_id, user_id, prompt, updated_at) VALUES (?, ?, ?, ?, ?)",
            [guild_id, channel_id, user_id, prompt, time.time()])
        await db.commit()

    async def delete_user_prompt(self, guild_id: int, channel_id: int | None, user_id: int):
        """Delete a user-specific system prompt."""
        db = await self.get_db()
        if channel_id is None:
            await db.execute(
                "DELETE FROM user_prompts WHERE guild_id = ? AND channel_id IS NULL AND user_id = ?",
                [guild_id, user_id])
        else:
            await db.execute(
                "DELETE FROM user_prompts WHERE guild_id = ? AND channel_id = ? AND user_id = ?",
                [guild_id, channel_id, user_id])
        await db.commit()

    async def list_user_prompts(self, guild_id: int, channel_id: int | None = None) -> list:
        """List all user prompts for a guild/channel. Returns list of (user_id, prompt, channel_id)."""
        db = await self.get_db()
        if channel_id is not None:
            cursor = await db.execute(
                "SELECT user_id, prompt, channel_id FROM user_prompts WHERE guild_id = ? AND (channel_id = ? OR channel_id IS NULL) ORDER BY channel_id, user_id",
                [guild_id, channel_id])
        else:
            cursor = await db.execute(
                "SELECT user_id, prompt, channel_id FROM user_prompts WHERE guild_id = ? ORDER BY channel_id, user_id",
                [guild_id])
        rows = await cursor.fetchall()
        return [dict(r) for r in rows]

    # ── Usage Logging ───────────────────────────────────────────

    async def log_usage(self, channel_id: int, guild_id: int,
                        command: str, input_tokens: int, output_tokens: int,
                        model: str, cost_usd: float | None = None,
                        cached_tokens: int = 0,
                        pricing: tuple | None = None):
        """Log a single API call. pricing: optional $/M-token rate override."""
        if cost_usd is None:
            cost_usd = calculate_cost(model, input_tokens, output_tokens, cached_tokens,
                                      pricing=pricing)
        db = await self.get_db()
        await db.execute(
            """INSERT INTO usage_log
               (channel_id, guild_id, command, input_tokens, output_tokens,
                cost_usd, model, timestamp)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            [channel_id, guild_id, command, input_tokens, output_tokens,
             cost_usd, model, time.time()],
        )
        await db.commit()

    async def get_stats(self, guild_id: int, channel_id: int | None = None):
        """Aggregate usage stats. Returns dict with 7d and all-time breakdowns.

        Structure: {command: {"7d": {calls, tokens, cost}, "all": {calls, tokens, cost}}}
        """
        db = await self.get_db()
        seven_days_ago = time.time() - 7 * 86400

        channel_filter = ""
        params_all = [guild_id]
        params_7d = [guild_id]
        if channel_id is not None:
            channel_filter = " AND channel_id = ?"
            params_all.append(channel_id)
            params_7d.append(channel_id)
        # timestamp filter goes LAST (after channel filter)
        params_7d.append(seven_days_ago)

        stats = {}
        for period, ts_filter, params in [
            ("all", "", params_all),
            ("7d", " AND timestamp > ?", params_7d),
        ]:
            cursor = await db.execute(
                f"""SELECT command,
                       COUNT(*) as calls,
                       SUM(input_tokens) as total_in,
                       SUM(output_tokens) as total_out,
                       SUM(cost_usd) as total_cost
                   FROM usage_log
                   WHERE guild_id = ?{channel_filter}{ts_filter}
                   GROUP BY command""",
                params,
            )
            rows = await cursor.fetchall()
            for row in rows:
                cmd = row["command"]
                if cmd not in stats:
                    stats[cmd] = {"7d": {"calls": 0, "in": 0, "out": 0, "cost": 0.0},
                                  "all": {"calls": 0, "in": 0, "out": 0, "cost": 0.0}}
                stats[cmd][period] = {
                    "calls": row["calls"] or 0,
                    "in": row["total_in"] or 0,
                    "out": row["total_out"] or 0,
                    "cost": row["total_cost"] or 0.0,
                }

        # Ensure all commands exist in stats even if zero
        for cmd in ("clai", "sclai", "compaction"):
            if cmd not in stats:
                stats[cmd] = {"7d": {"calls": 0, "in": 0, "out": 0, "cost": 0.0},
                              "all": {"calls": 0, "in": 0, "out": 0, "cost": 0.0}}

        return stats

    # ── ACL ─────────────────────────────────────────────────────
    # Router-style ordered rules. Each rule is one or more user IDs (or
    # the wildcard user_id 0, meaning "everyone") plus an allow/deny
    # action. Rules are evaluated in rule_order; the first rule whose
    # target matches the user wins and evaluation stops. With no
    # matching rule the ACL fails open (allow). ai_acl_config.enforced
    # is a global kill switch: when off the rule list is ignored and
    # everyone is allowed.

    ACL_WILDCARD = 0  # user_id sentinel meaning "matches everyone"

    async def acl_is_enforced(self, guild_id: int) -> bool:
        """Check if ACL is enforced for this guild."""
        db = await self.get_db()
        cursor = await db.execute(
            "SELECT enforced FROM ai_acl_config WHERE guild_id = ?",
            [guild_id])
        row = await cursor.fetchone()
        return bool(row and row["enforced"])

    async def acl_set_enforced(self, guild_id: int, enforced: bool):
        """Toggle ACL enforcement for a guild."""
        db = await self.get_db()
        await db.execute(
            """INSERT INTO ai_acl_config (guild_id, enforced)
               VALUES (?, ?) ON CONFLICT(guild_id)
               DO UPDATE SET enforced = excluded.enforced""",
            [guild_id, int(enforced)])
        await db.commit()

    async def acl_check(self, guild_id: int, user_id: int) -> bool:
        """Return True if user is allowed to use AI commands.

        Enforcement off -> always True (kill switch). Otherwise the
        ordered rule list is walked; the first rule matching the user
        (their ID or the wildcard) decides, and no match fails open.
        """
        if not await self.acl_is_enforced(guild_id):
            return True
        db = await self.get_db()
        cursor = await db.execute(
            """SELECT action FROM ai_acl
               WHERE guild_id = ? AND (user_id = ? OR user_id = 0)
               ORDER BY rule_order LIMIT 1""",
            [guild_id, user_id])
        row = await cursor.fetchone()
        if row is None:
            return True  # fail open
        return row["action"] == "allow"

    async def acl_add_rule(self, guild_id: int, user_ids: list, action: str,
                           added_by: int) -> int:
        """Add an ordered ACL rule for one or more users (or the wildcard,
        via user_ids=[0]). Returns the new rule_order."""
        if action not in ("allow", "deny"):
            raise ValueError(f"action must be 'allow' or 'deny', got {action!r}")
        user_ids = list(dict.fromkeys(user_ids))  # dedupe, keep order
        if not user_ids:
            raise ValueError("user_ids must not be empty")
        db = await self.get_db()
        now = time.time()
        # BEGIN IMMEDIATE takes the write lock up front, so the MAX+1
        # allocation and the inserts are one atomic unit — two concurrent
        # adds can't compute the same rule_order and silently merge.
        await db.execute("BEGIN IMMEDIATE")
        try:
            cursor = await db.execute(
                "SELECT COALESCE(MAX(rule_order), 0) + 1 FROM ai_acl "
                "WHERE guild_id = ?",
                [guild_id])
            row = await cursor.fetchone()
            rule_order = row[0]
            for uid in user_ids:
                await db.execute(
                    """INSERT INTO ai_acl (guild_id, rule_order, user_id,
                                           action, added_by, added_at)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    [guild_id, rule_order, uid, action, added_by, now])
            await db.commit()
        except Exception:
            await db.rollback()
            raise
        return rule_order

    async def acl_remove_rule(self, guild_id: int, rule_order: int) -> bool:
        """Remove an ACL rule (all rows sharing its rule_order). Returns True
        if a rule was removed, False if that order didn't exist."""
        db = await self.get_db()
        cursor = await db.execute(
            "DELETE FROM ai_acl WHERE guild_id = ? AND rule_order = ?",
            [guild_id, rule_order])
        await db.commit()
        return cursor.rowcount > 0

    async def acl_list_rules(self, guild_id: int) -> list:
        """List ACL rules in order. Each rule: {rule_order, action,
        wildcard, user_ids}."""
        db = await self.get_db()
        cursor = await db.execute(
            """SELECT rule_order, user_id, action FROM ai_acl
               WHERE guild_id = ? ORDER BY rule_order, user_id""",
            [guild_id])
        rows = await cursor.fetchall()
        rules: dict = {}
        for row in rows:
            order = row["rule_order"]
            if order not in rules:
                rules[order] = {"rule_order": order,
                                "action": row["action"],
                                "wildcard": False, "user_ids": []}
            if row["user_id"] == self.ACL_WILDCARD:
                rules[order]["wildcard"] = True
            else:
                rules[order]["user_ids"].append(row["user_id"])
        return [rules[k] for k in sorted(rules)]


# Dummy setup since it's not a cog but an extra module used by one
async def setup(bot):
    pass
