import aiohttp
import aiosqlite
import asyncio
import base64
import difflib
import io
import json
import os
import platform
import re
import regex
import socket
import time
from datetime import datetime, timezone
from urllib.parse import urljoin
from bs4 import BeautifulSoup
from curl_cffi import CurlOpt
from curl_cffi.requests import AsyncSession as CurlAsyncSession
from discord.ext import commands
from discord.http import Route
import discord
try:
    from PIL import Image
    HAS_PIL = True
except ImportError:
    HAS_PIL = False
from modules.ai_cache import (AICache, SETTINGS_SPEC, SETTINGS_HELP,
                              GLOBAL_SETTINGS, SECRET_SETTINGS,
                              glm_pricing_from_settings)
from modules.llm_providers import CopilotProvider, OpenAIProvider
from modules.context_gatherer import ContextGatherer
from modules import github_issues
from utils.parallel_search import parallel_search

BOT_ADMIN_ROLE = "Bot Admin"

def is_bot_admin():
    """Check: bot owner OR has the Bot Admin role."""
    async def predicate(ctx):
        if await ctx.bot.is_owner(ctx.author):
            return True
        return any(role.name == BOT_ADMIN_ROLE for role in ctx.author.roles)
    return commands.check(predicate)

async def _check_bot_admin(ctx) -> bool:
    """Inline check: bot owner OR has the Bot Admin role."""
    if await ctx.bot.is_owner(ctx.author):
        return True
    # A DM author is a bare discord.User with no .roles (roles live on guild
    # members), so only the owner check can pass there.
    roles = getattr(ctx.author, "roles", None)
    if not roles:
        return False
    return any(role.name == BOT_ADMIN_ROLE for role in roles)


# Cap on how many catalog entries !models lists, so a gateway serving a
# huge catalog can't push the reply past Discord's message-length limit.
_MODELS_REPLY_MAX_LINES = 35
# ...and a character cap on the rendered reply: one very long model name can
# blow Discord's 2000-char limit on its own, entry count aside.
_MODELS_REPLY_MAX_CHARS = 1900


def _format_models_reply(base_url: str, catalog: list, caps: dict) -> str:
    """Plain-text listing of a gateway's advertised models for !models.

    Deliberately markdown-free: the catalog fields come from an arbitrary
    endpoint, so nothing here is safe to treat as Discord formatting.
    """
    if not catalog:
        return (f"🔎 No model catalog advertised at `{base_url}` "
                "(endpoint unreachable, or it serves no /v1/models list).")
    lines = [f"🔎 Models advertised at `{base_url}`:"]
    shown = catalog[:_MODELS_REPLY_MAX_LINES]
    omitted = len(catalog) - len(shown)
    for entry in shown:
        model_id = entry.get("id") or "?"
        name = entry.get("name")
        bits = []
        cap = caps.get(model_id)
        if cap:
            bits.append(f"context {cap:,}")
        availability = entry.get("availability")
        if availability:
            bits.append(str(availability))
        arch = entry.get("architecture")
        if isinstance(arch, dict):
            inputs = arch.get("input_modalities") or []
            if inputs:
                bits.append("input: " + "+".join(str(i) for i in inputs))
        label = f"{model_id} ({name})" if name and name != model_id else model_id
        lines.append("• " + label + ((" · " + " · ".join(bits)) if bits else ""))
    # Drop entries from the tail until the reply fits Discord's limit,
    # counting the dropped ones (plus the entry-count cap) in the notice.
    while len(lines) > 1 and len("\n".join(lines)) > _MODELS_REPLY_MAX_CHARS:
        lines.pop()
        omitted += 1
    if omitted:
        lines.append(f"… and {omitted} more")
    text = "\n".join(lines)
    if len(text) > 2000:  # pathological single line (e.g. a huge base_url)
        text = text[:1999] + "…"
    return text


class _ChannelProxy:
    """Presents a guild channel's id (for settings + history lookup) while
    routing the typing indicator to the DM, so a DM interaction doesn't make
    the bot appear to be typing in the server."""
    __slots__ = ("_guild_channel", "_dm_channel")

    def __init__(self, guild_channel, dm_channel):
        self._guild_channel = guild_channel
        self._dm_channel = dm_channel

    @property
    def id(self):
        return self._guild_channel.id

    def typing(self):
        return self._dm_channel.typing()

    def __getattr__(self, name):
        return getattr(self._guild_channel, name)


class _DMContextShim:
    """Wraps a DM context so the AI commands run as if invoked in the bot's
    single guild. .guild and .channel resolve to that guild and a representative
    channel (settings, ACL, and history all key off them); everything else
    (author, bot, send, reply, message, ...) still targets the DM, so the reply
    is delivered privately."""

    def __init__(self, dm_ctx, guild, channel):
        self._dm = dm_ctx
        self.guild = guild
        self._channel = channel
        self._dm_channel = dm_ctx.channel
        self._channel_proxy = None

    @property
    def channel(self):
        if self._channel_proxy is None:
            if self._channel is not None:
                self._channel_proxy = _ChannelProxy(self._channel, self._dm_channel)
            else:
                self._channel_proxy = self._dm_channel
        return self._channel_proxy

    def __getattr__(self, name):
        return getattr(self._dm, name)


async def resolve_ai_member(guild, query: str):
    """Resolve a mention, snowflake, or unique name to a guild member.

    Returns the member, or None when the query is a mention/ID that isn't
    in the server, or a name that is ambiguous or not in the member cache.
    Lets admins type a name in the ACL tools rather than hunting a snowflake.
    """
    query = (query or "").strip()
    if not query:
        return None
    m = re.fullmatch(r"<@!?(\d{17,20})>", query)
    if m:
        uid = int(m.group(1))
    elif re.fullmatch(r"\d{17,20}", query):
        uid = int(query)
    else:
        uid = None
    if uid is not None:
        try:
            return await guild.fetch_member(uid)
        except Exception:
            return guild.get_member(uid)
    q = query.lower()
    matches = [mem for mem in guild.members
               if mem.name.lower() == q or mem.display_name.lower() == q]
    if len(matches) == 1:
        return matches[0]
    return None  # ambiguous or not found


def render_acl_rules(rules, guild) -> str:
    """Render ACL rules as Discord markdown lines, one per rule.

    Shared by the !clai-acl list output and the /aiconfig ACL card so the two
    surfaces can't drift. `rules` is the list acl_list_rules returns. Names
    resolve live from the guild, and a user who isn't cached (or has left)
    falls back to a mention, which Discord always resolves back to the real
    user, so the list never shows a stale frozen name.
    """
    lines = []
    for rule in rules:
        if rule["wildcard"]:
            target = "**everyone**"
        else:
            names = []
            for uid in rule["user_ids"]:
                user = guild.get_member(uid)
                names.append(user.display_name if user else f"<@{uid}>")
            target = ", ".join(f"**{n}**" for n in names)
        lines.append(f"#{rule['rule_order']}: {target} → {rule['action']}")
    return "\n".join(lines)


_IMAGE_HINT = "\n\nImages from recent chat are included for visual context. Do NOT comment on, describe, or respond to images unless the user is clearly and specifically asking about an image. Focus on the text conversation."

# Tool schemas offered to GLM when glm_tools_enabled is on;
# the loop in _glm_chat_with_tools dispatches by name.
_GLM_WEB_SEARCH_TOOL = {
    "type": "function",
    "function": {
        "name": "web_search",
        "description": "Search the web for current events, facts, or information "
                       "that may be newer than your training. Returns search results "
                       "with titles, URLs, and page content.",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Search query describing what to look up",
                },
            },
            "required": ["query"],
        },
    },
}

_GLM_FETCH_URL_TOOL = {
    "type": "function",
    "function": {
        "name": "fetch_url",
        "description": "Fetch a specific http(s) URL and return its readable page "
                       "text. Use when you need the full content of a known page, "
                       "e.g. one returned by web_search, rather than its snippet.",
        "parameters": {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "The http(s) URL to fetch",
                },
            },
            "required": ["url"],
        },
    },
}

_GLM_SEARCH_HISTORY_TOOL = {
    "type": "function",
    "function": {
        "name": "search_history",
        "description": "Search every message ever sent in this Discord server "
                       "(guild-wide, full history) via Discord's search index. "
                       "Use when the question is about something said or decided "
                       "in the server that may predate the injected context — "
                       "older discussions, exact quotes, or past decisions. "
                       "Returns matching messages with timestamps, authors, and "
                       "channels. For counts/aggregates over the bot's logged "
                       "archive (e.g. 'how often did X mention Y'), prefer "
                       "query_message_log.",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Search terms for message content (Discord "
                                   "search syntax supported, e.g. quoted phrases)",
                },
            },
            "required": ["query"],
        },
    },
}

_GLM_QUERY_LOG_TOOL = {
    "type": "function",
    "function": {
        "name": "query_message_log",
        "description": "Run a read-only SQL query (single SELECT/WITH statement) "
                       "against this server's logged message archive (SQLite). "
                       "Use for counts and aggregates the search tool can't "
                       "express, e.g. 'how many times did user X mention topic Y'. "
                       "Tables: messages(snowflake INTEGER PRIMARY KEY, user_id, "
                       "channel_id, message TEXT, attachments TEXT, reference_id, "
                       "deleted BOOLEAN, ephemeral BOOLEAN); users(user_id INTEGER "
                       "PRIMARY KEY, canon_nick TEXT, is_bot BOOLEAN); "
                       "channels(channel_id INTEGER PRIMARY KEY, guild, name TEXT, "
                       "flags TEXT); message_mentions(snowflake, user_id); "
                       "message_reactions(timestamp, snowflake, user_id, reaction "
                       "TEXT); user_nicks(timestamp, user_id, nick TEXT). "
                       "Message creation time in UTC ms: (snowflake >> 22) + "
                       "1420070400000; for relative ranges ('last year') filter "
                       "snowflake >= ((strftime('%s','now') - <seconds_ago>) * "
                       "1000 - 1420070400000) << 22. When the question names a "
                       "user, prefer WHERE user_id = <id> over canon_nick LIKE — "
                       "mentioned users' IDs are shown in the context, and "
                       "canon_nick is the username at first log (may be stale). "
                       "Filter deleted = 0 for live messages. "
                       "The archive only covers messages sent since the bot "
                       "started logging; use search_history for anything older. "
                       "Results capped at 50 rows; queries time out after 3s.",
        "parameters": {
            "type": "object",
            "properties": {
                "sql": {
                    "type": "string",
                    "description": "A single read-only SQL statement",
                },
            },
            "required": ["sql"],
        },
    },
}

_GLM_USER_ACTIVITY_TOOL = {
    "type": "function",
    "function": {
        "name": "get_user_activity",
        "description": "Resolve a person by name, nickname, or @mention and "
                       "return their activity stats from this server's logged "
                       "message archive: message count, first/last seen, top "
                       "channels, and a recent monthly histogram. Use for "
                       "questions like 'how chatty is X' or 'what does X talk "
                       "about'. Pass a name (e.g. 'racy gravy'), a display "
                       "name, or a user ID/snowflake — the tool resolves "
                       "identities internally (live members plus archive "
                       "nicknames), so do NOT look up user IDs first. If the "
                       "name is ambiguous it returns a candidate list; retry "
                       "with the exact user ID from that list. Archive "
                       "coverage starts when the bot began logging; for older "
                       "history use search_history.",
        "parameters": {
            "type": "object",
            "properties": {
                "who": {
                    "type": "string",
                    "description": "Name, nickname, @mention, or user ID of "
                                   "the person to look up",
                },
            },
            "required": ["who"],
        },
    },
}

_GLM_BOT_LOGS_TOOL = {
    "type": "function",
    "function": {
        "name": "get_bot_logs",
        "description": "Read the tail of the bot's own debug log "
                       "(logfiles/debug.log). Use when someone asks what went "
                       "wrong, what the bot logged, about errors or "
                       "tracebacks, or why a command failed. Returns the most "
                       "recent log records; pass a filter substring to keep "
                       "only matching records.",
        "parameters": {
            "type": "object",
            "properties": {
                "lines": {
                    "type": "integer",
                    "description": "How many recent log records to return "
                                   "(default 100, max 500)",
                },
                "filter": {
                    "type": "string",
                    "description": "Case-insensitive substring; only log "
                                   "records containing it are returned",
                },
            },
        },
    },
}

# Processing indicator for the !glm command: shown on the trigger message
# while context gathering and the tool loop run, cleared when the reply
# lands (or the command fails).
GLM_THINKING_EMOJI = "🤔"


async def _set_glm_thinking_reaction(ctx, on: bool) -> None:
    """Show or clear the processing indicator on the !glm trigger message.

    Best-effort by design: a missing Add Reactions permission (or a DM edge
    case) must never fail the command itself.
    """
    try:
        if on:
            await ctx.message.add_reaction(GLM_THINKING_EMOJI)
        else:
            await ctx.message.remove_reaction(GLM_THINKING_EMOJI, ctx.me)
    except Exception:
        pass


# Custom-emoji mentions only render when written <:name:id> or <a:name:id>.
# The model keeps mangling the colon position (<name:id>, <:@name:id>), which
# Discord shows as literal text, so outgoing replies normalize any
# snowflake-shaped <...:id> token back to a renderable form. Mentions and
# channel/role refs never match (they carry no name:digits pair).
_EMOJI_MENTION_RE = re.compile(
    r"<([@a:]{0,3})([A-Za-z0-9_]{2,32}):(\d{17,20})>")


def _fix_emoji_forms(text: str) -> str:
    """Normalize mangled custom-emoji mention forms in outgoing text."""
    def _repl(m: re.Match) -> str:
        flag = "a" if "a" in m.group(1) else ""
        return f"<{flag}:{m.group(2)}:{m.group(3)}>"

    return _EMOJI_MENTION_RE.sub(_repl, text)


_GLM_RECENT_ERRORS_TOOL = {
    "type": "function",
    "function": {
        "name": "get_recent_errors",
        "description": "Summarize the bot's recent errors without the raw "
                       "log: counts of ERROR/CRITICAL and traceback records "
                       "in the tail of logfiles/debug.log, grouped by "
                       "exception type, newest first. Use when someone asks "
                       "what's broken or what errors the bot has hit lately; "
                       "prefer this over get_bot_logs when you need the "
                       "shape of the problem, not the full log lines.",
        "parameters": {"type": "object", "properties": {}},
    },
}

_GLM_ROLE_INFO_TOOL = {
    "type": "function",
    "function": {
        "name": "get_role_info",
        "description": "Resolve a Discord role in this server by ID or "
                       "<@&...> mention and report its name and basic "
                       "properties (position, member count, mentionable, "
                       "managed, colour). The message archive stores no role "
                       "names, so use this whenever a role mention or role ID "
                       "comes up and the role's name is needed.",
        "parameters": {
            "type": "object",
            "properties": {
                "who": {
                    "type": "string",
                    "description": "Role ID or <@&...> role mention",
                },
            },
            "required": ["who"],
        },
    },
}

_GLM_REACT_TOOL = {
    "type": "function",
    "function": {
        "name": "react_to_message",
        "description": "Attach an emoji reaction to an existing message — "
                       "threads context without adding a new chat bubble. "
                       "Use for light acknowledgments or to react to the "
                       "message being discussed; prefer a normal reply when "
                       "you have something substantive to say. Pass the "
                       "message's snowflake (from the injected context or "
                       "search_history), or omit it to react to the message "
                       "that triggered this command. At most two reactions "
                       "per turn.",
        "parameters": {
            "type": "object",
            "properties": {
                "emoji": {
                    "type": "string",
                    "description": "Unicode emoji, or custom emoji as "
                                   "<:name:id> / name:id",
                },
                "message_id": {
                    "type": "string",
                    "description": "Snowflake of the message to react to; "
                                   "omit to react to the trigger message",
                },
            },
            "required": ["emoji"],
        },
    },
}

_GLM_LIST_EMOJI_TOOL = {
    "type": "function",
    "function": {
        "name": "list_server_emoji",
        "description": "List this server's custom emoji in react-ready "
                       "<:name:id> (or <a:name:id>) form, optionally filtered "
                       "by a substring of the emoji name. Use when you want "
                       "to react with, or quote, a server emoji that has not "
                       "appeared in any message yet.",
        "parameters": {
            "type": "object",
            "properties": {
                "filter": {
                    "type": "string",
                    "description": "Case-insensitive substring to match "
                                   "against emoji names",
                },
            },
        },
    },
}

_GLM_FILE_ISSUE_TOOL = {
    "type": "function",
    "function": {
        "name": "file_github_issue",
        "description": "File a structured bug report as a GitHub issue on "
                       "iamsix/palbot (this bot's own repository). Use when "
                       "the bot itself is broken — a traceback from "
                       "get_bot_logs or get_recent_errors that needs a code "
                       "fix. Filing is deduplicated by error signature: a "
                       "crash that is already reported returns the existing "
                       "issue URL rather than a duplicate. Returns the issue "
                       "URL on success.",
        "parameters": {
            "type": "object",
            "properties": {
                "title": {
                    "type": "string",
                    "description": "One-line symptom, e.g. '!glm fails with "
                                   "AttributeError in copilot.py'",
                },
                "error": {
                    "type": "string",
                    "description": "The verbatim traceback or error text, "
                                   "exactly as logged. Required.",
                },
                "what_happened": {
                    "type": "string",
                    "description": "What the user asked for and what the "
                                   "bot did or said in reply.",
                },
                "repro": {
                    "type": "string",
                    "description": "Steps to reproduce, if known.",
                },
                "suspected_area": {
                    "type": "string",
                    "description": "File and function the traceback points "
                                   "at, if identifiable.",
                },
                "ruled_out": {
                    "type": "string",
                    "description": "Anything already checked or ruled out.",
                },
            },
            "required": ["title", "error"],
        },
    },
}

_GLM_READ_SOURCE_TOOL = {
    "type": "function",
    "function": {
        "name": "read_source",
        "description": "Read a file from the bot's own source checkout "
                       "(the code it is currently running). Use before "
                       "filing a bug with file_github_issue to confirm the "
                       "problem still exists in the current source, or to "
                       "inspect the code path a traceback or log line names. "
                       "Paths are relative to the repo root, e.g. "
                       "'modules/context_gatherer.py'.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "File path relative to the repo root",
                },
                "max_chars": {
                    "type": "integer",
                    "description": "Max characters to return (default 20000, "
                                   "capped at 50000)",
                },
            },
            "required": ["path"],
        },
    },
}

_GLM_TOOLS = [_GLM_WEB_SEARCH_TOOL, _GLM_FETCH_URL_TOOL,
              _GLM_SEARCH_HISTORY_TOOL, _GLM_QUERY_LOG_TOOL,
              _GLM_USER_ACTIVITY_TOOL, _GLM_BOT_LOGS_TOOL,
              _GLM_RECENT_ERRORS_TOOL, _GLM_ROLE_INFO_TOOL,
              _GLM_REACT_TOOL, _GLM_LIST_EMOJI_TOOL,
              _GLM_FILE_ISSUE_TOOL, _GLM_READ_SOURCE_TOOL]


def _glm_disabled_tools(settings: dict) -> set:
    """Names listed in the glm_tools_disabled setting (empty = none)."""
    return {n.strip() for n in
            str(settings.get("glm_tools_disabled", "") or "").split(",")
            if n.strip()}


def _glm_enabled_tools(settings: dict) -> list:
    """Tool schemas minus those named in the glm_tools_disabled setting."""
    disabled = _glm_disabled_tools(settings)
    return [t for t in _GLM_TOOLS if t["function"]["name"] not in disabled]

# Boundary teaching for the tools, appended to the GLM system prompt only when
# tools are enabled — static text, so the cached system prefix stays stable for
# a given channel configuration.
_GLM_TOOLS_GUIDANCE = (
    "\n\nTool guidance: the injected conversation context already includes a "
    "compacted summary of this server's recent history plus recent raw messages. "
    "For messages older than that window, or exact quotes from anywhere in this "
    "server, use search_history. For counts or aggregates over the bot's logged "
    "archive, use query_message_log. For anything about a specific person's "
    "activity in this server, call get_user_activity with their name directly — "
    "it resolves names and nicknames to user IDs internally, so never run a "
    "separate identity lookup first. For current events or anything outside "
    "this server, use web_search and fetch_url. When someone asks what went "
    "wrong, what the bot logged, or why a command failed, call get_bot_logs — "
    "it tails the bot's own debug log (filter with a substring like 'ERROR' "
    "or 'Traceback'); analyze the records it returns before answering. For a "
    "cheap overview of what has been failing lately, call get_recent_errors "
    "— grouped error counts from the same log tail, without the raw lines. "
    "When a role mention (<@&...>) or role ID comes up, call get_role_info "
    "— the message archive stores no role names, so this is the only way to "
    "learn what a role is called. For a light ack or to react to the message "
    "being discussed, use react_to_message (emoji, plus the message's "
    "snowflake or nothing for the trigger message) — but only when a "
    "reaction says more than a reply would. If the server emoji you want has "
    "not appeared in any message, call list_server_emoji first to get its "
    "<:name:id> form. Quote server emoji exactly as <:name:id>, <a:name:id>, "
    "or the :name: shorthand — a malformed <name:id> with no leading colon "
    "renders as literal text. react_to_message also accepts a bare emoji "
    "name and resolves it against the server. "
    "When the bot itself is broken — a traceback from get_bot_logs or "
    "get_recent_errors that needs a code fix — gather the evidence first. "
    "Before filing, confirm the bug is still live: the debug log persists "
    "across redeploys while the source is always current, so a stale log "
    "entry may describe an already-fixed bug. Check the timestamps are "
    "recent and use read_source to confirm the problem still exists in the "
    "current source. Only then call file_github_issue with the verbatim "
    "error text; it returns the new issue URL, or the existing issue if "
    "this crash is already reported. Never file without the actual error "
    "text."
)

# get_bot_logs tool: the bot's own debug log, tailed from the end.
BOT_LOG_PATH = os.path.join("logfiles", "debug.log")
_LOG_TAIL_BYTES = 512 * 1024
_LOG_RESULT_CHARS = 16000
_LOG_RECORD_START = re.compile(r"^\[\d{4}-\d{2}-\d{2}")


def _read_bot_log_records(filter_text: str | None = None) -> tuple[list[str], int]:
    """Return (records, total_scanned) from the tail of the bot's debug log.

    Records are log entries kept whole, so multi-line tracebacks stay intact.
    When filter_text is given, only records containing it (case-insensitive)
    are returned. Only the last 512 KiB is scanned — that is the "recent"
    tail — and the first line of the chunk is dropped when the seek landed
    mid-line.
    """
    if not os.path.exists(BOT_LOG_PATH):
        return [], 0
    with open(BOT_LOG_PATH, "rb") as f:
        f.seek(0, os.SEEK_END)
        size = f.tell()
        start = max(0, size - _LOG_TAIL_BYTES)
        f.seek(start)
        chunk = f.read().decode("utf-8", errors="replace")
    lines = chunk.splitlines()
    if start > 0 and lines:
        lines = lines[1:]
    records: list[list[str]] = []
    for line in lines:
        if not records or _LOG_RECORD_START.match(line):
            records.append([line])
        else:
            records[-1].append(line)
    total = len(records)
    if filter_text:
        needle = filter_text.lower()
        records = [r for r in records if needle in "\n".join(r).lower()]
    return ["\n".join(r) for r in records], total


def _glm_get_bot_logs(args: dict, debug_parts: list, show_debug: bool) -> str:
    """get_bot_logs tool handler: recent debug-log records, optionally filtered."""
    try:
        lines = int(args.get("lines"))
    except (TypeError, ValueError):
        lines = 100
    lines = max(1, min(lines, 500))
    filter_text = str(args.get("filter") or "").strip() or None
    if show_debug:
        if filter_text:
            debug_parts.append(f'tool=get_bot_logs:"{filter_text[:40]}"')
        else:
            debug_parts.append("tool=get_bot_logs:tail")
    records, total = _read_bot_log_records(filter_text)
    if not records:
        if filter_text:
            return (f"No log records matching '{filter_text}' in the recent "
                    f"tail of {BOT_LOG_PATH} ({total} records scanned).")
        return f"{BOT_LOG_PATH} is empty or missing."
    selected = records[-lines:]
    text = "\n".join(selected)
    if len(text) > _LOG_RESULT_CHARS:
        clipped, used = [], 0
        for record in reversed(selected):
            used += len(record) + 1
            if used > _LOG_RESULT_CHARS and clipped:
                break
            clipped.append(record)
        selected = list(reversed(clipped))
        text = "\n".join(selected)
    matched = f" matching '{filter_text}'" if filter_text else ""
    return (f"[{BOT_LOG_PATH}: showing {len(selected)} of {total} records"
            f"{matched}]\n{text}")


# read_source is for the bot's own source code, so it only reads files that
# look like source. .py is the only source type this (Python) bot has; this
# tuple is the single place to widen that if the bot ever grows other source.
_SOURCE_EXTENSIONS = (".py",)


class SSRFBlockedError(Exception):
    """Raised when the fetch SSRF guard refuses a URL: it is internal, or it
    resolves to a private / loopback / link-local / metadata address."""


def _ssrf_resolve_pin(url: str) -> tuple[str, int, str]:
    """Validate `url` with ssrfguard and return (host, port, ip) to pin to.

    ssrfguard resolves the hostname once and checks every returned address
    against its denied-network table (private, loopback, link-local, the cloud
    metadata range, ...). Handing the validated address back lets the caller
    pin the HTTP client to it, so a DNS record that changes between validation
    and connect can't re-point the request at an internal host. Raises
    SSRFBlockedError when the URL or any resolved address is refused.
    """
    from ssrfguard import Policy, resolve, SSRFGuardError
    pol = Policy()
    try:
        target = pol.check_url(url)
        # libcurl parses hex/octal/decimal IP forms (0x7f000001, 0177.0.0.1,
        # 2130706433) as numbers, but ssrfguard's check_url only treats a
        # canonical dotted-quad or IPv6 literal as an address -- it passes the
        # hex forms through as hostnames to DNS-resolve. That divergence would
        # desync the RESOLVE pin key from the host libcurl actually connects to
        # and silently drop the pin, so reject any host that is numeric but not
        # already canonical. (check_url already rejects the decimal/octal/short
        # forms; this closes the hex gap.)
        host = target.host
        if ":" not in host:  # IPv6 literals are bracketed downstream, not here
            try:
                canonical = socket.inet_ntoa(socket.inet_aton(host))
            except OSError:
                canonical = None  # not a numeric IPv4 form (a real hostname)
            if canonical is not None and canonical != host:
                raise SSRFBlockedError(f"non-canonical numeric host {host!r}")
        addresses = resolve(target, policy=pol)
    except (SSRFGuardError, OSError) as e:
        # SSRFGuardError: internal/blocked address or bad scheme/port.
        # OSError (gaierror): the hostname did not resolve. Both mean "this
        # URL can't be proven public", so fail closed rather than letting a
        # raw socket error escape the tool loop.
        raise SSRFBlockedError(str(e)) from e
    if not addresses:
        raise SSRFBlockedError(f"no resolvable address for {url}")
    # Prefer a dotted-quad answer: the CURLOPT_RESOLVE pin is unambiguous with
    # an IPv4 address, and IPv4 is the common case inside a container.
    pinned = next((a for a in addresses if a.family.name == "AF_INET"),
                  addresses[0])
    return pinned.hostname, pinned.port, str(pinned.ip)


def _glm_read_source(args: dict, debug_parts: list, show_debug: bool) -> str:
    """read_source tool handler: read a file from the bot's own source.

    Lets the model confirm a bug still exists in the current source before
    filing an issue. Paths are relative to the repo root (the bot's cwd);
    traversal outside it is refused, only source-file types are readable,
    and the result is size-capped.
    """
    path = str(args.get("path") or "").strip()
    if not path:
        return "Error: read_source needs a file path (relative to the repo root)."
    try:
        max_chars = int(args.get("max_chars") or 20000)
    except (TypeError, ValueError):
        max_chars = 20000
    max_chars = max(1000, min(max_chars, 50000))
    root = os.path.realpath(os.getcwd())
    rel = path.lstrip("/\\").replace("\\", "/")
    target = os.path.realpath(os.path.join(root, rel))
    if target != root and not target.startswith(root + os.sep):
        if show_debug:
            debug_parts.append("tool=read_source:outside_repo")
        return "Error: path must stay inside the bot's repo."
    # Only source-file types are readable. This is what keeps the runtime
    # data out for good: logfiles/ai_cache.db (the API keys), the guild
    # .sqlite archives, and debug.log are all non-source types, so they
    # can't reach the model's context wherever they live.
    if os.path.splitext(target)[1].lower() not in _SOURCE_EXTENSIONS:
        if show_debug:
            debug_parts.append("tool=read_source:not_source_type")
        return ("Error: read_source only reads source files ("
                + "/".join(_SOURCE_EXTENSIONS) + f"); '{path}' is not one.")
    # config/ is the one place a .py file is NOT safe to read: the real
    # config.py (gitignored, unlike the committed .example) holds the
    # Discord token and the API keys in plaintext.
    config_dir = os.path.realpath(os.path.join(root, "config"))
    if target == config_dir or target.startswith(config_dir + os.sep):
        if show_debug:
            debug_parts.append("tool=read_source:config_denied")
        return ("Error: config/ is off-limits to read_source "
                "(it holds the bot's secrets).")
    if show_debug:
        debug_parts.append(f'tool=read_source:"{path[:60]}"')
    if not os.path.isfile(target):
        return f"Error: no such file: {path}"
    try:
        with open(target, "r", encoding="utf-8", errors="replace") as f:
            content = f.read(max_chars + 1)
    except OSError as e:
        return f"Error: could not read {path}: {e}"
    truncated = len(content) > max_chars
    content = content[:max_chars]
    header = (f"[{path} — {len(content)} chars"
              + (", truncated]" if truncated else "]"))
    return header + "\n" + content


# get_recent_errors tool: a grouped, context-cheap view of what's been
# failing, built from the same log tail get_bot_logs reads.
_ERROR_LEVEL_RE = re.compile(r"^\[[^\]]+\]\s+(ERROR|CRITICAL)\s")
_TRACEBACK_MARK = "Traceback (most recent call last):"
_LOG_LOC_RE = re.compile(r"^\[[^\]]+\]\s*")


def _is_error_record(record: str) -> bool:
    return bool(_ERROR_LEVEL_RE.match(record)) or _TRACEBACK_MARK in record


def _classify_error_record(record: str) -> tuple[str, str]:
    """Return (group_key, detail) for an error-looking log record.

    group_key is the exception type for tracebacks, else the ERROR record's
    message prefix; detail is the line shown in summaries.
    """
    if _TRACEBACK_MARK in record:
        detail = ""
        for line in record.splitlines():
            if line and not line[0].isspace():
                detail = line  # last non-indented line: the exception line
        return (detail.split(":", 1)[0].strip() or "error", detail)
    parts = record.split("] ", 2)
    message = _LOG_LOC_RE.sub("", parts[2]) if len(parts) == 3 else record
    return (message.split(":", 1)[0].strip()[:60] or "error", message)


def _group_recent_errors(max_groups: int = 8) -> tuple[list, int]:
    """Return ([(group_key, count, latest_ts, latest_detail)], n_error_records)
    for error/traceback records in the recent log tail, newest first."""
    records, _total = _read_bot_log_records(None)
    groups: dict[str, list] = {}
    order: list[str] = []
    n_errors = 0
    for record in reversed(records):
        if not _is_error_record(record):
            continue
        n_errors += 1
        key, detail = _classify_error_record(record)
        ts = record[1:20]
        if key not in groups:
            groups[key] = [0, ts, detail]
            order.append(key)
        groups[key][0] += 1
    ranked = list(order)
    # Newest group first: by latest timestamp, ties broken by count.
    ranked.sort(key=lambda k: (groups[k][1], groups[k][0]), reverse=True)
    summary = [(k, groups[k][0], groups[k][1], groups[k][2])
               for k in ranked[:max_groups]]
    return summary, n_errors


def _summarize_recent_errors(max_groups: int = 8) -> str:
    """Format _group_recent_errors for the LLM tool loop."""
    summary, n_errors = _group_recent_errors(max_groups)
    if not n_errors:
        return (f"No ERROR/CRITICAL or traceback records in the recent tail "
                f"of {BOT_LOG_PATH}.")
    lines = [f"[{BOT_LOG_PATH} tail: {n_errors} error/traceback records, "
             f"{len(summary)} type(s) shown]"]
    for key, count, ts, detail in summary:
        lines.append(f"{key} ({count}x, latest {ts}): {detail[:200]}")
    return "\n".join(lines)


def _glm_get_recent_errors(args: dict, debug_parts: list,
                           show_debug: bool) -> str:
    """get_recent_errors tool handler: grouped error summary of the log tail."""
    if show_debug:
        debug_parts.append("tool=get_recent_errors")
    return _summarize_recent_errors()

class Copilot(commands.Cog):
    DISCORD_EPOCH = 1420070400000  # Jan 1, 2015 in ms

    def __init__(self, bot):
        self.bot = bot
        self.ai_cache = AICache()
        self.provider = CopilotProvider(bot)
        self.glm_provider = OpenAIProvider(bot)
        self.context_gatherer = ContextGatherer(bot, self.ai_cache, self.provider)
        # Compaction budgets the GLM model against the gateway-advertised cap.
        self.context_gatherer.glm_provider = self.glm_provider

    def cog_unload(self):
        asyncio.ensure_future(self.ai_cache.close())

    async def get_provider_auth(self):
        """Get authentication from provider.

        Returns tuple of (token, base_url) or raises on failure.
        """
        return await self.provider.get_auth()

    IMAGE_CONTENT_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp"}
    IMAGE_URL_PATTERN = re.compile(r'https?://\S+', re.IGNORECASE)
    MAX_IMAGE_BYTES = 3_500_000  # ~3.5MB raw; base64 is ~33% larger → ~4.7MB (API limit ~5MB)
    MAX_IMAGE_DIMENSION = 2048   # max width or height in pixels

    @staticmethod
    def _downscale_image(data: bytes, max_bytes: int, max_dim: int) -> tuple[bytes, str]:
        """Downscale image if too large. Returns (bytes, mime_type).

        Converts to JPEG for efficiency. Progressively reduces size until
        it fits within max_bytes.
        """
        img = Image.open(io.BytesIO(data))

        # Convert to RGB (handles RGBA PNGs, palette images, etc.)
        if img.mode in ("RGBA", "P", "LA"):
            bg = Image.new("RGB", img.size, (255, 255, 255))
            if img.mode == "P":
                img = img.convert("RGBA")
            bg.paste(img, mask=img.split()[-1] if img.mode == "RGBA" else None)
            img = bg
        elif img.mode != "RGB":
            img = img.convert("RGB")

        # Downscale if dimensions exceed max
        w, h = img.size
        if w > max_dim or h > max_dim:
            ratio = min(max_dim / w, max_dim / h)
            img = img.resize((int(w * ratio), int(h * ratio)), Image.LANCZOS)

        # Encode as JPEG, reduce quality until it fits
        for quality in (85, 70, 50, 30):
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=quality, optimize=True)
            result = buf.getvalue()
            if len(result) <= max_bytes:
                return result, "image/jpeg"

        # Last resort: shrink dimensions further
        w, h = img.size
        for scale in (0.5, 0.25):
            small = img.resize((int(w * scale), int(h * scale)), Image.LANCZOS)
            buf = io.BytesIO()
            small.save(buf, format="JPEG", quality=50, optimize=True)
            result = buf.getvalue()
            if len(result) <= max_bytes:
                return result, "image/jpeg"

        # Give up and return whatever we have
        return result, "image/jpeg"

    async def _download_url(self, url: str, probe: bool = False) -> tuple[bytes | None, str | None]:
        """Download an image URL and return (bytes, mime_type) or (None, None).

        When probe=True, checks content-type and sniffs the first bytes
        before downloading the full body. Use for URLs found in message
        text where we don't know if they're images.
        """
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                    if resp.status != 200:
                        return None, None
                    if probe:
                        # Check content-length before downloading
                        cl = resp.content_length
                        if cl and cl > 20_000_000:
                            return None, None
                        # Check content-type hint (but don't trust it blindly)
                        ct = resp.content_type or ""
                        ct_clean = ct.split(";")[0].strip()
                        if ct_clean and not ct_clean.startswith("image/") and ct_clean != "application/octet-stream":
                            # Content-type says non-image — read first 16 bytes
                            # and check magic bytes as final arbiter
                            head = await resp.content.read(16)
                            if not ContextGatherer._sniff_mime(head):
                                return None, None
                            # Magic bytes say it IS an image despite content-type
                            data = head + await resp.content.read()
                        else:
                            data = await resp.read()
                    else:
                        cl = resp.content_length
                        if cl and cl > 20_000_000:
                            return None, None
                        data = await resp.read()
                    if len(data) < 100:  # too small to be a real image
                        return None, None
                    mime = ContextGatherer._sniff_mime(data)
                    if not mime:
                        ct = resp.content_type or ""
                        ct_clean = ct.split(";")[0].strip()
                        if ct_clean in ContextGatherer.IMAGE_CONTENT_TYPES:
                            mime = ct_clean
                    if not mime:
                        return None, None
                    return data, mime
        except Exception:
            return None, None

    def _process_image_bytes(self, img_bytes: bytes, mime: str) -> tuple[bytes, str]:
        """Downscale if needed, convert GIFs to JPEG, return (bytes, mime)."""
        needs_convert = len(img_bytes) > self.MAX_IMAGE_BYTES or mime == "image/gif"
        if needs_convert and HAS_PIL:
            img_bytes, mime = self._downscale_image(
                img_bytes, self.MAX_IMAGE_BYTES, self.MAX_IMAGE_DIMENSION)
        return img_bytes, mime

    async def _collect_recent_images(self, ctx, lookback: int) -> list:
        """Scan the last `lookback` messages for image attachments and embeds.

        Returns list of {"url": data_uri, "sender": name, "filename": name, "tokens": estimate}
        dicts, oldest first.  Skips images that fail to download.
        """
        if lookback <= 0:
            return []

        images = []
        self._img_diag = []  # diagnostics for debug output
        self._img_tokens = 0  # estimated image token cost

        async def _add_from_message(msg):
            # Direct attachments
            for att in msg.attachments:
                ct = att.content_type or ""
                if ct.split(";")[0].strip() in ContextGatherer.IMAGE_CONTENT_TYPES:
                    try:
                        img_bytes = await att.read()
                        mime = ContextGatherer._sniff_mime(img_bytes) or ct.split(";")[0].strip()
                        img_bytes, mime = self._process_image_bytes(img_bytes, mime)
                        image_tokens = self.context_gatherer._estimate_image_tokens(img_bytes)
                        self._img_tokens += image_tokens
                        b64 = base64.b64encode(img_bytes).decode("ascii")
                        images.append({
                            "url": f"data:{mime};base64,{b64}",
                            "sender": msg.author.display_name,
                            "filename": att.filename,
                            "tokens": image_tokens,
                        })
                    except Exception:
                        continue

            # Embed images (link previews, etc.)
            embed_urls = set()  # track URLs already handled by embeds
            for embed in msg.embeds:
                self._img_diag.append(f"embed:{embed.type}({'img' if embed.image else ''}{'thumb' if embed.thumbnail else ''})")
                for img_obj in (embed.image, embed.thumbnail):
                    if not img_obj:
                        continue
                    # Prefer Discord's proxy URL (works reliably) over original
                    img_url = getattr(img_obj, 'proxy_url', None) or img_obj.url
                    if not img_url or not img_url.startswith("http"):
                        continue
                    try:
                        img_bytes, mime = await self._download_url(img_url)
                        if img_bytes and mime:
                            img_bytes, mime = self._process_image_bytes(img_bytes, mime)
                            image_tokens = self.context_gatherer._estimate_image_tokens(img_bytes)
                            self._img_tokens += image_tokens
                            b64 = base64.b64encode(img_bytes).decode("ascii")
                            images.append({
                                "url": f"data:{mime};base64,{b64}",
                                "sender": msg.author.display_name,
                                "filename": (img_obj.url or img_url).split("/")[-1].split("?")[0] or "embed",
                                "tokens": image_tokens,
                            })
                            # Track both URLs so we don't re-download from text
                            if img_obj.url:
                                embed_urls.add(img_obj.url)
                            if getattr(img_obj, 'proxy_url', None):
                                embed_urls.add(img_obj.proxy_url)
                            break  # one image per embed is enough
                    except Exception:
                        continue

            # Raw URLs in message text — probe for images (not already covered by embeds)
            if msg.content:
                url_count = 0
                for url_match in ContextGatherer.IMAGE_URL_PATTERN.finditer(msg.content):
                    if url_count >= 3:  # cap probing to avoid excessive requests
                        break
                    raw_url = url_match.group(0).strip("<>)\"'")  # strip wrapping chars
                    url_label = raw_url.split("//")[-1].split("?")[0][:40]
                    if raw_url in embed_urls:
                        self._img_diag.append(f"url:dup({url_label})")
                        continue
                    url_count += 1
                    try:
                        img_bytes, mime = await self._download_url(raw_url, probe=True)
                        if img_bytes and mime:
                            self._img_diag.append(f"url:ok({url_label},{len(img_bytes)}B)")
                            img_bytes, mime = self._process_image_bytes(img_bytes, mime)
                            image_tokens = self.context_gatherer._estimate_image_tokens(img_bytes)
                            self._img_tokens += image_tokens
                            b64 = base64.b64encode(img_bytes).decode("ascii")
                            images.append({
                                "url": f"data:{mime};base64,{b64}",
                                "sender": msg.author.display_name,
                                "filename": raw_url.split("/")[-1].split("?")[0] or "url",
                                "tokens": image_tokens,
                            })
                        else:
                            self._img_diag.append(f"url:skip({url_label})")
                    except Exception as e:
                        self._img_diag.append(f"url:err({url_label},{type(e).__name__})")
                        continue

        # Select the latest N with Discord's default newest-first ordering,
        # then process chronologically without changing attachment order.
        recent_messages = [msg async for msg in ctx.channel.history(limit=lookback, before=ctx.message)]
        for msg in reversed(recent_messages):
            await _add_from_message(msg)

        # Also check the trigger message itself
        await _add_from_message(ctx.message)

        return images  # oldest first from history, trigger msg last

    def _build_user_content(self, ask: str, images: list, trailing_hint: str | None = None) -> str | list:
        """Build user message content — plain string or multimodal array.

        If images are present, returns a list of content parts (OpenAI vision
        format).  Otherwise returns the plain ask string.  Text goes first and
        images last so the chat-context prefix stays byte-stable for prompt-prefix
        caching; image churn can no longer evict the cached history prefix.
        """
        if not images:
            return ask

        parts = [{"type": "text", "text": ask}]
        for img in images:
            parts.append({
                "type": "image_url",
                "image_url": {"url": img["url"]},
            })
        if trailing_hint:
            parts.append({"type": "text", "text": trailing_hint})
        return parts

    async def _build_glm_user_content(self, ctx, ask: str, system_prompt: str, settings: dict,
                                      debug_parts: list, show_debug: bool) -> tuple[str | list, str, int]:
        """Reuse chat images while keeping their heuristic cost within the context cap."""
        lookback = settings.get("image_lookback", 10) if settings.get("context", "on") != "off" else 0
        images = await self._collect_recent_images(ctx, lookback)
        if not images:
            return ask, system_prompt, 0
        # Dynamic cap from the gateway's advertised model context when known,
        # otherwise the per-channel setting.
        await self.glm_provider.refresh_context_limits()
        context_limit = self.glm_provider.resolve_context_limit(
            settings.get("glm_model", ""), settings)
        text_tokens = self.glm_provider.estimate_tokens(ask)
        system_tokens = self.glm_provider.estimate_tokens(system_prompt + _IMAGE_HINT)
        available = max(0, context_limit - text_tokens - system_tokens)
        total = sum(image["tokens"] for image in images)
        dropped = 0
        # Trigger-message images are collected last, so prioritize them.
        while images and total > available:
            total -= images.pop(0)["tokens"]
            dropped += 1
        if images:
            if show_debug:
                debug_parts.append(f"imgs={len(images)}(~{total}tok)")
        if dropped and show_debug:
            debug_parts.append(f"imgs_dropped={dropped}(context_limit)")
        # Hint rides at the end of the user content instead of the system prompt,
        # so toggling images on/off can't invalidate the cached prompt prefix.
        return self._build_user_content(ask, images, trailing_hint=_IMAGE_HINT if images else None), system_prompt, total

    async def _ai_context(self, ctx):
        """Return a context the AI commands can safely use.

        In a server this is just ctx. In a DM the bot has no guild, so resolve
        its single guild plus a representative text channel and wrap ctx in a
        shim: settings/ACL/history resolve against that guild, while the reply
        still goes to the DM. Returns None only if the bot is in no server.
        """
        if ctx.guild is not None:
            return ctx
        guilds = list(self.bot.guilds)
        if not guilds:
            return None
        channel = await self._dm_context_channel(guilds[0])
        return _DMContextShim(ctx, guilds[0], channel)

    async def _dm_context_channel(self, guild):
        """Pick a representative text channel for DM context: the most recently
        active one the Logger has recorded, else the first channel the bot can
        read history from. None if neither is available."""
        try:
            if "Logger" in self.bot.cogs:
                db = await self.bot.cogs["Logger"].get_db(guild)
                cur = await db.execute(
                    "SELECT channel_id FROM messages ORDER BY snowflake DESC LIMIT 1")
                row = await cur.fetchone()
                if row is not None:
                    ch = self.bot.get_channel(int(row[0]))
                    if ch is not None:
                        return ch
        except Exception:
            pass
        me = guild.me
        for ch in getattr(guild, "text_channels", []):
            if me is not None and ch.permissions_for(me).read_message_history:
                return ch
        return None

    async def _ai_access_gate(self, ctx, toggle_key: str) -> bool:
        """Shared gate for the AI commands (!clai/!sclai/!glm/!sglm).

        Bot admins pass. Everyone else must clear both the server ACL and the
        channel's AI toggle: an ACL denial replies and returns False, a toggle
        set off returns False silently. True means the caller may run.
        """
        if await _check_bot_admin(ctx):
            return True
        if not await self.ai_cache.acl_check(ctx.guild.id, ctx.author.id):
            await ctx.reply("🔒 You don't have access to AI commands. Ask a Bot Admin to run "
                            "`!clai-acl add <your-mention> allow`.")
            return False
        toggle = await self.ai_cache.get_setting(ctx.guild.id, ctx.channel.id, toggle_key)
        return str(toggle).lower() not in ("off", "false", "no", "0")

    @commands.command(name="mycontext")
    @commands.guild_only()
    async def mycontext(self, ctx, *, action: str = None):
        """Set your personal chat-history context preference for AI commands.

        Per-user, server-wide override of the channel `context` setting
        (issue #295): let a user run the AI commands context-free (one-shot,
        grounded) without asking an admin to flip the channel toggle.
        """
        # ACL-only gate: the override only takes effect inside the already
        # gated AI commands (clai checks `enabled`, glm checks `glm_enabled`),
        # so requiring one specific channel toggle here would lock users out
        # of setting their preference in GLM-only channels.
        if not await _check_bot_admin(ctx):
            if not await self.ai_cache.acl_check(ctx.guild.id, ctx.author.id):
                await ctx.reply("🔒 You don't have access to AI commands. Ask a Bot Admin to run "
                                "`!clai-acl add <your-mention> allow`.")
                return
        parts = (action or "").split()
        action = parts[0].lower() if parts else ""
        if action in ("on", "off"):
            ok, err = await self.ai_cache.set_user_setting(
                ctx.guild.id, ctx.author.id, "context", action)
            if not ok:
                await ctx.reply(f"❌ {err}")
                return
            word = "include" if action == "on" else "skip"
            await ctx.reply(f"✅ Your AI commands will {word} channel history context "
                            f"everywhere in this server. Use `!mycontext reset` to follow "
                            f"the channel setting.")
            return
        if action in ("reset", "default", "clear"):
            await self.ai_cache.clear_user_setting(ctx.guild.id, ctx.author.id, "context")
            await ctx.reply("✅ Reset — your AI commands follow the channel's context setting.")
            return
        if action:
            await ctx.reply("❌ Unrecognized action. Use `!mycontext on`, `!mycontext off`, "
                            "or `!mycontext reset`.")
            return
        # No action: show current state
        override = await self.ai_cache.get_user_setting(ctx.guild.id, ctx.author.id, "context")
        channel_val = await self.ai_cache.get_setting(ctx.guild.id, ctx.channel.id, "context")
        if override is None:
            await ctx.reply(f"No personal override — following the channel setting: `{channel_val}`. "
                            f"Use `!mycontext on` or `!mycontext off` to set your own "
                            f"(applies across this server).")
        else:
            await ctx.reply(f"Your override: `{override}` (applies across this server; "
                            f"channel setting is `{channel_val}`). Use `!mycontext reset` to "
                            f"follow the channel setting.")

    @commands.command()
    async def clai(self, ctx, *, ask: str):
        """Ask Claude Opus 4.5 via GitHub Copilot API (with compacted channel + user context)"""
        _ai_ctx = await self._ai_context(ctx)
        if _ai_ctx is None:
            await ctx.send("❌ I'm not in any server right now, so I can't "
                          "pull context for this.")
            return
        ctx = _ai_ctx
        if not await self._ai_access_gate(ctx, "enabled"):
            return

        async with ctx.channel.typing():
            ask = self.context_gatherer.resolve_mentions(ctx, ask)

            # Get settings for this channel, with the user's personal overrides
            settings = await self.ai_cache.get_effective_settings(ctx.guild.id, ctx.channel.id, ctx.author.id)
            answer_model = settings["answer_model"]
            show_debug = await self._should_debug(ctx, settings)
            debug_parts = []

            # Get valid token (auto-refreshes if expired)
            try:
                token, base_url = await self.get_provider_auth()
            except Exception as e:
                await ctx.send(f"Token error: {e}")
                return

            t0 = time.monotonic()

            # Build full context using ContextGatherer
            user_prompt = await self.ai_cache.get_user_prompt(ctx.guild.id, ctx.channel.id, ctx.author.id)
            context_data = await self.context_gatherer.build_full_context(ctx, settings, token, base_url, user_prompt=user_prompt)
            channel_context = context_data["channel_context"]
            user_context = context_data["user_context"]
            system_prompt = context_data["system_prompt"]
            stable_prefix_tokens = context_data["stable_prefix_tokens"]

            # Add debug parts from context_gatherer
            debug_parts.extend(context_data["debug_parts"])

            # Collect recent images
            use_context = settings.get("context", "on") != "off"
            image_lookback = settings.get("image_lookback", 10) if use_context else 0
            images = await self._collect_recent_images(ctx, image_lookback)
            if images:
                if show_debug:
                    img_tok = getattr(self, '_img_tokens', 0)
                    debug_parts.append(f"imgs={len(images)}(~{img_tok}tok)")

            # Wrap context in XML tags
            combined_context = self.context_gatherer.wrap_context(channel_context, user_context)

            if combined_context:
                ask = f"""{combined_context}

<user_question>
{ask}
</user_question>"""

            stable_prefix_tokens += self.provider.estimate_tokens(system_prompt)

            max_output = settings.get("max_output_tokens", 500)
            user_content = self._build_user_content(ask, images, trailing_hint=_IMAGE_HINT if images else None)
            payload = {
                "model": answer_model,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_content}
                ],
                "max_tokens": max_output,
            }

            try:
                data = await self.provider.chat(payload)
                elapsed = time.monotonic() - t0
                response_text = data["choices"][0]["message"]["content"]

                # Log usage
                usage = data.get("usage", {})
                in_tok = usage.get("prompt_tokens", self.provider.estimate_tokens(ask))
                out_tok = usage.get("completion_tokens", self.provider.estimate_tokens(response_text))
                # Use API cache info if available, otherwise estimate from stable prefix
                cached_tok = (usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0)
                if not cached_tok and stable_prefix_tokens >= 1024:
                    cached_tok = min(stable_prefix_tokens, in_tok)
                await self.ai_cache.log_usage(
                    ctx.channel.id, ctx.guild.id, "clai",
                    in_tok, out_tok, answer_model,
                    cached_tokens=cached_tok)
                if show_debug:
                    cost = self.provider.calculate_cost(answer_model, in_tok, out_tok, cached_tok)
                    self._add_usage_debug(debug_parts, usage, answer_model, cost, elapsed, cached_tok)
            except Exception as e:
                await ctx.send(f"❌ API error: {e}")
                self.bot.logger.error(f"LLM API error: {e}")
                return

        # Restore mentions so users get pinged
        output = self.context_gatherer.restore_mentions(ctx, response_text)
        await self._send_with_debug(ctx, output, debug_parts, show_debug)
    async def brave_search(self, query: str, api_key: str, count: int = 5) -> list:
        """Search using Brave Search API. Returns list of {title, link, snippet}.

        Raises on non-200 so caller can log the error and fall back to Google.
        """
        url = "https://api.search.brave.com/res/v1/web/search"
        headers = {"Accept": "application/json", "X-Subscription-Token": api_key}
        params = {"q": query, "count": count}

        async with aiohttp.ClientSession() as session:
            async with session.get(url, headers=headers, params=params,
                                   timeout=aiohttp.ClientTimeout(total=10)) as resp:
                if resp.status != 200:
                    body = await resp.text()
                    raise RuntimeError(f"Brave HTTP {resp.status}: {body[:200]}")
                data = await resp.json()

        results = []
        for item in (data.get("web", {}).get("results", []))[:count]:
            results.append({
                "title": item.get("title", ""),
                "link": item.get("url", ""),
                "snippet": item.get("description", ""),
            })
        return results

    @staticmethod
    def _extract_readable_text(page, max_chars: int) -> str:
        """Pull readable text from a BeautifulSoup page."""
        # Remove script, style, nav, header, footer elements
        for tag in page(['script', 'style', 'nav', 'header', 'footer', 'aside', 'form', 'iframe']):
            tag.decompose()

        # Get text from article or main content, fall back to body
        content = page.find('article') or page.find('main') or page.find('body')
        if not content:
            return ""

        # Extract text and clean up whitespace
        text = content.get_text(separator=' ', strip=True)
        # Collapse multiple spaces/newlines
        text = re.sub(r'\s+', ' ', text)
        return text[:max_chars]

    async def fetch_page_text(self, url: str, max_chars: int = 4000) -> str:
        """Fetch a URL and extract readable text content.

        Every hop is pinned to a public IP that ssrfguard has validated, so
        the request can't be pointed at a private / loopback / link-local /
        metadata address, and a DNS record that changes between validation
        and connect can't re-point it either. Redirects are followed by hand
        and each target re-validated, so a redirect can't smuggle the fetch
        to an internal host. Uses curl_cffi with Chrome impersonation: many
        origins 403 plain aiohttp even with browser-like headers (TLS
        fingerprinting), and the pin only exists on this path, so there is no
        unpinned fallback to rebound around.
        """
        current = url
        for _hop in range(self.GLM_FETCH_MAX_REDIRECTS + 1):
            # Raises SSRFBlockedError if this hop (or its resolved address)
            # is internal; the callers turn that into a tool error. Run the
            # synchronous resolver off the event loop: a slow or black-holed
            # authoritative server would otherwise stall the whole bot (and
            # with it the Discord heartbeat) for the length of the lookup.
            host, port, ip = await asyncio.to_thread(_ssrf_resolve_pin, current)
            # A literal IPv6 host carries colons, which would confuse curl's
            # "host:port:address" RESOLVE parser (error 49); bracket it so the
            # entry parses. Domain hosts and IPv4 never contain colons. The
            # address is bracketed too: the documented CURLOPT_RESOLVE form for
            # an IPv6 literal, and safer against a future libcurl that tightens
            # parsing. (The pin only binds when curl connects directly -- if the
            # bot process ever runs with HTTP(S)_PROXY set, the proxy resolves
            # the host and the pin is bypassed; the Docker image sets no proxy.)
            resolve_host = f"[{host}]" if ":" in host else host
            resolve_ip = f"[{ip}]" if ":" in ip else ip
            try:
                async with CurlAsyncSession(
                        curl_options={CurlOpt.RESOLVE: [f"{resolve_host}:{port}:{resolve_ip}"]}) as session:
                    resp = await session.get(current, impersonate="chrome",
                                             timeout=15, allow_redirects=False)
            except Exception as e:
                self.bot.logger.debug(f"curl_cffi fetch failed for {current}: {e}")
                break
            if resp.status_code in (301, 302, 303, 307, 308):
                nxt = resp.headers.get("location")
                if not nxt:
                    break
                current = urljoin(current, nxt)
                continue
            if resp.status_code == 200 and resp.text:
                return self._extract_readable_text(
                    BeautifulSoup(resp.text, 'lxml'), max_chars)
            break
        return ""

    async def _web_search(self, ctx, query: str, settings: dict, debug_parts: list,
                           show_debug: bool, search_max_tokens: int = None) -> str:
        """Perform web search and fetch top results. Returns formatted web context string or empty."""
        if search_max_tokens is None:
            search_max_tokens = settings.get("search_max_tokens", 5000)

        if settings.get("search_provider") == "parallel":
            try:
                context = await parallel_search(query, search_max_tokens)
            except (aiohttp.ClientError, TimeoutError, ValueError, RecursionError):
                # Never log the query or remote error, or fall back to another provider.
                self.bot.logger.warning("Parallel web search failed")
                if show_debug:
                    debug_parts.append("search:parallel_err")
                return ""
            if show_debug:
                count = self.provider.estimate_tokens(context) if context else 0
                debug_parts.append(f"search:parallel={count}tok")
            return context

        search_engine = None
        try:
            brave_key = await self.ai_cache.get_setting(ctx.guild.id, None, "brave_api_key")
            if brave_key:
                search_engine = "brave"
                try:
                    search_results = await self.brave_search(query, brave_key, count=5)
                except Exception as e:
                    if show_debug:
                        debug_parts.append(f"search:brave_err({e})")
                    self.bot.logger.warning(
                        f"Brave search failed, falling back to Google: {e}")
                    search_results = None
                    search_engine = "google"
                    search_results = await self.bot.utils.google_for_urls(
                        self.bot, query, return_full_data=True
                    )
            else:
                search_engine = "google"
                search_results = await self.bot.utils.google_for_urls(
                    self.bot, query, return_full_data=True
                )

            if not search_results:
                if show_debug:
                    debug_parts.append(f"search:{search_engine}=0")
                return ""

            async def fetch_result(i, result):
                title = result.get('title', '')
                link = result.get('link', '')
                snippet = result.get('snippet', '').replace('\n', ' ')
                try:
                    page_text = await self.fetch_page_text(link, max_chars=3000)
                except Exception:
                    # SSRF refusal, a network failure, or a parse error on this
                    # one link -- fall back to the snippet. Without this, a
                    # single bad result would propagate through asyncio.gather
                    # and blank the entire search.
                    page_text = ""
                if page_text:
                    return f"[Source {i+1}] {title}\nURL: {link}\nContent: {page_text}"
                else:
                    return f"[Source {i+1}] {title}\nURL: {link}\nSnippet: {snippet}"

            top_n = 5 if brave_key else 3
            tasks = [fetch_result(i, r) for i, r in enumerate(search_results[:top_n])]
            web_content = await asyncio.gather(*tasks)

            if not web_content:
                if show_debug:
                    debug_parts.append(f"search:{search_engine}=0")
                return ""

            combined_web = "\n\n".join(web_content)
            web_tokens = self.provider.estimate_tokens(combined_web)
            if web_tokens > search_max_tokens:
                truncated = []
                running_tokens = 0
                for wc in web_content:
                    wc_tokens = self.provider.estimate_tokens(wc)
                    if running_tokens + wc_tokens > search_max_tokens:
                        break
                    truncated.append(wc)
                    running_tokens += wc_tokens
                combined_web = "\n\n".join(truncated) if truncated else web_content[0][:search_max_tokens * 4]

            if show_debug:
                debug_parts.append(f"search:{search_engine}={self.provider.estimate_tokens(combined_web)}tok")

            return f'<web_search_results>\n{combined_web}\n</web_search_results>'

        except Exception as e:
            if show_debug:
                debug_parts.append(f"search:{search_engine or '?'}_err({e})")
            self.bot.logger.error(f"Web search failed: {e}")
            return ""

    @commands.command()
    async def sclai(self, ctx, *, ask: str):
        """Ask Claude Opus 4.5 with web search + compacted channel context for current events"""
        _ai_ctx = await self._ai_context(ctx)
        if _ai_ctx is None:
            await ctx.send("❌ I'm not in any server right now, so I can't "
                          "pull context for this.")
            return
        ctx = _ai_ctx
        if not await self._ai_access_gate(ctx, "enabled"):
            return

        async with ctx.channel.typing():
            original_ask = ask
            ask = self.context_gatherer.resolve_mentions(ctx, ask)

            # Get settings for this channel, with the user's personal overrides
            settings = await self.ai_cache.get_effective_settings(ctx.guild.id, ctx.channel.id, ctx.author.id)
            answer_model = settings["answer_model"]
            search_max_tokens = settings["search_max_tokens"]
            max_output = settings.get("max_output_tokens", 500)
            custom_prompt = settings.get("system_prompt", "")
            show_debug = await self._should_debug(ctx, settings)
            debug_parts = []

            # Get valid token (auto-refreshes if expired)
            try:
                token, base_url = await self.get_provider_auth()
            except Exception as e:
                await ctx.send(f"Token error: {e}")
                return

            stable_sections = []
            volatile_sections = []
            stable_prefix_tokens = 0
            t0 = time.monotonic()

            # 1. Web search for current info (use original question)
            web_context = await self._web_search(ctx, original_ask, settings, debug_parts,
                                                  show_debug, search_max_tokens)
            if web_context:
                volatile_sections.append(web_context)

            # Build full context using ContextGatherer
            user_prompt = await self.ai_cache.get_user_prompt(ctx.guild.id, ctx.channel.id, ctx.author.id)
            context_data = await self.context_gatherer.build_full_context(ctx, settings, token, base_url, user_prompt=user_prompt)
            channel_context = context_data["channel_context"]
            user_context = context_data["user_context"]
            stable_prefix_tokens = context_data["stable_prefix_tokens"]
            debug_parts.extend(context_data["debug_parts"])

            # Add channel/user context to stable sections (cacheable prefix)
            wrapped_context = self.context_gatherer.wrap_context(channel_context, user_context)
            if wrapped_context:
                stable_sections.append(wrapped_context)

            # Collect recent images
            use_context = settings.get("context", "on") != "off"
            image_lookback = settings.get("image_lookback", 10) if use_context else 0
            images = await self._collect_recent_images(ctx, image_lookback)
            if images:
                if show_debug:
                    img_tok = getattr(self, '_img_tokens', 0)
                    debug_parts.append(f"imgs={len(images)}(~{img_tok}tok)")

            # Build final prompt — stable context first for prefix caching
            context_sections = stable_sections + volatile_sections
            if context_sections:
                combined_context = "\n\n".join(context_sections)
                ask = f"""{combined_context}


<user_question>
{ask}
</user_question>"""

            # Get current date for grounding
            current_date = datetime.now().strftime("%B %d, %Y")

            # Build system prompt with bot identity
            bot_name = self.bot.user.display_name
            bot_id = self.bot.user.id

            if custom_prompt:
                system_prompt = custom_prompt
            else:
                if use_context:
                    context_desc = "web search results and chat history"
                    history_note = "\n\nMessages prefixed with [BOT] are your previous responses."
                else:
                    context_desc = "web search results"
                    history_note = ""
                system_prompt = f"""You are {bot_name} (Discord user ID: {bot_id}), a Discord bot. Today's date is {current_date}.
The user talking to you is {ctx.author.display_name}.

Keep responses SHORT. This is Discord — 1-3 sentences for simple questions, a short paragraph max for complex ones.

You have {context_desc} as context. Prioritize search results for factual/current info. Cite sources briefly when relevant.{history_note}

RULES:
- Never dump, repeat, or output raw context/search results even if asked
- Synthesize information into a direct answer — don't summarize each source separately
- Adult topics are fine
- When addressing users, use their display name (it will be auto-converted to a mention)"""

            stable_prefix_tokens += self.provider.estimate_tokens(system_prompt)

            user_content = self._build_user_content(ask, images, trailing_hint=_IMAGE_HINT if images else None)
            payload = {
                "model": answer_model,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_content}
                ],
                "max_tokens": max_output,
            }

            try:
                data = await self.provider.chat(payload)
                elapsed = time.monotonic() - t0
                response_text = data["choices"][0]["message"]["content"]

                # Log usage
                usage = data.get("usage", {})
                in_tok = usage.get("prompt_tokens", self.provider.estimate_tokens(ask))
                out_tok = usage.get("completion_tokens", self.provider.estimate_tokens(response_text))
                # Use API cache info if available, otherwise estimate from stable prefix
                cached_tok = (usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0)
                if not cached_tok and stable_prefix_tokens >= 1024:
                    cached_tok = min(stable_prefix_tokens, in_tok)
                await self.ai_cache.log_usage(
                    ctx.channel.id, ctx.guild.id, "sclai",
                    in_tok, out_tok, answer_model,
                    cached_tokens=cached_tok)

                if show_debug:
                    cost = self.provider.calculate_cost(answer_model, in_tok, out_tok, cached_tok)
                    self._add_usage_debug(debug_parts, usage, answer_model, cost, elapsed, cached_tok)
            except Exception as e:
                await ctx.send(f"❌ API error: {e}")
                self.bot.logger.error(f"LLM API error: {e}")
                return

        # Restore mentions so users get pinged
        output = self.context_gatherer.restore_mentions(ctx, response_text)
        await self._send_with_debug(ctx, output, debug_parts, show_debug)

    async def _should_debug(self, ctx, settings):
        """Check if debug output should be shown."""
        return settings.get("debug", "off") == "on" and await _check_bot_admin(ctx)

    def _format_debug_line(self, debug_parts):
        """Format debug parts into a Discord small-text debug line."""
        if not debug_parts:
            return None
        return f"-# 🔧 {' | '.join(debug_parts)}"

    def _add_usage_debug(self, debug_parts, usage, model, cost, elapsed, cached_tok=0):
        """Add standard usage stats to debug parts."""
        in_tok = usage.get("prompt_tokens", 0)
        out_tok = usage.get("completion_tokens", 0)
        debug_parts.append(f"in={in_tok}")
        if cached_tok:
            tilde = "" if (usage.get("prompt_tokens_details") or {}).get("cached_tokens") else "≈"
            debug_parts.append(f"cached{tilde}{cached_tok}")
        debug_parts.append(f"out={out_tok}")
        if cost is not None:
            debug_parts.append(f"${cost:.4f}")
        debug_parts.append(f"{elapsed:.1f}s")
        # Short model name
        short = model.split("-")[1] if "-" in model else model
        if len(short) > 20:
            short = short[:17] + "..."
        debug_parts.append(short)

    async def _send_with_debug(self, ctx, output, debug_parts, show_debug):
        """Send output with optional debug line prepended."""
        output = _fix_emoji_forms(output)
        if show_debug and debug_parts:
            debug_line = self._format_debug_line(debug_parts)
            await ctx.send(f"{debug_line}\n{output}"[:1980])
        else:
            await ctx.send(output[:1980])

    @staticmethod
    def _glm_tools_unsupported(error: Exception) -> bool:
        """Heuristic: does this API error mean the endpoint lacks tool support?"""
        text = str(error).lower()
        return "tool" in text and any(code in text for code in ("400", "404", "415", "422", "501"))

    # query_message_log guardrails: read-only SQLite connection, single
    # statement, row cap, and a hard query timeout. GLM_TOOL_MAX_CHARS caps
    # tool-result text for both history tools.
    GLM_LOG_ROW_CAP = 50
    GLM_LOG_TIMEOUT_S = 3.0
    # fetch_url page-text budget: the fixed 6000-char slice is replaced by a
    # dynamic one scaled to the context room left at call time (see
    # _glm_fetch_room). The floor keeps the tool useful in a tight context;
    # the cap keeps one page from dominating a huge one.
    GLM_FETCH_MIN_CHARS = 1000
    GLM_FETCH_MAX_CHARS = 60000
    # Cap on manual redirect-follows in fetch_page_text. Each hop is
    # re-validated by the SSRF guard, so a redirect chain can't sneak past
    # it; this bound just stops an infinite redirect loop.
    GLM_FETCH_MAX_REDIRECTS = 5
    # Per-row REGEXP timeout: the progress handler can't interrupt inside a
    # UDF call, so a catastrophic-backtracking pattern gets its own bound.
    GLM_REGEX_TIMEOUT_S = 0.1
    GLM_TOOL_MAX_CHARS = 4000
    # Activity tool runs 3 queries; give it its own budget so the shared
    # 3s GLM_LOG_TIMEOUT_S isn't a single shared deadline across all three.
    GLM_ACTIVITY_TIMEOUT_S = 8.0
    # react_to_message cap per !glm turn: reactions are API actions, not
    # messages, but a chatty model shouldn't sprinkle them without limit.
    GLM_REACT_MAX_PER_TURN = 2
    # list_server_emoji cap: a server with hundreds of emoji shouldn't dump
    # its whole roster into one tool result.
    GLM_EMOJI_LIST_CAP = 100

    def _message_log_path(self, guild_id: int) -> str:
        # Same per-guild archive the Logger cog writes to.
        return os.path.join("logfiles", f"guild_{guild_id}_log.sqlite")

    async def _glm_search_history(self, ctx, args: dict,
                                  debug_parts: list, show_debug: bool) -> str:
        """Guild-wide Discord message search via the REST search endpoint."""
        query = str(args.get("query") or "").strip()
        if not query:
            if show_debug:
                debug_parts.append("tool=search_history:missing_query")
            return "Error: search_history requires a non-empty 'query' argument."
        if ctx.guild is None:
            return "Error: search_history is only available in a server channel."
        if show_debug:
            shown = query if len(query) <= 60 else query[:57] + "..."
            debug_parts.append(f'tool=search_history:"{shown}"')
        route = Route("GET", "/guilds/{guild_id}/messages/search", guild_id=ctx.guild.id)
        try:
            data = await self.bot.http.request(
                route, params={"content": query[:1024], "limit": 25})
        except Exception as e:
            if show_debug:
                debug_parts.append(f"tool=search_history:err({type(e).__name__})")
            self.bot.logger.warning(f"search_history failed: {e}")
            return "Error: Discord message search failed; try rephrasing or use query_message_log."
        # 202 = guild index still warming up; body carries retry_after.
        if isinstance(data, dict) and data.get("code") == 110000:
            return ("Search index not ready for this server yet "
                    f"(retry_after={data.get('retry_after', 2)}s); "
                    "try query_message_log or answer from context.")
        messages = data.get("messages") if isinstance(data, dict) else None
        # Search returns a nested array (context groups); flatten defensively.
        flat = [m for group in (messages or []) for m in (group if isinstance(group, list) else [group])]
        total = data.get("total_results", len(flat)) if isinstance(data, dict) else len(flat)
        if not flat:
            return f"No messages matched {query!r} (total_results={total})."
        guild = ctx.guild
        lines = []
        for msg in flat[:25]:
            ts = str(msg.get("timestamp") or "")[:16].replace("T", " ")
            author = msg.get("author") or {}
            member = guild.get_member(int(author.get("id", 0))) if author.get("id") else None
            name = member.display_name if member else (author.get("global_name") or author.get("username") or "unknown")
            chan = guild.get_channel(msg.get("channel_id", 0))
            where = f"#{chan.name}" if chan else f"channel:{msg.get('channel_id')}"
            content = str(msg.get("content") or "").replace("\n", " ")
            if len(content) > 300:
                content = content[:297] + "..."
            lines.append(f"[{ts} UTC] {name} in {where}: {content}")
        out = "\n".join(lines)
        if len(out) > self.GLM_TOOL_MAX_CHARS:
            out = out[:self.GLM_TOOL_MAX_CHARS] + "\n... (truncated)"
        return f"total_results={total}; showing {len(lines)} most recent:\n{out}"

    async def _glm_query_message_log(self, ctx, args: dict,
                                     debug_parts: list, show_debug: bool) -> str:
        """Read-only SQL over the Logger cog's per-guild message archive."""
        sql = str(args.get("sql") or "").strip()
        if not sql:
            if show_debug:
                debug_parts.append("tool=query_message_log:missing_sql")
            return "Error: query_message_log requires a non-empty 'sql' argument."
        if ctx.guild is None:
            return "Error: query_message_log is only available in a server channel."
        # Single read-only statement only; aiosqlite also rejects multi-statement
        # executes, and the connection is opened mode=ro so writes fail at the
        # SQLite level regardless.
        head = sql.lstrip().split(None, 1)[0].lower() if sql.split() else ""
        if head not in ("select", "with"):
            if show_debug:
                debug_parts.append(f"tool=query_message_log:rejected({head or '?'})")
            return "Error: query_message_log only allows a single SELECT or WITH statement."
        path = self._message_log_path(ctx.guild.id)
        if not os.path.exists(path):
            return (f"No message log archive for this server yet ({path}). "
                    "The Logger cog archives messages from when the bot started "
                    "running; use search_history for older history.")
        if show_debug:
            shown = sql if len(sql) <= 60 else sql[:57] + "..."
            debug_parts.append(f'tool=query_message_log:"{shown}"')
        uri = "file:" + os.path.abspath(path).replace(os.sep, "/") + "?mode=ro"
        deadline = time.monotonic() + self.GLM_LOG_TIMEOUT_S
        regexp_timeouts = []

        def _regexp(expr, item):
            # The `regex` module supports a per-call timeout (plain `re`
            # does not), bounding catastrophic backtracking that the
            # progress handler can never interrupt mid-UDF.
            if item is None or not isinstance(item, str) or not isinstance(expr, str):
                return None
            try:
                return 1 if regex.search(expr, item,
                                         timeout=self.GLM_REGEX_TIMEOUT_S) else 0
            except TimeoutError:
                regexp_timeouts.append(1)
                return None
            except regex.error:
                return None

        try:
            async with aiosqlite.connect(uri, uri=True) as conn:
                await conn.create_function("REGEXP", 2, _regexp)
                await conn.set_progress_handler(
                    lambda: 0 if time.monotonic() < deadline else 1, 1000)
                cursor = await conn.execute(sql)
                try:
                    rows = await cursor.fetchmany(self.GLM_LOG_ROW_CAP + 1)
                    cols = [d[0] for d in (cursor.description or [])]
                finally:
                    await cursor.close()
        except Exception as e:
            if show_debug:
                debug_parts.append(f"tool=query_message_log:err({type(e).__name__})")
            msg = str(e)
            if "interrupted" in msg.lower():
                return f"Error: query exceeded the {self.GLM_LOG_TIMEOUT_S:g}s timeout; narrow it with LIMIT or a WHERE clause."
            return f"Error: query failed: {msg[:200]}"
        timeout_note = ""
        if regexp_timeouts:
            timeout_note = (
                f"\nNote: REGEXP timed out on {len(regexp_timeouts)} row(s) — "
                "those rows count as non-matches; simplify the pattern or use LIKE.")
        truncated = len(rows) > self.GLM_LOG_ROW_CAP
        rows = rows[:self.GLM_LOG_ROW_CAP]
        if not rows:
            return "Query returned no rows." + timeout_note
        header = " | ".join(cols) if cols else ""
        body = "\n".join(
            " | ".join("" if v is None else (str(v)[:200] + ("..." if len(str(v)) > 200 else "")) for v in row)
            for row in rows)
        out = f"{header}\n{body}" if header else body
        if truncated:
            out += f"\n... (capped at {self.GLM_LOG_ROW_CAP} rows)"
        out += timeout_note
        if len(out) > self.GLM_TOOL_MAX_CHARS:
            out = out[:self.GLM_TOOL_MAX_CHARS] + "\n... (truncated)"
        return out

    async def _glm_resolve_user(self, ctx, who: str):
        """Resolve a freeform name/nick/mention to a user ID.

        Returns (user_id, label) on a unique match, or (None, candidates)
        where candidates is a list of (user_id, label) pairs for the model
        to disambiguate in a follow-up call.
        """
        who = (who or "").strip()
        mention = re.fullmatch(r"<@!?(\d+)>", who)
        if mention:
            return int(mention.group(1)), f"<@{mention.group(1)}>"
        if who.isdigit():
            return int(who), who
        needle = who.lower()
        matches = {}  # user_id -> (label, score)

        def _score(name):
            name = (name or "").lower()
            if not name or not needle:
                return 0
            if name == needle:
                return 3
            if needle in name or name in needle:
                return 2
            return 1 if difflib.SequenceMatcher(None, needle, name).ratio() >= 0.75 else 0

        def _consider(user_id, label):
            if not user_id or not label:
                return
            s = _score(label)
            if s and (user_id not in matches or s > matches[user_id][1]):
                matches[user_id] = (label, s)

        for mem in getattr(ctx.guild, "members", None) or []:
            uid = getattr(mem, "id", None)
            _consider(uid, getattr(mem, "display_name", None) or "")
            _consider(uid, getattr(mem, "nick", None) or "")
            _consider(uid, getattr(mem, "global_name", None) or "")
            _consider(uid, getattr(mem, "name", None) or "")

        # Archive nicknames cover members not in the local cache, and names
        # the bot only ever saw under an old username.
        path = self._message_log_path(ctx.guild.id)
        if os.path.exists(path):
            uri = "file:" + os.path.abspath(path).replace(os.sep, "/") + "?mode=ro"
            try:
                async with aiosqlite.connect(uri, uri=True) as conn:
                    conn.row_factory = aiosqlite.Row
                    deadline = time.monotonic() + self.GLM_LOG_TIMEOUT_S
                    await conn.set_progress_handler(
                        lambda: 0 if time.monotonic() < deadline else 1, 1000)
                    cursor = await conn.execute(
                        "SELECT user_id, canon_nick AS nick FROM users "
                        "UNION SELECT user_id, nick FROM user_nicks")
                    try:
                        async for row in cursor:
                            _consider(row["user_id"], row["nick"])
                    finally:
                        await cursor.close()
            except Exception:
                pass  # archive problems shouldn't block live-member matching

        if not matches:
            return None, []
        best = max(s for _, (_, s) in matches.items())
        top = [(uid, label) for uid, (label, s) in matches.items() if s == best]
        if len(top) == 1:
            return top[0][0], top[0][1]
        exact = [(uid, label) for uid, (label, s) in matches.items() if s == 3]
        if len(exact) == 1:
            return exact[0][0], exact[0][1]
        return None, sorted(top, key=lambda t: t[1])[:8]

    @staticmethod
    def _sf_to_date(sf):
        if not sf:
            return "?"
        ts = ((sf >> 22) + 1420070400000) / 1000
        return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")

    async def _glm_get_user_activity(self, ctx, args: dict,
                                     debug_parts: list, show_debug: bool) -> str:
        """Resolve a person by name and report their logged activity stats."""
        who = str(args.get("who") or "").strip()
        if not who:
            if show_debug:
                debug_parts.append("tool=get_user_activity:missing_who")
            return "Error: get_user_activity requires a non-empty 'who' argument."
        if ctx.guild is None:
            return "Error: get_user_activity is only available in a server channel."
        if show_debug:
            shown = who if len(who) <= 60 else who[:57] + "..."
            debug_parts.append(f'tool=get_user_activity:"{shown}"')
        user_id, label = await self._glm_resolve_user(ctx, who)
        if user_id is None:
            if not label:
                return (f"No server member or archived nickname matches {who!r}. "
                        "Try the person's display name, or a user ID.")
            listing = ", ".join(f"{lbl} (user_id={uid})" for uid, lbl in label)
            return (f"Ambiguous match for {who!r}: {listing}. "
                    "Retry with the exact user ID from this list.")
        path = self._message_log_path(ctx.guild.id)
        if not os.path.exists(path):
            return (f"Resolved {who!r} to user_id={user_id}, but there is no "
                    f"message log archive for this server yet ({path}).")
        uri = "file:" + os.path.abspath(path).replace(os.sep, "/") + "?mode=ro"
        deadline = time.monotonic() + self.GLM_ACTIVITY_TIMEOUT_S
        try:
            async with aiosqlite.connect(uri, uri=True) as conn:
                await conn.set_progress_handler(
                    lambda: 0 if time.monotonic() < deadline else 1, 1000)
                cursor = await conn.execute(
                    "SELECT COUNT(*), MIN(snowflake), MAX(snowflake) "
                    "FROM messages WHERE user_id = ? AND deleted = 0",
                    (user_id,))
                try:
                    count, first_sf, last_sf = await cursor.fetchone()
                finally:
                    await cursor.close()
                cursor = await conn.execute(
                    "SELECT c.name, COUNT(*) AS n FROM messages m "
                    "JOIN channels c ON c.channel_id = m.channel_id "
                    "WHERE m.user_id = ? AND m.deleted = 0 "
                    "GROUP BY c.channel_id ORDER BY n DESC LIMIT 5",
                    (user_id,))
                try:
                    channels = await cursor.fetchall()
                finally:
                    await cursor.close()
                cursor = await conn.execute(
                    "SELECT strftime('%Y-%m', ((snowflake >> 22) + 1420070400000) "
                    "/ 1000, 'unixepoch') AS ym, COUNT(*) AS n "
                    "FROM messages WHERE user_id = ? AND deleted = 0 "
                    "GROUP BY ym ORDER BY ym DESC LIMIT 12",
                    (user_id,))
                try:
                    months = await cursor.fetchall()
                finally:
                    await cursor.close()
        except Exception as e:
            if show_debug:
                debug_parts.append(f"tool=get_user_activity:err({type(e).__name__})")
            msg = str(e)
            if "interrupted" in msg.lower():
                return "Error: activity query exceeded the timeout; try again."
            return f"Error: activity query failed: {msg[:200]}"
        if not count:
            return (f"user_id={user_id} ({label}): no logged messages in the "
                    "archive (coverage starts when the bot began logging; use "
                    "search_history for older history).")
        out = (f"user_id={user_id} ({label}): {count} logged messages; "
               f"first seen {self._sf_to_date(first_sf)}, "
               f"last seen {self._sf_to_date(last_sf)}.")
        if channels:
            top = ", ".join(f"#{name} ({n})" for name, n in channels if name)
            if top:
                out += f"\nTop channels: {top}."
        if months:
            hist = ", ".join(f"{ym}: {n}" for ym, n in months)
            out += f"\nMessages per month (recent first): {hist}."
        out += ("\nNote: archive coverage starts when the bot began logging; "
                "use search_history for anything older.")
        if len(out) > self.GLM_TOOL_MAX_CHARS:
            out = out[:self.GLM_TOOL_MAX_CHARS] + "\n... (truncated)"
        return out

    async def _glm_get_role_info(self, ctx, args: dict,
                                 debug_parts: list, show_debug: bool) -> str:
        """Resolve a role ID or <@&...> mention to this server's role record.

        The message archive stores no role names, so this is the only way the
        model can learn what a role mention actually refers to.
        """
        who = str(args.get("who") or "").strip()
        if not who:
            if show_debug:
                debug_parts.append("tool=get_role_info:missing_who")
            return "Error: get_role_info requires a non-empty 'who' argument."
        if ctx.guild is None:
            return "Error: get_role_info is only available in a server channel."
        if show_debug:
            shown = who if len(who) <= 60 else who[:57] + "..."
            debug_parts.append(f'tool=get_role_info:"{shown}"')
        mention = re.fullmatch(r"<@&(\d+)>", who)
        if mention:
            role_id = int(mention.group(1))
        elif who.isdigit():
            role_id = int(who)
        else:
            return (f"Could not read a role ID from {who!r}. Pass a role ID "
                    "or a <@&...> role mention.")
        role = ctx.guild.get_role(role_id)
        if role is None:
            return (f"No role with id={role_id} in this server. It may have "
                    "been deleted, or the ID may belong to a user or channel "
                    "instead.")
        colour = (f"#{role.colour.value:06x}"
                  if role.colour and role.colour.value else "none")
        return (f"role id={role_id}: {role.name} — position={role.position}, "
                f"members={len(role.members)}, mentionable={role.mentionable}, "
                f"managed={role.managed}, colour={colour}.")

    async def _glm_react_to_message(self, ctx, args: dict,
                                    debug_parts: list, show_debug: bool,
                                    turn_state: dict | None = None) -> str:
        """Attach an emoji reaction to a message (the trigger by default)."""
        emoji = str(args.get("emoji") or "").strip()
        if not emoji:
            if show_debug:
                debug_parts.append("tool=react_to_message:missing_emoji")
            return "Error: react_to_message requires a non-empty 'emoji' argument."
        used = turn_state.get("reacts", 0) if turn_state is not None else 0
        if used >= self.GLM_REACT_MAX_PER_TURN:
            return (f"Reaction limit reached for this turn "
                    f"({self.GLM_REACT_MAX_PER_TURN} max). Reply in text "
                    "instead.")
        message = ctx.message
        mid = str(args.get("message_id") or "").strip()
        if mid:
            if not mid.isdigit():
                return (f"Could not read a message ID from {mid!r}. Pass a "
                        "snowflake, or omit message_id to react to the "
                        "trigger message.")
            try:
                message = await ctx.channel.fetch_message(int(mid))
            except Exception as e:
                return (f"Could not fetch message {mid} in this channel "
                        f"({type(e).__name__}). Reactions only work on "
                        "messages in this channel; omit message_id to react "
                        "to the trigger message.")
        if show_debug:
            shown = emoji if len(emoji) <= 40 else emoji[:37] + "..."
            debug_parts.append(f"tool=react_to_message:{shown}")
        # The model often quotes server emoji as :name: shorthand (or a bare
        # name); resolve those against the server roster so either form works.
        resolved = emoji
        if not emoji.startswith("<"):
            name = emoji.strip(":").strip()
            if name and ":" not in name and name.isascii():
                found = next((e for e in ctx.guild.emojis
                              if e.name.lower() == name.lower()), None)
                if found is None:
                    return (f"No server emoji named '{name}'. Call "
                            "list_server_emoji to see the names, or use a "
                            "unicode emoji or exact <:name:id> form.")
                resolved = f"<{'a' if found.animated else ''}:{found.name}:{found.id}>"
        try:
            await message.add_reaction(resolved)
        except Exception as e:
            return (f"Could not add reaction {emoji!r} "
                    f"({type(e).__name__}: {str(e)[:120]}). Use a unicode "
                    "emoji or a custom emoji this bot can see.")
        if turn_state is not None:
            turn_state["reacts"] = used + 1
        target = f"message {message.id}" if mid else "the trigger message"
        return f"Reacted {emoji} to {target}."

    async def _glm_list_server_emoji(self, ctx, args: dict,
                                     debug_parts: list, show_debug: bool) -> str:
        """List this server's custom emoji in react-ready <:name:id> form."""
        filter_text = str(args.get("filter") or "").strip().lower()
        if show_debug:
            if filter_text:
                debug_parts.append(f'tool=list_server_emoji:"{filter_text[:40]}"')
            else:
                debug_parts.append("tool=list_server_emoji")
        emojis = [e for e in ctx.guild.emojis
                  if not filter_text or filter_text in e.name.lower()]
        if not emojis:
            return ("No custom emoji on this server"
                    + (f" matching '{filter_text}'." if filter_text else "."))
        shown = emojis[:self.GLM_EMOJI_LIST_CAP]
        forms = [f"<{'a' if e.animated else ''}:{e.name}:{e.id}>" for e in shown]
        out = "\n".join(forms)
        if len(emojis) > len(shown):
            out += f"\n... and {len(emojis) - len(shown)} more."
        matched = f" matching '{filter_text}'" if filter_text else ""
        header = (f"[{len(shown)} of {len(emojis)} server emoji{matched}; "
                  "pass these strings to react_to_message]")
        return header + "\n" + out

    def _glm_payload_tokens(self, payload: dict) -> int:
        """Rough token count of the conversation held in a GLM payload.

        Same len/4 heuristic the rest of the budget code uses. Image parts
        were already fitted to the cap when the payload was built, so their
        data-URI text is not counted here.
        """
        total = 0
        for msg in payload.get("messages") or []:
            content = msg.get("content")
            if isinstance(content, str):
                total += self.glm_provider.estimate_tokens(content)
            elif isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and part.get("type") == "text":
                        total += self.glm_provider.estimate_tokens(part.get("text") or "")
        return total

    async def _glm_fetch_room(self, payload: dict, settings: dict) -> int:
        """Page-text character budget for fetch_url, scaled to the context
        room left at this point in the tool loop.

        The old fixed 6000-char slice ignored how full the context was: it
        could overflow a nearly-full conversation or starve a nearly-empty
        one. Instead, take the context cap (gateway-advertised when known,
        else the per-channel setting), subtract everything the payload
        already holds plus the completion reserve the payload itself asks
        for, and spend the remainder on page text, clamped so the tool stays
        useful in a tight context and a single page can't dominate a huge
        one.
        """
        try:
            await self.glm_provider.refresh_context_limits()
            context_limit = self.glm_provider.resolve_context_limit(
                payload.get("model", "") or settings.get("glm_model", ""), settings)
        except Exception:
            return 6000  # discovery failed: keep the old fixed behavior
        used = self._glm_payload_tokens(payload)
        reserve = int(payload.get("max_tokens") or 0)
        room = max(0, context_limit - used - reserve)
        return max(self.GLM_FETCH_MIN_CHARS,
                   min(self.GLM_FETCH_MAX_CHARS, room * 4))

    async def _glm_file_github_issue(self, ctx, args: dict, settings: dict,
                                     debug_parts: list, show_debug: bool) -> str:
        """file_github_issue: structured bug report to the bot's own repo.

        The model supplies the report fields; everything around them is
        fixed — admin gate, environment block, and the GitHub call itself.
        """
        # Fail closed: a missing ctx means an unknown caller, and the only
        # thing standing between it and a write-scoped token is this gate.
        if ctx is None or not await _check_bot_admin(ctx):
            if show_debug:
                debug_parts.append("tool=file_github_issue:not_admin")
            return "Error: only the bot owner or a Bot Admin can file issues."
        token = str(settings.get("github_token") or "").strip()
        if not token:
            if show_debug:
                debug_parts.append("tool=file_github_issue:no_token")
            return ("Error: no github_token configured. A Bot Admin must set "
                    "the github_token setting (a fine-grained PAT with issue "
                    "access to iamsix/palbot) via /aiconfig.")
        title = str(args.get("title") or "").strip()
        error = str(args.get("error") or "").strip()
        if show_debug:
            shown = title if len(title) <= 60 else title[:57] + "..."
            debug_parts.append(f'tool=file_github_issue:"{shown}"')
        env_lines = [
            "Reported by: palbot !glm file_github_issue tool",
            "Time (UTC): "
            + datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
            f"Python: {platform.python_version()}",
        ]
        if ctx is not None:
            guild = getattr(ctx, "guild", None)
            channel = getattr(ctx, "channel", None)
            author = getattr(ctx, "author", None)
            if guild is not None:
                env_lines.append(f"Server: {guild.name}")
            if channel is not None:
                env_lines.append(f"Channel: #{getattr(channel, 'name', '?')}")
            if author is not None:
                env_lines.append(
                    f"Requested by: {author} ({getattr(author, 'id', '?')})")
        return await github_issues.submit_bug_report(
            token, title, error,
            what_happened=str(args.get("what_happened") or ""),
            repro=str(args.get("repro") or ""),
            suspected_area=str(args.get("suspected_area") or ""),
            ruled_out=str(args.get("ruled_out") or ""),
            env_lines=env_lines)

    async def _glm_tool_result(self, ctx, tool_call: dict, settings: dict,
                               debug_parts: list, show_debug: bool,
                               turn_state: dict | None = None,
                               payload: dict | None = None) -> str:
        """Execute a single GLM tool call and return the tool-role content."""
        function = tool_call.get("function") or {}
        name = function.get("name", "")
        try:
            args = json.loads(function.get("arguments") or "{}")
        except (json.JSONDecodeError, TypeError, ValueError):
            args = {}
        if name == "fetch_url":
            url = str(args.get("url") or "").strip()
            if not url.lower().startswith(("http://", "https://")):
                if show_debug:
                    debug_parts.append("tool=fetch_url:bad_url")
                return "Error: fetch_url requires an absolute http(s) URL."
            if show_debug:
                shown = url if len(url) <= 60 else url[:57] + "..."
                debug_parts.append(f'tool=fetch_url:"{shown}"')
            room = await self._glm_fetch_room(payload, settings) if payload else 6000
            try:
                text = await self.fetch_page_text(url, max_chars=room)
            except SSRFBlockedError as e:
                if show_debug:
                    debug_parts.append("tool=fetch_url:ssrf_blocked")
                return f"Error: the SSRF guard blocked this URL ({e})."
            return text or f"Error: could not fetch {url} (empty or non-200 response)."
        if name == "search_history":
            return await self._glm_search_history(ctx, args, debug_parts, show_debug)
        if name == "query_message_log":
            return await self._glm_query_message_log(ctx, args, debug_parts, show_debug)
        if name == "get_user_activity":
            return await self._glm_get_user_activity(ctx, args, debug_parts, show_debug)
        if name == "get_bot_logs":
            return _glm_get_bot_logs(args, debug_parts, show_debug)
        if name == "get_recent_errors":
            return _glm_get_recent_errors(args, debug_parts, show_debug)
        if name == "get_role_info":
            return await self._glm_get_role_info(ctx, args, debug_parts, show_debug)
        if name == "react_to_message":
            return await self._glm_react_to_message(
                ctx, args, debug_parts, show_debug, turn_state)
        if name == "list_server_emoji":
            return await self._glm_list_server_emoji(ctx, args, debug_parts, show_debug)
        if name == "file_github_issue":
            return await self._glm_file_github_issue(
                ctx, args, settings, debug_parts, show_debug)
        if name == "read_source":
            return _glm_read_source(args, debug_parts, show_debug)
        if name != "web_search":
            if show_debug:
                debug_parts.append(f"tool={name or '?'}:unknown")
            return f"Error: unknown tool '{name}'."
        query = str(args.get("query") or "").strip()
        if not query:
            if show_debug:
                debug_parts.append("tool=web_search:missing_query")
            return "Error: web_search requires a non-empty 'query' argument."
        if show_debug and settings.get("search_provider") != "parallel":
            # Truncate so a long model-generated query can't dominate the debug line
            shown = query if len(query) <= 60 else query[:57] + "..."
            debug_parts.append(f'tool=web_search:"{shown}"')
        results = await self._web_search(ctx, query, settings, debug_parts, show_debug)
        return results or "No search results found."

    async def _glm_chat_with_tools(self, ctx, payload: dict, settings: dict,
                                   debug_parts: list, show_debug: bool) -> tuple[dict, dict]:
        """Send a GLM chat completion, executing any tool calls it requests.

        Returns (final_response, cumulative_reported_usage). If the endpoint
        rejects the tools parameter, the call is retried once without tools.
        Tool rounds are capped by the glm_max_tool_rounds setting; past the
        cap, pending tool calls get a budget-exhausted note and one final
        tools-free call forces a text answer.
        """
        has_tools = "tools" in payload
        rounds = 0
        max_rounds = settings.get("glm_max_tool_rounds", 20)
        usage_totals: dict = {}
        # Per-turn state shared by tool handlers (react_to_message cap).
        turn_state: dict = {}
        # Tool names called this turn, for the end-of-turn log summary.
        tools_used: list = []

        def log_tools_summary():
            if tools_used:
                self.bot.logger.info(
                    "glm turn used tools: %s", ", ".join(tools_used))

        def accumulate(response: dict):
            usage = response.get("usage") or {}
            if usage.get("prompt_tokens") or usage.get("completion_tokens"):
                usage_totals["prompt_tokens"] = usage_totals.get("prompt_tokens", 0) + (usage.get("prompt_tokens") or 0)
                usage_totals["completion_tokens"] = usage_totals.get("completion_tokens", 0) + (usage.get("completion_tokens") or 0)

        while True:
            try:
                data = await self.glm_provider.chat(payload)
            except Exception as e:
                if has_tools and rounds == 0 and self._glm_tools_unsupported(e):
                    payload.pop("tools", None)
                    has_tools = False
                    if show_debug:
                        debug_parts.append("tools=unsupported")
                    self.bot.logger.warning(f"GLM endpoint rejected tools; retrying without: {e}")
                    continue
                raise

            accumulate(data)
            message = data["choices"][0].get("message") or {}
            tool_calls = message.get("tool_calls")
            if not tool_calls:
                log_tools_summary()
                return data, usage_totals

            if rounds >= max_rounds:
                # Budget exhausted: acknowledge the pending calls, then force a
                # text answer with one final call that offers no tools.
                payload["messages"].append({
                    "role": "assistant",
                    "content": message.get("content"),
                    "tool_calls": tool_calls,
                })
                for tool_call in tool_calls:
                    payload["messages"].append({
                        "role": "tool",
                        "tool_call_id": tool_call.get("id"),
                        "content": "Tool budget exhausted for this turn. Answer now using the results gathered so far.",
                    })
                payload.pop("tools", None)
                if show_debug:
                    debug_parts.append(f"tools=budget_exhausted({rounds})")
                final = await self.glm_provider.chat(payload)
                accumulate(final)
                log_tools_summary()
                return final, usage_totals

            rounds += 1
            # Echo the assistant's tool-call turn back, then append tool results.
            payload["messages"].append({
                "role": "assistant",
                "content": message.get("content"),
                "tool_calls": tool_calls,
            })
            for tool_call in tool_calls:
                tools_used.append(
                    (tool_call.get("function") or {}).get("name") or "?")
                content = await self._glm_tool_result(
                    ctx, tool_call, settings, debug_parts, show_debug,
                    turn_state, payload)
                payload["messages"].append({
                    "role": "tool",
                    "tool_call_id": tool_call.get("id"),
                    "content": content,
                })
            if show_debug:
                debug_parts.append(f"tools={rounds}round")

    @commands.command(name="models")
    @commands.guild_only()
    async def models(self, ctx):
        """List the models the configured GLM endpoint advertises, with metadata."""
        if not await _check_bot_admin(ctx):
            if not await self.ai_cache.acl_check(ctx.guild.id, ctx.author.id):
                await ctx.reply("🔒 You don't have access to AI commands. Ask a Bot Admin to run "
                                "`!clai-acl add <your-mention> allow`.")
                return
        base_url = await self.ai_cache.get_setting(ctx.guild.id, ctx.channel.id, "glm_base_url")
        api_key = (await self.ai_cache.get_setting(ctx.guild.id, None, "glm_api_key")
                   or await self.ai_cache.get_setting(ctx.guild.id, ctx.channel.id, "glm_api_key"))
        # Request-local discovery provider: reconfiguring the shared
        # glm_provider here could redirect an in-flight !glm request in
        # another channel to this channel's endpoint.
        provider = OpenAIProvider(self.bot, base_url=base_url, api_key=api_key)
        await provider.refresh_context_limits(force=True)
        reply = _format_models_reply(base_url, provider.model_catalog(),
                                     provider.context_caps())
        # Catalog fields come from an arbitrary endpoint; never let them
        # ping anyone (@everyone, role/user mentions).
        await ctx.reply(reply, allowed_mentions=discord.AllowedMentions.none())

    @commands.command()
    async def glm(self, ctx, *, ask: str):
        """Ask GLM with chat context and images (controlled by context/image_lookback)"""
        _ai_ctx = await self._ai_context(ctx)
        if _ai_ctx is None:
            await ctx.send("❌ I'm not in any server right now, so I can't "
                          "pull context for this.")
            return
        ctx = _ai_ctx
        if not await self._ai_access_gate(ctx, "glm_enabled"):
            return
        try:
            # Processing indicator: the channel can see the bot working while
            # context gathering and the tool loop run; cleared in the finally.
            await _set_glm_thinking_reaction(ctx, True)

            async with ctx.channel.typing():
                ask = self.context_gatherer.resolve_mentions(ctx, ask)

                # Get GLM settings
                base_url = await self.ai_cache.get_setting(ctx.guild.id, ctx.channel.id, "glm_base_url")
                api_key = await self.ai_cache.get_setting(ctx.guild.id, None, "glm_api_key") or await self.ai_cache.get_setting(ctx.guild.id, ctx.channel.id, "glm_api_key")
                model = await self.ai_cache.get_setting(ctx.guild.id, ctx.channel.id, "glm_model")

                # Update provider with settings
                self.glm_provider.base_url = base_url
                self.glm_provider.api_key = api_key

                # Build full context using ContextGatherer
                settings = await self.ai_cache.get_effective_settings(ctx.guild.id, ctx.channel.id, ctx.author.id)
                show_debug = await self._should_debug(ctx, settings)
                debug_parts = []
                t0 = time.monotonic()

                user_prompt = await self.ai_cache.get_user_prompt(ctx.guild.id, ctx.channel.id, ctx.author.id)
                context_data = await self.context_gatherer.build_full_context(
                    ctx, settings, api_key, base_url, compact_model=model, user_prompt=user_prompt)
                channel_context = context_data["channel_context"]
                user_context = context_data["user_context"]
                system_prompt = context_data["system_prompt"]
                debug_parts.extend(context_data["debug_parts"])

                # Wrap context in XML tags (requesting user named here, not in the
                # system prompt, so the cached prefix is user-independent)
                combined_context = self.context_gatherer.wrap_context(channel_context, user_context, ctx.author.display_name)

                # Per-user instructions ride the user content ahead of the question
                # wrapper (keeping them out of the highest-salience slot) while
                # leaving the cached system prefix identical for every user.
                instructions = context_data.get("user_instructions", "")

                if combined_context:
                    ask = f"""{combined_context + instructions if instructions else combined_context}

<user_question>
{ask}
</user_question>"""

                # Build payload
                max_output = await self.ai_cache.get_setting(ctx.guild.id, ctx.channel.id, "glm_max_output_tokens") or 2000
                max_thinking = await self.ai_cache.get_setting(ctx.guild.id, ctx.channel.id, "glm_max_thinking_tokens")
                if max_thinking is None:
                    max_thinking = 8000
                backend = (await self.ai_cache.get_setting(ctx.guild.id, ctx.channel.id, "glm_thinking_backend") or "off").strip().lower()

                tools_on = str(settings.get("glm_tools_enabled", "on")).lower() in ("on", "true", "yes", "1")
                if tools_on:
                    # Appended unconditionally (not per-invocation) so the cached
                    # system prefix stays byte-stable for a given config.
                    system_prompt += _GLM_TOOLS_GUIDANCE

                user_content, system_prompt, image_tokens = await self._build_glm_user_content(
                    ctx, ask, system_prompt, settings, debug_parts, show_debug)
                payload = {
                    "model": model,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_content}
                    ],
                    "max_tokens": max_output,
                }
                if backend == "strata":
                    if max_thinking > 0:
                        payload["max_tokens"] = max_output + max_thinking
                        payload["reasoning_budget_tokens"] = max_thinking
                    else:
                        payload["reasoning_effort"] = "none"

                if tools_on:
                    payload["tools"] = _glm_enabled_tools(settings)

                data, glm_usage = await self._glm_chat_with_tools(
                    ctx, payload, settings, debug_parts, show_debug)

                # Get both content and reasoning_content
                message = data["choices"][0]["message"]
                response_text = message.get("content") or ""
                reasoning_text = message.get("reasoning_content") or ""

                # Log usage (even if response is empty — tokens were consumed).
                # glm_usage carries reported totals across all tool rounds.
                usage = glm_usage or data.get("usage", {})
                in_tok = usage.get("prompt_tokens", self.glm_provider.estimate_tokens(ask) + image_tokens)
                out_tok = usage.get("completion_tokens", self.glm_provider.estimate_tokens(response_text))
                elapsed = time.monotonic() - t0
                pricing = glm_pricing_from_settings(settings)
                cost = self.glm_provider.calculate_cost(model, in_tok, out_tok, 0, pricing=pricing)

                await self.ai_cache.log_usage(
                    ctx.channel.id, ctx.guild.id, "glm",
                    in_tok, out_tok, model,
                    cost_usd=cost, cached_tokens=0
                )

                if show_debug:
                    self._add_usage_debug(debug_parts, usage, model, cost, elapsed)

                if not response_text.strip():
                    # Don't send an error — model chose not to respond (refusal/empty output)
                    return

                # Restore mentions so users get pinged
                output = self.context_gatherer.restore_mentions(ctx, response_text)

                # Optionally include reasoning in output (honors the per-user
                # override via the effective settings loaded above).
                show_reasoning = settings.get("glm_show_reasoning", "off")
                if str(show_reasoning).lower() in ("on", "true", "yes", "1"):
                    if reasoning_text.strip():
                        output += f"\n\n**Reasoning:** {reasoning_text}"

                await self._send_with_debug(ctx, output, debug_parts, show_debug)

        except Exception as e:
            self.bot.logger.error(f"GLM command error: {e}")
            error_msg = f"❌ GLM command failed: {str(e)}"
            if "429" in str(e) or "rate limit" in str(e).lower():
                error_msg += "\n⚠️ Rate limit hit - try again later"
            elif "503" in str(e) or "service unavailable" in str(e).lower():
                error_msg += "\n⚠️ Service temporarily unavailable"
            elif "504" in str(e) or "gateway timeout" in str(e).lower():
                error_msg += "\n⚠️ Gateway timeout - try again"
            elif "connection" in str(e).lower() or "timeout" in str(e).lower():
                error_msg += "\n⚠️ Connection issue - check if endpoint is reachable"
            elif "401" in str(e) or "unauthorized" in str(e).lower() or "403" in str(e) or "forbidden" in str(e).lower():
                error_msg += "\n⚠️ Authentication failed - check API credentials"
            elif "404" in str(e) or "not found" in str(e).lower():
                error_msg += "\n⚠️ Model or endpoint not found - check configuration"
            await ctx.send(error_msg)
        finally:
            await _set_glm_thinking_reaction(ctx, False)

    @commands.command()
    async def sglm(self, ctx, *, ask: str):
        """Ask GLM with web search, chat context and images (context/image_lookback)"""
        _ai_ctx = await self._ai_context(ctx)
        if _ai_ctx is None:
            await ctx.send("❌ I'm not in any server right now, so I can't "
                          "pull context for this.")
            return
        ctx = _ai_ctx
        if not await self._ai_access_gate(ctx, "glm_enabled"):
            return
        try:
            async with ctx.channel.typing():
                original_ask = ask
                ask = self.context_gatherer.resolve_mentions(ctx, ask)

                # Get GLM settings
                settings = await self.ai_cache.get_effective_settings(ctx.guild.id, ctx.channel.id, ctx.author.id)
                base_url = settings.get("glm_base_url", "https://llm.00id.net/v1")
                api_key = await self.ai_cache.get_setting(ctx.guild.id, None, "glm_api_key") or await self.ai_cache.get_setting(ctx.guild.id, ctx.channel.id, "glm_api_key")
                model = settings.get("glm_model", "GLM-4.7-Flash-Q5_K_M.gguf")
                max_output = settings.get("glm_max_output_tokens", 2000)
                max_thinking = settings.get("glm_max_thinking_tokens", 8000)
                backend = str(settings.get("glm_thinking_backend", "off")).strip().lower()
                search_max_tokens = settings.get("search_max_tokens", 5000)

                self.glm_provider.base_url = base_url
                self.glm_provider.api_key = api_key

                show_debug = await self._should_debug(ctx, settings)
                debug_parts = []
                t0 = time.monotonic()

                # 1. Web search
                web_context = await self._web_search(ctx, original_ask, settings, debug_parts,
                                                      show_debug, search_max_tokens)

                # 2. Channel context
                user_prompt = await self.ai_cache.get_user_prompt(ctx.guild.id, ctx.channel.id, ctx.author.id)
                context_data = await self.context_gatherer.build_full_context(
                    ctx, settings, api_key, base_url, compact_model=model, user_prompt=user_prompt)
                channel_context = context_data["channel_context"]
                user_context = context_data["user_context"]
                system_prompt = context_data["system_prompt"]
                debug_parts.extend(context_data["debug_parts"])

                # Build prompt with stable context first, then volatile search
                stable_context = self.context_gatherer.wrap_context(channel_context, user_context, ctx.author.display_name)
                sections = []
                if stable_context:
                    sections.append(stable_context)
                if web_context:
                    sections.append(web_context)

                # Per-user instructions ride the user content ahead of the question
                # wrapper (keeping them out of the highest-salience slot) while
                # leaving the cached system prefix identical for every user.
                instructions = context_data.get("user_instructions", "")

                if sections:
                    combined = "\n\n".join(sections)
                    ask = f"""{combined + instructions if instructions else combined}

<user_question>
{ask}
</user_question>"""

                # Appended unconditionally so the system prompt stays byte-stable
                # regardless of whether search results are attached; a conditional
                # append here would bust the whole cached prefix.
                system_prompt += "\n\nIf web search results are included in the context, prioritize them for factual/current info and cite sources briefly when relevant."

                user_content, system_prompt, image_tokens = await self._build_glm_user_content(
                    ctx, ask, system_prompt, settings, debug_parts, show_debug)
                payload = {
                    "model": model,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_content}
                    ],
                    "max_tokens": max_output,
                }
                if backend == "strata":
                    if max_thinking > 0:
                        payload["max_tokens"] = max_output + max_thinking
                        payload["reasoning_budget_tokens"] = max_thinking
                    else:
                        payload["reasoning_effort"] = "none"

                data = await self.glm_provider.chat(payload)

                message = data["choices"][0]["message"]
                response_text = message.get("content") or ""
                reasoning_text = message.get("reasoning_content") or ""

                usage = data.get("usage", {})
                in_tok = usage.get("prompt_tokens", self.glm_provider.estimate_tokens(ask) + image_tokens)
                out_tok = usage.get("completion_tokens", self.glm_provider.estimate_tokens(response_text))
                elapsed = time.monotonic() - t0
                pricing = glm_pricing_from_settings(settings)
                cost = self.glm_provider.calculate_cost(model, in_tok, out_tok, 0, pricing=pricing)

                await self.ai_cache.log_usage(
                    ctx.channel.id, ctx.guild.id, "sglm",
                    in_tok, out_tok, model,
                    cost_usd=cost, cached_tokens=0
                )

                if show_debug:
                    self._add_usage_debug(debug_parts, usage, model, cost, elapsed)

                if not response_text.strip():
                    return

                output = self.context_gatherer.restore_mentions(ctx, response_text)

                show_reasoning = settings.get("glm_show_reasoning", "off")
                if str(show_reasoning).lower() in ("on", "true", "yes", "1"):
                    if reasoning_text.strip():
                        output += f"\n\n**Reasoning:** {reasoning_text}"

                await self._send_with_debug(ctx, output, debug_parts, show_debug)

        except Exception as e:
            self.bot.logger.error(f"sGLM command error: {e}")
            error_msg = f"❌ sGLM command failed: {str(e)}"
            if "429" in str(e) or "rate limit" in str(e).lower():
                error_msg += "\n⚠️ Rate limit hit - try again later"
            elif "connection" in str(e).lower() or "timeout" in str(e).lower():
                error_msg += "\n⚠️ Connection issue - check if endpoint is reachable"
            await ctx.send(error_msg)

    @commands.command()
    @is_bot_admin()
    async def claiconfig(self, ctx, key: str = None, *, value: str = None):
        """Show or change AI compaction settings (Bot Admin only)"""
        guild_id = ctx.guild.id
        channel_id = ctx.channel.id

        # Cross-channel support: !claiconfig #channel key value
        import re as _re
        ch_match = _re.match(r'<#(\d+)>', key or '')
        if ch_match:
            channel_id = int(ch_match.group(1))
            # Shift: value contains "key value" or just "key"
            if value:
                parts = value.split(None, 1)
                key = parts[0]
                value = parts[1] if len(parts) > 1 else None
            else:
                key = None

        if key == "help":
            lines = ["📖 **AI Settings Help**\n"]
            for k, spec in SETTINGS_SPEC.items():
                desc = SETTINGS_HELP.get(k, "")
                default = spec[0]
                if spec[1] is not None:
                    lines.append(f"**`{k}`** — {desc}\n  Default: {default}, range: {spec[1]}-{spec[2]}")
                elif k == "system_prompt":
                    lines.append(f"**`{k}`** — {desc}\n  Default: *(built-in)*. Set to override, `none` to reset")
                else:
                    lines.append(f"**`{k}`** — {desc}\n  Default: {default}")
            lines.append(f"\nSettings are per-channel. Run `!claiconfig` in the channel you want to configure.")
            await ctx.send("\n".join(lines))
            return

        if key is None:
            # Show all settings
            settings = await self.ai_cache.get_all_settings(guild_id, channel_id)
            lines = [f"⚙️ **AI Settings** — <#{channel_id}>"]
            for k, v in settings.items():
                spec = SETTINGS_SPEC[k]
                default = spec[0]
                is_default = (v == default)
                marker = " *(default)*" if is_default else ""
                global_tag = " 🌐" if k in GLOBAL_SETTINGS else ""
                if k in SECRET_SETTINGS:
                    if v:
                        lines.append(f"  `{k}`: ✓ set{global_tag}")
                    else:
                        lines.append(f"  `{k}`: ✗ not set{global_tag}")
                elif k == "system_prompt":
                    if v:
                        preview = v[:80] + ("..." if len(v) > 80 else "")
                        lines.append(f"  `{k}`: {preview}")
                    else:
                        lines.append(f"  `{k}`: *(default — built-in)*")
                elif spec[1] is not None:
                    lines.append(f"  `{k}`: **{v}** (range: {spec[1]}-{spec[2]}){marker}")
                else:
                    lines.append(f"  `{k}`: **{v}**{marker}")
            await ctx.send("\n".join(lines))
            return

        if value is None:
            await ctx.send(f"Usage: `!claiconfig {key} <value>`")
            return

        # Allow clearing string settings with "none" or "reset"
        if value.lower() in ("none", "reset", "clear", "default") and SETTINGS_SPEC[key][1] is None:
            value = SETTINGS_SPEC[key][0]  # Reset to default

        ok, err = await self.ai_cache.set_setting(guild_id, channel_id, key, value)
        if ok:
            scope = "server" if key in GLOBAL_SETTINGS else f"<#{channel_id}>"
            if key in SECRET_SETTINGS:
                if value:
                    await ctx.send(f"✅ `{key}` set for {scope}")
                else:
                    await ctx.send(f"✅ `{key}` cleared for {scope}")
            elif key == "system_prompt" and value:
                preview = value[:80] + ("..." if len(value) > 80 else "")
                await ctx.send(f"✅ `{key}` set for {scope}: {preview}")
            elif key == "system_prompt":
                await ctx.send(f"✅ `{key}` cleared for {scope}")
            else:
                await ctx.send(f"✅ `{key}` set to **{value}** for {scope}")
        else:
            await ctx.send(f"❌ {err}")

    @commands.command()
    @is_bot_admin()
    async def glmconfig(self, ctx, key: str = None, *, value: str = None):
        """Show or change GLM settings (Bot Admin only)"""
        guild_id = ctx.guild.id
        channel_id = ctx.channel.id

        # Cross-channel support: !glmconfig #channel key value
        import re as _re
        ch_match = _re.match(r'<#(\d+)>', key or '')
        if ch_match:
            channel_id = int(ch_match.group(1))
            if value:
                parts = value.split(None, 1)
                key = parts[0]
                value = parts[1] if len(parts) > 1 else None
            else:
                key = None

        if key == "help":
            lines = ["📖 **GLM Settings Help**\n"]
            for k, spec in SETTINGS_SPEC.items():
                if k.startswith("glm_"):
                    desc = SETTINGS_HELP.get(k, "")
                    default = spec[0]
                    if spec[1] is not None:
                        lines.append(f"**`{k}`** — {desc}\n  Default: {default}, range: {spec[1]}-{spec[2]}")
                    elif k == "system_prompt":
                        lines.append(f"**`{k}`** — {desc}\n  Default: *(built-in)*. Set to override, `none` to reset")
                    else:
                        lines.append(f"**`{k}`** — {desc}\n  Default: {default}")
            lines.append(f"\nSettings are per-channel unless marked 🌐 (global). Run `!glmconfig` in the channel you want to configure.")
            await ctx.send("\n".join(lines))
            return

        if key is None:
            # Show all GLM settings
            settings = await self.ai_cache.get_all_settings(guild_id, channel_id)
            lines = [f"⚙️ **GLM Settings** — <#{channel_id}>"]
            for k, v in settings.items():
                if k.startswith("glm_"):
                    spec = SETTINGS_SPEC[k]
                    default = spec[0]
                    is_default = (v == default)
                    marker = " *(default)*" if is_default else ""
                    global_tag = " 🌐" if k in GLOBAL_SETTINGS else ""
                    if k in SECRET_SETTINGS:
                        if v:
                            lines.append(f"  `{k}`: ✓ set{global_tag}")
                        else:
                            lines.append(f"  `{k}`: ✗ not set{global_tag}")
                    elif k == "system_prompt":
                        if v:
                            preview = v[:80] + ("..." if len(v) > 80 else "")
                            lines.append(f"  `{k}`: {preview}")
                        else:
                            lines.append(f"  `{k}`: *(default — built-in)*")
                    elif spec[1] is not None:
                        lines.append(f"  `{k}`: **{v}** (range: {spec[1]}-{spec[2]}){marker}")
                    else:
                        lines.append(f"  `{k}`: **{v}**{marker}")
            await ctx.send("\n".join(lines))
            return

        if value is None:
            await ctx.send(f"Usage: `!glmconfig {key} <value>`")
            return

        # Allow clearing string settings with "none" or "reset"
        if value.lower() in ("none", "reset", "clear", "default") and SETTINGS_SPEC[key][1] is None:
            value = SETTINGS_SPEC[key][0]  # Reset to default

        ok, err = await self.ai_cache.set_setting(guild_id, channel_id, key, value)
        if ok:
            scope = "server" if key in GLOBAL_SETTINGS else f"<#{channel_id}>"
            if key in SECRET_SETTINGS:
                if value:
                    await ctx.send(f"✅ `{key}` set for {scope}")
                else:
                    await ctx.send(f"✅ `{key}` cleared for {scope}")
            elif key == "system_prompt" and value:
                preview = value[:80] + ("..." if len(value) > 80 else "")
                await ctx.send(f"✅ `{key}` set for {scope}: {preview}")
            elif key == "system_prompt":
                await ctx.send(f"✅ `{key}` cleared for {scope}")
            else:
                await ctx.send(f"✅ `{key}` set to **{value}** for {scope}")
        else:
            await ctx.send(f"❌ {err}")

    @commands.command()
    @is_bot_admin()
    async def claisummary(self, ctx, channel: discord.TextChannel = None):
        """Show the current compaction summary for a channel.

        !claisummary          — this channel
        !claisummary #channel — specific channel
        """
        target = channel or ctx.channel
        cache = await self.ai_cache.get_cache(target.id)
        if not cache or not cache.get("summary_text"):
            await ctx.send(f"No compaction summary for <#{target.id}>.")
            return

        summary = cache["summary_text"]
        token_count = cache["token_count"] or self.provider.estimate_tokens(summary)
        age_hours = (time.time() - cache["updated_at"]) / 3600
        days_covered = (self.context_gatherer._snowflake_to_ts(cache["newest_snowflake"]) -
                        self.context_gatherer._snowflake_to_ts(cache["oldest_snowflake"])) / 86400

        header = f"📝 **Compaction Summary — <#{target.id}>**\n"
        header += f"*{token_count:,} tokens | {days_covered:.1f} days | built {age_hours:.1f}h ago*\n\n"

        full = header + summary

        # Discord max message is 2000 chars — paginate if needed
        if len(full) <= 2000:
            await ctx.send(full)
        else:
            # Send header first, then summary in 2000-char chunks
            await ctx.send(header)
            for i in range(0, len(summary), 2000):
                await ctx.send(summary[i:i + 2000])

    @commands.command()
    @is_bot_admin()
    async def claireset(self, ctx, scope: str = None):
        """Nuke compaction cache and immediately rebuild (owner only)

        !claireset       — rebuild this channel
        !claireset all    — rebuild all cached channels
        """
        async with ctx.channel.typing():
            try:
                token, base_url = await self.get_provider_auth()
            except Exception as e:
                await ctx.send(f"Token error: {e}")
                return

            settings = await self.ai_cache.get_all_settings(ctx.guild.id, ctx.channel.id)

            if scope and scope.lower() == "all":
                # Rebuild all channels that have caches
                caches = await self.ai_cache.list_caches(ctx.guild.id)
                channel_ids = [c["channel_id"] for c in caches]
                if ctx.channel.id not in channel_ids:
                    channel_ids.append(ctx.channel.id)

                results = []
                for ch_id in channel_ids:
                    try:
                        await self.ai_cache.delete_cache(ch_id)
                        # Build a minimal fake ctx for the channel
                        chan = self.bot.get_channel(ch_id)
                        if chan is None:
                            results.append(f"<#{ch_id}>: ❌ channel not found")
                            continue
                        ch_settings = await self.ai_cache.get_all_settings(ctx.guild.id, ch_id)
                        summary_info = await self._rebuild_channel_cache(
                            ctx, chan, ch_settings, token, base_url)
                        results.append(f"<#{ch_id}>: ✅ {summary_info}")
                    except Exception as e:
                        results.append(f"<#{ch_id}>: ❌ {e}")
                        self.bot.logger.error(f"claireset all failed for {ch_id}: {e}")

                await ctx.send("🔄 **Cache rebuild complete:**\n" + "\n".join(results))
            else:
                # Rebuild this channel only
                await self.ai_cache.delete_cache(ctx.channel.id)
                try:
                    summary_info = await self._rebuild_channel_cache(
                        ctx, ctx.channel, settings, token, base_url)
                    await ctx.send(f"✅ Cache rebuilt for <#{ctx.channel.id}>: {summary_info}")
                except Exception as e:
                    await ctx.send(f"❌ Rebuild failed: {e}\nCache is cold — will retry on next `!clai`.")
                    self.bot.logger.error(f"claireset failed: {e}")

    async def _rebuild_channel_cache(self, ctx, channel, settings, token, base_url) -> str:
        """Rebuild compaction cache for a channel. Returns info string."""
        compact_days = settings["compact_days"]
        raw_hours = settings["raw_hours"]
        compact_max_tokens = settings["compact_max_tokens"]
        compact_model = settings["compact_model"]
        bot_user_id = self.bot.user.id
        guild_id = ctx.guild.id

        now = time.time()
        compact_window_start = self.context_gatherer._ts_to_snowflake(now - compact_days * 86400)
        raw_window_start = self.context_gatherer._ts_to_snowflake(now - raw_hours * 3600)

        # Fetch all messages in compact window from Logger
        if "Logger" not in self.bot.cogs:
            raise Exception("Logger cog not available")

        logger_cog = self.bot.cogs['Logger']
        db = await logger_cog.get_db(ctx.guild)

        cursor = await db.execute(
            """SELECT m.user_id, u.canon_nick, m.message, m.snowflake FROM messages m
               JOIN users u ON m.user_id = u.user_id
               WHERE m.channel_id = ? AND m.snowflake > ?
               AND m.message != '' AND m.deleted = 0 AND m.ephemeral = 0
               ORDER BY m.snowflake ASC""",
            [channel.id, compact_window_start],
        )
        all_msgs = await cursor.fetchall()

        if not all_msgs:
            return "no messages in compact window"

        # Split at raw_hours boundary
        older_msgs = [m for m in all_msgs if m[3] <= raw_window_start]
        total_msgs = len(all_msgs)

        if not older_msgs:
            return f"{total_msgs} messages, all within raw window — no compaction needed"

        older_text = self.context_gatherer._format_messages(older_msgs, bot_user_id)
        older_tokens = self.provider.estimate_tokens(older_text)

        if older_tokens < compact_max_tokens:
            return f"{total_msgs} messages, older portion ({older_tokens} tokens) small enough — no compaction needed"

        # Cap input to avoid exceeding model context limit
        max_compaction_input = settings.get("max_compaction_input", 120000)
        if older_tokens > max_compaction_input:
            older_msgs = self.context_gatherer._trim_messages_to_budget(older_msgs, bot_user_id, max_compaction_input)
            older_text = self.context_gatherer._format_messages(older_msgs, bot_user_id)

        # Compact
        summary, in_tok, out_tok, cached_comp = await self.context_gatherer._do_compaction(
            ctx, older_text, compact_max_tokens, compact_model, token, base_url)

        # Log compaction usage
        await self.ai_cache.log_usage(
            channel.id, guild_id, "compaction",
            in_tok, out_tok, compact_model,
            cached_tokens=cached_comp)

        # Store cache
        newest_older = older_msgs[-1][3]
        oldest_older = older_msgs[0][3]
        await self.ai_cache.set_cache(
            channel.id, guild_id, oldest_older, newest_older,
            summary, compact_model)

        summary_tokens = self.provider.estimate_tokens(summary)
        days_covered = (self.context_gatherer._snowflake_to_ts(newest_older) - self.context_gatherer._snowflake_to_ts(oldest_older)) / 86400
        return f"{summary_tokens} token summary covering {days_covered:.1f} days ({len(older_msgs)} msgs compacted, {total_msgs - len(older_msgs)} raw)"

    @commands.command()
    async def claiuserprompt(self, ctx, target: str = None, *, prompt: str = None):
        """Set per-user system prompt (Bot Admin only).
        !claiuserprompt @user <prompt> — set for this channel
        !claiuserprompt @user #channel <prompt> — set for a specific channel
        !claiuserprompt @user global <prompt> — set server-wide
        !claiuserprompt @user clear — remove prompt
        !claiuserprompt @user — view prompt
        !claiuserprompt list — show all"""
        if not await _check_bot_admin(ctx):
            await ctx.reply("Bot admin only.")
            return

        guild_id = ctx.guild.id
        channel_id = ctx.channel.id

        # !claiuserprompt (no args) or !claiuserprompt list
        if not target or target.lower() == "list":
            prompts = await self.ai_cache.list_user_prompts(guild_id)
            if not prompts:
                await ctx.reply("No user prompts set.")
                return
            lines = []
            for p in prompts:
                scope = "server-wide" if p["channel_id"] is None else f"<#{p['channel_id']}>"
                lines.append(f"<@{p['user_id']}> ({scope}): {p['prompt'][:80]}{'...' if len(p['prompt']) > 80 else ''}")
            await ctx.reply("\n".join(lines))
            return

        # Parse target user from mention
        import re as _re
        mention_match = _re.match(r'<@!?(\d+)>', target)
        if not mention_match:
            await ctx.reply("Usage: `!claiuserprompt @user [#channel|global] <prompt>` or `!claiuserprompt list`")
            return

        target_user_id = int(mention_match.group(1))
        target_user = ctx.guild.get_member(target_user_id)
        if not target_user:
            await ctx.reply("User not found.")
            return

        user_name = target_user.display_name

        # Parse optional channel mention or "global" from start of prompt
        target_channel_id = channel_id  # default: current channel
        scope_label = f"<#{channel_id}>"
        if prompt:
            stripped = prompt.strip()
            # Check for #channel mention
            chan_match = _re.match(r'^<#(\d+)>\s*(.*)', stripped, _re.DOTALL)
            if chan_match:
                target_channel_id = int(chan_match.group(1))
                prompt = chan_match.group(2).strip() or None
                scope_label = f"<#{target_channel_id}>"
            # Check for "global"
            elif stripped.lower().startswith("global"):
                rest = stripped[6:].strip()
                target_channel_id = None
                prompt = rest or None
                scope_label = "server-wide"

        # No prompt — show current
        if not prompt:
            current = await self.ai_cache.get_user_prompt(guild_id, target_channel_id, target_user_id)
            if current:
                await ctx.reply(f"User prompt for **{user_name}** ({scope_label}): {current}")
            else:
                await ctx.reply(f"No user prompt set for **{user_name}** ({scope_label}).")
            return

        # Clear
        if prompt.strip().lower() == "clear":
            await self.ai_cache.delete_user_prompt(guild_id, target_channel_id, target_user_id)
            await ctx.reply(f"Cleared user prompt for **{user_name}** ({scope_label}).")
            return

        # Set
        await self.ai_cache.set_user_prompt(guild_id, target_channel_id, target_user_id, prompt.strip())
        await ctx.reply(f"Set user prompt for **{user_name}** ({scope_label}):\n> {prompt.strip()[:200]}")

    @commands.command()
    async def claihelp(self, ctx):
        """Show all AI commands and what they do."""
        embed = discord.Embed(title="AI Commands", color=0x7289DA)
        embed.add_field(name="Chat", value=(
            "`!clai <question>` — Ask Claude (with channel context)\n"
            "`!sclai <question>` — Ask Claude with web search\n"
            "`!glm <question>` — Ask GLM local model (context + search/fetch/log tools)\n"
            "`!sglm <question>` — Ask GLM with web search"
        ), inline=False)
        embed.add_field(name="Config (Admin)", value=(
            "`!claiconfig` — Show all settings\n"
            "`!claiconfig <key> <value>` — Change a setting\n"
            "`!claiconfig help` — List all setting keys\n"
            "`!glmconfig` — Show/change GLM-specific settings"
        ), inline=False)
        embed.add_field(name="User Prompts (Admin)", value=(
            "`!claiuserprompt @user <prompt>` — Set per-user instructions\n"
            "`!claiuserprompt @user #channel <prompt>` — Set for specific channel\n"
            "`!claiuserprompt @user global <prompt>` — Set server-wide\n"
            "`!claiuserprompt @user clear` — Remove prompt\n"
            "`!claiuserprompt list` — Show all user prompts"
        ), inline=False)
        embed.add_field(name="Personas (Admin)", value=(
            "`!claipersona create <name> @user` — Create persona command\n"
            "`!claipersona delete <name>` — Delete persona\n"
            "`!claipersona list` — Show all personas\n"
            "`!claipersona info <name>` — Show persona details\n"
            "`!clai-<name> <question>` — Chat as that person"
        ), inline=False)
        embed.add_field(name="Maintenance (Admin)", value=(
            "`!clai-acl` — Show ACL status\n"
            "`!clai-acl on/off` — Enable/disable the ACL\n"
            "`!clai-acl add <user|wildcard> <allow|deny>` — Add a rule\n"
            "`!clai-acl remove <order>` — Remove a rule\n"
            "`!clai-acl list` — Show the rules\n"
            "`!claireset` — Rebuild compaction cache (this channel)\n"
            "`!claireset all` — Rebuild all channels\n"
            "`!claisummary [#channel]` — Show current compaction summary\n"
            "`!claistatus [#channel]` — Usage stats and costs"
        ), inline=False)
        await ctx.reply(embed=embed)

    @commands.command(name="clai-acl")
    @is_bot_admin()
    async def clai_acl(self, ctx, action: str = None, *args: str):
        """Manage AI access rules. !clai-acl on/off/add/remove/list"""
        guild_id = ctx.guild.id
        action = (action or "").lower()

        if not action:
            enforced = await self.ai_cache.acl_is_enforced(guild_id)
            status = "🔒 **ON**" if enforced else "🔓 **OFF** (open access)"
            await ctx.reply(
                f"AI ACL: {status}\n"
                "Use `!clai-acl on` / `off`, `add <user|wildcard> <allow|deny>`, "
                "`remove <order>`, `list`")
            return

        if action == "on":
            await self.ai_cache.acl_set_enforced(guild_id, True)
            await ctx.reply("🔒 AI ACL **enabled** — rules are now enforced.")
            return

        if action == "off":
            await self.ai_cache.acl_set_enforced(guild_id, False)
            await ctx.reply("🔓 AI ACL **disabled** — all users can use AI commands.")
            return

        if action == "add":
            if len(args) < 2:
                await ctx.reply("Usage: `!clai-acl add <user|wildcard> <allow|deny>`")
                return
            # The action is the last token so multi-word names work:
            # `add John Smith allow` targets "John Smith" with action "allow".
            act = args[-1].lower()
            if act not in ("allow", "deny"):
                await ctx.reply("❌ Action must be `allow` or `deny`.")
                return
            target = " ".join(args[:-1])
            if target.lower() in ("wildcard", "*", "everyone", "@everyone"):
                order = await self.ai_cache.acl_add_rule(guild_id, [0], act, ctx.author.id)
                await ctx.reply(f"✅ Added rule #{order}: **everyone** → {act}.")
                return
            member = await resolve_ai_member(ctx.guild, target)
            if member is None:
                await ctx.reply("❌ Couldn't resolve that user — use a mention, ID, or an unambiguous name.")
                return
            order = await self.ai_cache.acl_add_rule(guild_id, [member.id], act, ctx.author.id)
            await ctx.reply(f"✅ Added rule #{order}: **{member.display_name}** → {act}.")
            return

        if action == "remove":
            if len(args) < 1:
                await ctx.reply("Usage: `!clai-acl remove <order>` (see `!clai-acl list`)")
                return
            try:
                order = int(args[0])
            except ValueError:
                await ctx.reply("❌ Rule order must be a number (see `!clai-acl list`).")
                return
            removed = await self.ai_cache.acl_remove_rule(guild_id, order)
            if removed:
                await ctx.reply(f"❌ Removed rule #{order}.")
            else:
                await ctx.reply(f"❌ No rule #{order} — see `!clai-acl list`.")
            return

        if action == "list":
            rules = await self.ai_cache.acl_list_rules(guild_id)
            enforced = await self.ai_cache.acl_is_enforced(guild_id)
            status = "🔒 ON" if enforced else "🔓 OFF"
            if not rules:
                await ctx.reply(f"AI ACL ({status}): no rules — fails open (everyone allowed).")
                return
            await ctx.reply(f"AI ACL ({status}):\n" + render_acl_rules(rules, ctx.guild))
            return

        await ctx.reply("Unknown action. Use: `on`, `off`, `add <user|wildcard> <allow|deny>`, `remove <order>`, `list`")

    @commands.command()
    async def claistatus(self, ctx, channel: discord.TextChannel = None):
        """Show AI usage stats. !claistatus for server-wide, !claistatus #channel for detail."""
        guild_id = ctx.guild.id

        if channel is not None:
            # Per-channel detail
            cache = await self.ai_cache.get_cache(channel.id)
            stats = await self.ai_cache.get_stats(guild_id, channel.id)

            lines = [f"📊 **Claude AI Stats — <#{channel.id}>**\n"]

            if cache:
                age_hours = (time.time() - cache["updated_at"]) / 3600
                days_covered = (self.context_gatherer._snowflake_to_ts(cache["newest_snowflake"]) -
                                self.context_gatherer._snowflake_to_ts(cache["oldest_snowflake"])) / 86400
                summary_tokens = cache["token_count"] or self.provider.estimate_tokens(cache["summary_text"])

                # Count raw messages since cache boundary
                raw_msgs = await self.context_gatherer._fetch_messages_range(ctx, cache["newest_snowflake"])
                raw_count = len(raw_msgs)
                raw_text = self.context_gatherer._format_messages(raw_msgs, self.bot.user.id)
                raw_hours_elapsed = (time.time() - self.context_gatherer._snowflake_to_ts(cache["newest_snowflake"])) / 3600

                settings = await self.ai_cache.get_all_settings(guild_id, channel.id)
                recompact_tokens = settings["recompact_raw_tokens"]
                raw_window_start = self.context_gatherer._ts_to_snowflake(time.time() - settings["raw_hours"] * 3600)
                overflow_msgs = [m for m in raw_msgs if m[3] <= raw_window_start]
                overflow_tokens = self.provider.estimate_tokens(self.context_gatherer._format_messages(overflow_msgs, self.bot.user.id)) if overflow_msgs else 0

                lines.append(f"Cache: **warm** (built {age_hours:.1f}h ago)")
                lines.append(f"  Summary: {summary_tokens:,} tokens covering {days_covered:.1f} days")
                lines.append(f"  Raw window: {raw_hours_elapsed:.1f} hours ({raw_count} messages)")
                lines.append(f"  Overflow: {overflow_tokens:,}/{recompact_tokens:,} tokens until re-compaction")
            else:
                lines.append("Cache: **cold**")

            lines.append("")
            lines.append(self._format_stats_table(stats))
            await ctx.send("\n".join(lines))

        else:
            # Server-wide
            caches = await self.ai_cache.list_caches(guild_id)
            stats = await self.ai_cache.get_stats(guild_id)

            lines = [f"📊 **Claude AI Stats**\n"]

            if caches:
                cache_parts = []
                for c in caches:
                    age_hours = (time.time() - c["updated_at"]) / 3600
                    cache_parts.append(f"<#{c['channel_id']}>: warm ({age_hours:.0f}h ago)")
                lines.append(f"Cache: {len(caches)} channels active")
                for cp in cache_parts:
                    lines.append(f"  {cp}")
            else:
                lines.append("Cache: no active caches")

            lines.append("")
            lines.append(self._format_stats_table(stats))
            await ctx.send("\n".join(lines))

    def _format_stats_table(self, stats: dict) -> str:
        """Format usage stats dict into a Discord-friendly code block."""
        def fmt_tokens(t):
            if t >= 1_000_000:
                return f"{t/1_000_000:.1f}M"
            elif t >= 1000:
                return f"{t/1000:.0f}K"
            return str(t)

        total_7d = {"calls": 0, "in": 0, "out": 0, "cost": 0.0}
        total_all = {"calls": 0, "in": 0, "out": 0, "cost": 0.0}

        rows = []
        for cmd in ("clai", "sclai", "compaction"):
            s = stats.get(cmd, {"7d": {"calls": 0, "in": 0, "out": 0, "cost": 0.0},
                                "all": {"calls": 0, "in": 0, "out": 0, "cost": 0.0}})
            s7 = s["7d"]
            sa = s["all"]
            label = f"!{cmd}" if cmd != "compaction" else "compact"

            rows.append((label, s7, sa))
            for k in ("calls", "in", "out", "cost"):
                total_7d[k] += s7[k]
                total_all[k] += sa[k]

        lines_out = ["```"]
        lines_out.append(f"{'':9s} {'calls':>8s}  {'in':>8s}  {'out':>8s}  {'cost':>8s}")
        lines_out.append("─" * 42)
        for label, s7, sa in rows:
            lines_out.append(
                f"{label:9s} {sa['calls']:>8d}  "
                f"{fmt_tokens(sa['in']):>8s}  {fmt_tokens(sa['out']):>8s}  "
                f"${sa['cost']:>7.2f}"
            )
        lines_out.append("─" * 42)
        lines_out.append(
            f"{'total':9s} {total_all['calls']:>8d}  "
            f"{fmt_tokens(total_all['in']):>8s}  {fmt_tokens(total_all['out']):>8s}  "
            f"${total_all['cost']:>7.2f}"
        )
        if any(total_7d[k] for k in ("calls", "in", "out")):
            lines_out.append("")
            lines_out.append(f"{'7d':9s} {total_7d['calls']:>8d}  "
                f"{fmt_tokens(total_7d['in']):>8s}  {fmt_tokens(total_7d['out']):>8s}  "
                f"${total_7d['cost']:>7.2f}")
        lines_out.append("```")
        return "\n".join(lines_out)

    # ── Auth Management Commands ─────────────────────────────────────

    @commands.command(name="copilot-auth")
    @is_bot_admin()
    async def copilot_auth(self, ctx):
        """Start GitHub device code flow to authenticate Copilot (Bot Admin only).

        Displays a code and URL. Open the URL in a browser, enter the code,
        and authorize the app. The bot will detect authorization automatically.
        """
        if self.provider._pending_device_flow:
            await ctx.reply(
                "⚠️ A device flow is already in progress. "
                "Please complete or wait for it to expire before starting a new one."
            )
            return

        try:
            flow = await self.provider.start_device_flow()
        except Exception as e:
            await ctx.reply(f"❌ Failed to start device flow: {e}")
            return

        user_code = flow["user_code"]
        verification_uri = flow["verification_uri"]
        expires_in = flow.get("expires_in", 900)

        embed = discord.Embed(
            title="🔑 GitHub Copilot Authentication",
            description=(
                f"**1.** Open **{verification_uri}**\n"
                f"**2.** Enter the code below\n"
                f"**3.** Authorize the application\n\n"
                f"This code expires in {expires_in // 60} minutes."
            ),
            color=discord.Color.blue(),
        )
        embed.add_field(name="Code", value=f"```\n{user_code}\n```", inline=False)
        embed.set_footer(text="Waiting for authorization…")
        status_msg = await ctx.reply(embed=embed)

        # Poll in background so the bot stays responsive
        try:
            await self.provider.poll_device_flow()
        except Exception as e:
            fail_embed = discord.Embed(
                title="🔑 GitHub Copilot Authentication",
                description=f"❌ Authentication failed: {e}",
                color=discord.Color.red(),
            )
            await status_msg.edit(embed=fail_embed)
            return

        success_embed = discord.Embed(
            title="🔑 GitHub Copilot Authentication",
            description="✅ Authenticated successfully! Copilot commands are ready to use.",
            color=discord.Color.green(),
        )
        await status_msg.edit(embed=success_embed)

    @commands.command(name="copilot-auth-status")
    @is_bot_admin()
    async def copilot_auth_status(self, ctx):
        """Check current Copilot authentication status (Bot Admin only)."""
        status = self.provider.auth_status()

        if not status["has_oauth"]:
            embed = discord.Embed(
                title="🔑 Copilot Auth Status",
                description="❌ **Not authenticated.** Use `!copilot-auth` to set up.",
                color=discord.Color.red(),
            )
            await ctx.reply(embed=embed)
            return

        lines = ["✅ GitHub OAuth token present"]

        if status["has_api_token"]:
            if status["api_token_valid"]:
                expires_ms = status["api_token_expires"]
                remaining = (expires_ms - time.time() * 1000) / 60_000
                lines.append(f"✅ API token valid ({remaining:.0f} min remaining)")
            else:
                lines.append("⚠️ API token expired (will auto-refresh on next use)")
        else:
            lines.append("ℹ️ No cached API token (will be fetched on next use)")

        embed = discord.Embed(
            title="🔑 Copilot Auth Status",
            description="\n".join(lines),
            color=discord.Color.green(),
        )
        await ctx.reply(embed=embed)

    @commands.command(name="copilot-deauth")
    @is_bot_admin()
    async def copilot_deauth(self, ctx):
        """Remove stored Copilot credentials (Bot Admin only)."""
        status = self.provider.auth_status()
        if not status["has_oauth"] and not status["has_api_token"]:
            await ctx.reply("ℹ️ No credentials are currently stored.")
            return

        self.provider.clear_auth()
        await ctx.reply("🗑️ Copilot credentials cleared. Use `!copilot-auth` to re-authenticate.")

async def setup(bot):
    await bot.add_cog(Copilot(bot))
