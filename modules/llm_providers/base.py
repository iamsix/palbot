"""Base class and utilities for LLM providers.

Defines the interface that all providers must implement.
"""

from abc import ABC, abstractmethod
from typing import List, Dict, Tuple


class LLMProvider(ABC):
    """Abstract base class for LLM providers."""

    @abstractmethod
    async def get_auth(self) -> Tuple[str, str]:
        """Return (token, base_url) for API authentication.

        Returns:
            tuple[str, str]: Authentication credentials
        """
        pass

    @abstractmethod
    async def chat(self, payload: Dict) -> Dict:
        """Send a chat completion request.

        Args:
            payload: Full request payload dict with 'messages', 'model', 'max_tokens' keys

        Returns:
            dict: Response from API with 'choices' containing message content and usage info
        """
        pass

    @abstractmethod
    def estimate_tokens(self, text: str) -> int:
        """Estimate token count for text.

        Args:
            text: Text to estimate

        Returns:
            int: Estimated token count
        """
        pass

    @abstractmethod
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
        pass

    def resolve_context_limit(self, model: str, settings: dict) -> int:
        """Context budget for `model` when the provider has no dynamic cap.

        Providers whose gateway advertises per-model context (e.g. qengine via
        /v1/models) override this; the default defers to the per-channel
        max_context_tokens setting.
        """
        return settings.get("max_context_tokens", 20000)


# Token estimation utilities
def estimate_tokens(text: str) -> int:
    """Rough token count heuristic.

    Args:
        text: Text to estimate

    Returns:
        int: Estimated token count
    """
    return int(len(text) / 4)


def calculate_cost(
    model: str,
    input_tokens: int,
    output_tokens: int,
    cached_tokens: int = 0,
    pricing: tuple | None = None
) -> float:
    """Calculate USD cost for an API call.

    Args:
        model: Model identifier
        input_tokens: Number of input tokens
        output_tokens: Number of output tokens
        cached_tokens: Number of tokens from cache (discounted rate)
        pricing: Optional (input, output, cache-read) $/M-token rate override;
            takes precedence over model-name matching

    Returns:
        float: Cost in USD
    """
    if pricing is not None:
        # Explicit pricing override (e.g. configured GLM rates) wins over
        # model-name matching
        price_in, price_out, price_cache = pricing
    else:
        # Default pricing (fallback)
        price_in, price_out, price_cache = 10.0, 30.0, 1.0

        # Provider-specific pricing
        if model.startswith("claude-opus"):
            price_in, price_out, price_cache = 5.0, 25.0, 0.50
        elif model.startswith("claude-sonnet"):
            price_in, price_out, price_cache = 3.0, 15.0, 0.30
        elif "glm" in model.lower() or "gemma" in model.lower():
            # Local LLM on RTX 4090: ~$2-3/M tokens electricity cost
            # Prompt eval is ~4x faster than generation, so input is cheaper
            price_in, price_out, price_cache = 0.50, 3.00, 0.0

    uncached_in = max(0, input_tokens - cached_tokens)
    return (uncached_in * price_in + cached_tokens * price_cache +
            output_tokens * price_out) / 1_000_000
