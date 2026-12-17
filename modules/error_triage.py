"""Event-driven error triage (issue #292).

On a command error, compute a stable signature (reusing bug_signature) and the
first time a signature is seen, ask the LLM to triage it and post a review
message to the designated channel. Repeat signatures are skipped so one crash
doesn't spam the channel; if the LLM is unavailable the signature + traceback
are posted once with a "triage pending" marker.
"""

import json
import os
import traceback

from modules.github_issues import bug_signature

REVIEW_CHANNEL = "ai-dalle-spam"
_SEEN_PATH = os.path.join("logfiles", "seen_error_signatures.json")

# Signatures currently being triaged, so a concurrent or re-entrant call for
# the same crash can't double-post or triage the triage (recursion guard).
_in_flight = set()


def _load_seen():
    try:
        with open(_SEEN_PATH, encoding="utf-8") as fh:
            return set(json.load(fh))
    except (OSError, ValueError):
        return set()


def _save_seen(seen):
    os.makedirs(os.path.dirname(_SEEN_PATH) or ".", exist_ok=True)
    with open(_SEEN_PATH, "w", encoding="utf-8") as fh:
        json.dump(sorted(seen), fh)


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
        resp = await client.aio.models.generate_content(
            model="gemini-3.5-flash-lite",
            contents=(
                "Triage this error in 1-3 sentences: is it still live in the "
                "source, and does a fix already exist?\n\n" + error_text),
        )
        return (getattr(resp, "text", None) or "").strip() or None
    except Exception:
        return None


async def handle_error(bot, error_text, channel_name=REVIEW_CHANNEL):
    """Triage one error event. Returns 'duplicate' or 'posted'."""
    sig = bug_signature(error_text)
    if sig in _in_flight:
        return "duplicate"
    seen = _load_seen()
    if sig in seen:
        return "duplicate"
    _in_flight.add(sig)
    try:
        seen.add(sig)
        _save_seen(seen)
        review = await _llm_triage(bot, error_text)
        try:
            channel = _find_channel(bot, channel_name)
            if channel is not None:
                body = review if review else "triage pending"
                await channel.send(
                    f"**{body}**\n`{sig}`\n```\n{error_text[:1500]}\n```")
        except Exception:
            pass  # triage is best-effort; never raise into the fire-and-forget task
        return "posted"
    finally:
        _in_flight.discard(sig)