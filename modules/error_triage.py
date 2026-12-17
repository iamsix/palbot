"""Event-driven error triage (issue #292).

On a command error, compute a stable signature (reusing bug_signature) and the
first time a signature is seen, ask the LLM to triage it and post a review
message to the designated channel. Repeat signatures are skipped so one crash
doesn't spam the channel; if the LLM is unavailable the signature + traceback
are posted once with a "triage pending" marker. The signature is only
persisted after a successful post, so a failed send never burns it.
"""

import asyncio
import json
import os

from modules.github_issues import _code_fence, bug_signature

REVIEW_CHANNEL = "ai-dalle-spam"
_SEEN_PATH = os.path.join("logfiles", "seen_error_signatures.json")
_LLM_TIMEOUT = 30
_DISCARD_LIMIT = 2000

# Signatures currently being triaged, so a concurrent or re-entrant call for
# the same crash can't double-post or triage the triage (recursion guard).
_in_flight = set()

# Held references to in-flight triage tasks so asyncio can't GC them
# mid-execution (the fire-and-forget create_task result is otherwise dropped).
_tasks = set()


def spawn(bot, error_text, channel_name=REVIEW_CHANNEL):
    """Fire-and-forget wrapper: schedule handle_error and hold the task ref."""
    task = asyncio.create_task(handle_error(bot, error_text, channel_name))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return task


def _load_seen():
    try:
        with open(_SEEN_PATH, encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, list):
            return set(data)
        return set()
    except (OSError, ValueError):
        return set()


def _save_seen(seen):
    """Atomic write (temp + replace) so a crash mid-write can't leave a
    corrupt file that would silently reset all dedup and re-post everything."""
    os.makedirs(os.path.dirname(_SEEN_PATH) or ".", exist_ok=True)
    tmp = _SEEN_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(sorted(seen), fh)
    os.replace(tmp, _SEEN_PATH)


def _find_channel(bot, name):
    import discord
    for guild in getattr(bot, "guilds", None) or []:
        ch = discord.utils.get(guild.text_channels, name=name)
        if ch is not None:
            return ch
    return None


async def _llm_triage(bot, error_text):
    """Best-effort LLM triage; returns a review string or None on failure."""
    try:
        from google import genai
        keys = list(getattr(bot.config, "gemini_keys", None) or [])
        if not keys:
            return None
        client = genai.Client(api_key=keys[0])
        resp = await asyncio.wait_for(
            client.aio.models.generate_content(
                model="gemini-3.5-flash-lite",
                contents=(
                    "Triage this error in 1-3 sentences: state whether it is "
                    "still live in the source and whether a fix already "
                    "exists.\n\n" + error_text),
            ),
            timeout=_LLM_TIMEOUT,
        )
        return (getattr(resp, "text", None) or "").strip() or None
    except Exception:
        return None


def _message(body, sig, error_text):
    """Fit the review post inside Discord's 2000-char limit."""
    fence = _code_fence(error_text)
    head = f"🔍 **Error triage** — `{sig}`\n{body}\n\n{fence}\n"
    tail = "\n" + fence
    budget = max(0, _DISCARD_LIMIT - len(head) - len(tail))
    return head + error_text[:1500][:budget] + tail


async def handle_error(bot, error_text, channel_name=REVIEW_CHANNEL):
    """Triage one error event. Returns 'duplicate', 'posted', 'no-channel',
    or 'error'. Never raises: the caller fires this fire-and-forget."""
    sig = bug_signature(error_text)
    if sig in _in_flight:
        return "duplicate"
    _in_flight.add(sig)
    try:
        seen = _load_seen()
        if sig in seen:
            return "duplicate"
        review = await _llm_triage(bot, error_text)
        channel = _find_channel(bot, channel_name)
        if channel is None:
            # Nothing to post to: don't consume the signature so a later run
            # (once the channel exists) can still report it.
            return "no-channel"
        body = review if review else "triage pending"
        await channel.send(_message(body, sig, error_text))
        # Persist only after a successful post, so a failed send (permissions,
        # oversized, restart) doesn't burn the signature with zero output.
        seen.add(sig)
        _save_seen(seen)
        return "posted"
    except Exception:
        return "error"
    finally:
        _in_flight.discard(sig)