# palbot
A simple discord bot based on the latest [discord.py](https://github.com/Rapptz/discord.py)

Documentation is terrible.
requirements.txt should be pretty good.
It's set up entirely as a docker container

trivia data comes from my fork of [j-archive jeopardy-parser](https://github.com/iamsix/jeopardy-parser) (modified to show the links for discord) forked from [the original](https://github.com/whymarrh/jeopardy-parser)

Currently uses config.py file to set the token and other bot info - I've provided a config.py.example file inside the config folder

## GLM images

`!glm <question>` and `!sglm <question>` send supported image attachments,
embed images, and image URLs using the same collection and downscaling helpers
as `!clai`. The configured OpenAI-compatible endpoint must support vision.
`!sglm` also includes web search results.

With `context on`, `image_lookback` (default 10) scans that many prior channel
messages **plus the command message**. `image_lookback 0` or `context off`
disables all images, including those on the command message. Bot Admins can
change these shared settings with `!claiconfig`.
Selected messages are processed oldest-to-newest, preserving attachment order
within each message, with command-message images last.

GLM omits images that would exceed the remaining `max_context_tokens` budget,
omitting historical images oldest-first and prioritizing command-message images.
Image costs are heuristic estimates, not exact GLM token counts.
Admin debug output reports included image
counts/estimates and budget omissions; API-reported usage takes precedence.
Text-only requests keep their original string payload, and images are treated
as background context unless the question specifically asks about them.

## Web search

Bot Admins can select `!claiconfig search_provider parallel` in a channel or
use **Clai misc** in `/aiconfig`. Restore `search_provider auto` for the default
Brave search (when configured) with Google fallback.

Parallel sends the original `!sclai` or `!sglm` question, or GLM's generated
`web_search` query, to `https://mcp.parallel.ai/mcp?tools=web_search` without an
API key. Queries can contain sensitive details from the conversation. Avoid
private information. Anonymous rate limits apply. Parallel uses source URLs
and excerpts within `search_max_tokens` without fetching pages or retrying
through another provider. GLM's separate `fetch_url` tool is unchanged.

## GLM tools

With `glm_tools_enabled` on (default), `!glm` offers the model native
OpenAI-compatible `tools`:

- `web_search` (query → configured search provider)
- `fetch_url` (a specific http(s) URL → readable page text)
- `search_history` (guild-wide Discord message search over the server's full
  history, for anything the injected context doesn't already cover)
- `query_message_log` (read-only SQL over the Logger cog's per-guild SQLite
  message archive in `logfiles/`, for counts/aggregates like "how many times
  did X mention Y"; single SELECT/WITH statement, 50-row cap, 3s timeout)

The model decides when to call them, guided by a static tool-boundary note
appended to the system prompt. Web tool calls execute through the same
grounding helpers as `!sglm` (`search_provider` setting,
`search_max_tokens` budget), up to `GLM_MAX_TOOL_ROUNDS` (2) tool rounds
per invocation. After the cap, pending tool calls get a budget-exhausted
note and one final tools-free call forces a text answer.

Page fetches use curl_cffi with Chrome impersonation first (many origins
403 plain aiohttp on TLS fingerprint alone), falling back to the shared
aiohttp session helper.

The endpoint must support tool calling. If it rejects the `tools` parameter
(HTTP 400/404/415/422/501 mentioning "tool"), `!glm` logs a debug note and
retries once without tools. Turn the feature off per channel with
`!glmconfig glm_tools_enabled off`.
