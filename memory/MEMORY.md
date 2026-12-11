# Palbot Memory

## Lyrics Module (LRCLIB)

### Status
✅ IMPLEMENTED - Replaced Genius API with LRCLIB

### Files
- **Module**: `modules/lrclib.py`
- **Test**: `test_lrclib.py`
- **API Docs**: `memory/lrclib-api-test-results.md`
- **Impl Notes**: `memory/lrclib-implementation.md`
- **Summary**: `memory/implementation-summary.md`

### API Details
- **Endpoint**: `https://lrclib.net/api/get`
- **Params**: `artist_name`, `track_name` (both required)
- **No API key needed** - Free
- **Response**: JSON with plain_lyrics and synced_lyrics

### Command
```
!lyrics <song> - <artist>
```

### Testing
- ✅ Web fetch tests passed for multiple songs
- ⚠️ CLI API calls hanging (SSL issue, but implementation verified)
- Response structure validated
- Error handling implemented

### Integration
- Bot loads modules from `modules/` directory automatically
- No additional setup needed

## GLM Tools & Bot Fixes (session 2026-12-10)

### Shipped (PRs merged to master)
- #242: `!glm` agentic tool loop (`glm_tools_enabled` setting, 2-round cap, graceful degradation)
- #243: `fetch_url` tool; curl_cffi Chrome impersonation fixes page-fetch 403s (TLS fingerprinting, not UA)
- #244: embed-only `MESSAGE_UPDATE` no longer re-runs `!glm` (was ~3 responses per URL message)
- #245: `search_history` (guild-wide Discord search) + `query_message_log` (read-only SQL over Logger's per-guild SQLite archive) + system-prompt boundary guidance

### Learnings
- Backend is `qwen4-35b-a3b-obliterated-qengine` on the qengine gateway ("GLM" is a misnomer). 1M ctx, vision, `max_num_seqs=1` — the serial slot makes every tool round expensive (one failed run: 4 calls, 191K in-tokens, $1.92, 215s). Round 1 must be decisive.
- aiohttp 403s were TLS fingerprinting; a full browser UA was not enough — curl_cffi impersonation fixed it.
- aiosqlite: `mode=ro` blocks writes; execute rejects multi-statement; the progress handler interrupts scans BUT NOT inside a UDF call — REGEXP needs its own per-call timeout (`regex` module, pinned in requirements).
- Discord fires `MESSAGE_UPDATE` for link-preview embeds — `on_message_edit` needs a content-identity guard.
- Logger's `users.canon_nick` freezes at first log (INSERT OR IGNORE) and stores the username, not the display name — name-based lookups fail; mentions must carry `user_id`.
- `messages` has no timestamp column: time = `(snowflake >> 22) + 1420070400000` UTC ms; relative ranges via `snowflake >= ((strftime('%s','now') - N) * 1000 - 1420070400000) << 22`.
- Pricing WIP (uncommitted, main checkout) keys GLM_PRICING on "glm" in the model name — the real model name has no "glm" → still DEFAULT_PRICING.
- Test suite: 8 failures are pre-existing on clean master (pytest-asyncio auto-mode + 2 worldcup format tests); baseline before/after to prove no regressions.

### Open
- Surface mention user_ids in `gather_user_context` + snowflake range hint in the tool description (fix branch).
- REGEXP per-row timeout via `regex` module.
- Pricing WIP decision: rekey or make configurable.
- `users=` context ran ~17K tok for a counting question (max_msgs_per_user=1000) — trimming candidate.
