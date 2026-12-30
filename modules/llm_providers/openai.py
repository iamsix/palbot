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


def _coerce_int(value):
    """int(value) for endpoint-supplied numbers, or None when unusable.

    Gateways may advertise these fields as JSON strings ("262144");
    booleans and non-numeric values are not context sizes.
    """
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        # int(float("inf")) raises OverflowError, not ValueError: a JSON
        # 1e999 parses to inf and must be rejected like any other junk.
        return None


def _context_caps_from_models(data: list) -> Dict[str, int]:
    """Per-model prompt budgets from a /v1/models payload (qengine fields).

    max_prompt_tokens is already the prompt-only budget; when a gateway only
    advertises a total context (max_model_len or context_length, prompt +
    reply of one conversation), subtract the overhead reserve. Models
    without any of the three are skipped.
    """
    caps = {}
    for entry in data or []:
        model = entry.get("id")
        cap = _coerce_int(entry.get("max_prompt_tokens"))
        if cap is None:
            total = _coerce_int(entry.get("max_model_len"))
            if total is None:
                total = _coerce_int(entry.get("context_length"))
            if total is not None:
                cap = total - CONTEXT_OVERHEAD_TOKENS
        if model and cap and cap > 0:
            caps[model] = cap
    return caps


def _caps_from_props_payload(payload: dict) -> Dict[str, int]:
    """Per-model prompt budget from a /props payload.

    QEngine repeats the /v1/models limit fields at the top level; llama.cpp
    only advertises the served context as default_generation_settings.n_ctx
    (prompt + reply of one sequence), which gets the same overhead reserve.
    """
    gen = payload.get("default_generation_settings") or {}
    cap = _coerce_int(payload.get("max_prompt_tokens"))
    if cap is None:
        cap = _coerce_int(payload.get("max_model_len"))
    if cap is None:
        n_ctx = _coerce_int(gen.get("n_ctx"))
        if n_ctx is not None:
            cap = n_ctx - CONTEXT_OVERHEAD_TOKENS
    alias = payload.get("model_alias")
    if alias and cap and cap > 0:
        return {alias: cap}
    return {}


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
        # Raw /v1/models entries from the last successful refresh, kept for
        # catalog display (!models); empty until discovered. The URL is the
        # endpoint they were captured from: model_catalog() hides the catalog
        # once the provider is re-pointed elsewhere, so a failed refresh
        # against a new gateway can't show the old gateway's models.
        self._model_catalog: list = []
        self._model_catalog_url: str = ""
        # The endpoint the context caps were discovered from; caps from a
        # different gateway must never be reported for this one.
        self._context_limits_url: str = ""

    async def refresh_context_limits(self, force: bool = False) -> Dict[str, int]:
        """Cache the context caps the gateway advertises for its models.

        Best-effort: an endpoint without qengine-style metadata simply leaves
        the cache empty and callers fall back to configured settings.
        """
        _api_key, base_url = await self.get_auth()
        now = time.monotonic()
        # Positive and negative results are both cached for the TTL: a
        # caps-less endpoint that answered successfully is not re-probed
        # on every call until the TTL expires.
        if (not force and self._context_limits_url == base_url
                and self._context_fetched_at
                and now - self._context_fetched_at < CONTEXT_CACHE_TTL_S):
            return self.context_caps()
        # /props lives at the server root; the configured base_url ends in /v1.
        props_root = base_url[:-3] if base_url.endswith("/v1") else base_url
        data = await self._get_gateway_json(f"{base_url}/models")
        entries = []
        models_ok = isinstance(data, dict)
        if models_ok:
            # A successful response replaces the catalog even when empty: a
            # gateway that removed all its models must not keep advertising
            # the old list. Only a failed (None) or malformed response keeps
            # the stale cache.
            raw = data.get("data")
            entries = [e for e in (raw if isinstance(raw, list) else [])
                       if isinstance(e, dict)]
            self._model_catalog = entries
            self._model_catalog_url = base_url
        caps = _context_caps_from_models(entries)
        props_ok = False
        if not caps:
            # llama.cpp servers carry no context metadata on /v1/models;
            # their /props advertises the served n_ctx.
            props = await self._get_gateway_json(f"{props_root}/props")
            props_ok = isinstance(props, dict)
            if props_ok:
                caps = _caps_from_props_payload(props)
        if caps:
            self._context_limits = caps
            self._context_limits_url = base_url
            self._context_fetched_at = now
        elif models_ok and props_ok:
            # Both endpoints answered successfully and advertise no caps:
            # the previous caps are stale, not merely unrefreshed. Cache
            # the negative result for the TTL (see the fast path above).
            self._context_limits = {}
            self._context_limits_url = base_url
            self._context_fetched_at = now
        return self.context_caps()

    async def _get_gateway_json(self, url: str):
        """GET a gateway endpoint; None on any failure (discovery is best-effort)."""
        try:
            api_key, _ = await self.get_auth()
            async with ClientSession() as session:
                async with session.get(
                    url,
                    headers={"Authorization": f"Bearer {api_key}"},
                    timeout=ClientTimeout(total=5),
                ) as resp:
                    if resp.status != 200:
                        return None
                    return await resp.json()
        except Exception as exc:  # unreachable gateway: keep old/empty cache
            logger = getattr(getattr(self.bot, "logger", None), "debug", None)
            if logger is not None:
                logger(f"glm context discovery failed ({url}): {exc}")
            return None

    def model_catalog(self) -> list:
        """Raw /v1/models entries from the last refresh (may be empty).

        Empty when the catalog was captured from a different base_url than
        the provider is currently configured with.
        """
        if self._model_catalog_url != self.base_url:
            return []
        return list(self._model_catalog)

    def context_caps(self) -> Dict[str, int]:
        """Copy of the discovered per-model prompt budgets.

        Empty when the caps were discovered from a different endpoint than
        the provider is currently configured with.
        """
        if self._context_limits_url != self.base_url:
            return {}
        return dict(self._context_limits)

    def context_limit_for(self, model: str):
        """The gateway-advertised prompt budget for `model`, if known."""
        if self._context_limits_url != self.base_url:
            return None  # caps belong to another endpoint: not ours to report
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
                f"discovered_caps={len(self._context_limits)}, "
                f"catalog_models={len(self._model_catalog)})")
