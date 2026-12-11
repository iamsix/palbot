"""OpenAI-compatible provider implementation.

Supports OpenAI API-compatible endpoints (e.g., llama.cpp server, GLM-4.7 Flash).
"""

import time
from typing import Dict, Tuple
from aiohttp import ClientSession, ClientTimeout

from .base import LLMProvider, estimate_tokens, calculate_cost

# Headroom kept for the system prompt and reply when a gateway only
# advertises the total conversation context (max_model_len) rather than a
# prompt-only budget.
CONTEXT_OVERHEAD_TOKENS = 4096
# How long discovered context caps stay trusted before re-checking /models.
CONTEXT_CACHE_TTL_S = 300.0


def _context_caps_from_models(data: list) -> Dict[str, int]:
    """Per-model prompt budgets from a /v1/models payload (qengine fields).

    max_prompt_tokens is already the prompt-only budget; when a gateway only
    advertises max_model_len (prompt + reply of one conversation), subtract
    the overhead reserve. Models without either are skipped.
    """
    caps = {}
    for entry in data or []:
        model = entry.get("id")
        cap = entry.get("max_prompt_tokens")
        if cap is None and entry.get("max_model_len"):
            cap = entry["max_model_len"] - CONTEXT_OVERHEAD_TOKENS
        if model and cap:
            caps[model] = int(cap)
    return caps


class OpenAIProvider(LLMProvider):
    """OpenAI-compatible API provider."""

    def __init__(self, bot, base_url: str = "https://llm.00id.net/v1", api_key: str = None):
        """Initialize OpenAI provider.

        Args:
            bot: Discord bot instance
            base_url: Base URL for API (default: https://llm.00id.net/v1)
            api_key: API key for authentication (optional)
        """
        self.bot = bot
        self.base_url = base_url
        self.api_key = api_key or "sk-no-key-required"  # Some servers don't require auth
        # Context caps discovered from the gateway (/v1/models), never hardcoded:
        # qengine advertises max_model_len / max_prompt_tokens per model. Empty
        # until discovered (or when the endpoint advertises nothing), in which
        # case resolve_context_limit falls back to the per-channel setting.
        self._context_limits: Dict[str, int] = {}
        self._context_fetched_at = 0.0

    async def refresh_context_limits(self, force: bool = False) -> Dict[str, int]:
        """Cache the context caps the gateway advertises for its models.

        Best-effort: an endpoint without qengine-style metadata simply leaves
        the cache empty and callers fall back to configured settings.
        """
        now = time.monotonic()
        if (not force and self._context_limits
                and now - self._context_fetched_at < CONTEXT_CACHE_TTL_S):
            return self._context_limits
        try:
            api_key, base_url = await self.get_auth()
            async with ClientSession() as session:
                async with session.get(
                    f"{base_url}/models",
                    headers={"Authorization": f"Bearer {api_key}"},
                    timeout=ClientTimeout(total=5),
                ) as resp:
                    if resp.status != 200:
                        return self._context_limits
                    data = (await resp.json()).get("data") or []
        except Exception as exc:  # unreachable gateway: keep old/empty cache
            self.bot.logger.debug(f"glm context discovery failed: {exc}")
            return self._context_limits
        caps = _context_caps_from_models(data)
        if caps:
            self._context_limits = caps
            self._context_fetched_at = now
        return self._context_limits

    def context_limit_for(self, model: str):
        """The gateway-advertised prompt budget for `model`, if known."""
        if model in self._context_limits:
            return self._context_limits[model]
        if len(self._context_limits) == 1:  # single-model gateway: alias-proof
            return next(iter(self._context_limits.values()))
        return None

    def resolve_context_limit(self, model: str, settings: dict) -> int:
        """Dynamic gateway cap wins; otherwise the per-channel setting."""
        return (self.context_limit_for(model)
                or settings.get("max_context_tokens", 20000))

    async def get_auth(self) -> Tuple[str, str]:
        """Get authentication credentials.

        Args:
            Returns:
                tuple[str, str]: (api_key, base_url)
        """
        return self.api_key, self.base_url

    async def chat(self, payload: Dict) -> Dict:
        """Send a chat completion request to OpenAI-compatible API.

        Args:
            payload: Full request payload with 'messages', 'model', 'max_tokens' keys

        Returns:
            dict: API response
        """
        api_key, base_url = await self.get_auth()

        async with ClientSession() as session:
            async with session.post(
                f"{base_url}/chat/completions",
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                json=payload
            ) as resp:
                if resp.status != 200:
                    error_text = await resp.text()
                    raise Exception(f"API error {resp.status}: {error_text[:200]}")
                return await resp.json()

    def estimate_tokens(self, text: str) -> int:
        """Estimate token count for text.

        Args:
            text: Text to estimate

        Returns:
            int: Estimated token count
        """
        return estimate_tokens(text)

    def calculate_cost(
        self,
        model: str,
        input_tokens: int,
        output_tokens: int,
        cached_tokens: int = 0,
        pricing: tuple | None = None
    ) -> float:
        """Calculate API cost for a request.

        Args:
            model: Model identifier
            input_tokens: Number of input tokens
            output_tokens: Number of output tokens
            cached_tokens: Number of tokens from cache (discounted rate)
            pricing: Optional (input, output, cache-read) $/M-token rate override

        Returns:
            float: Cost in USD
        """
        return calculate_cost(model, input_tokens, output_tokens, cached_tokens,
                              pricing=pricing)

    def __repr__(self):
        return (f"OpenAIProvider(base_url={self.base_url!r}, "
                f"max_context_tokens={self.max_context_tokens!r})")
