"""GLM context budget bump: python -m unittest discover -s tests -p test_glm_context_limit.py."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from modules.ai_cache import SETTINGS_SPEC
from modules.copilot import Copilot
from modules.llm_providers import OpenAIProvider


class GLMContextLimitTests(unittest.IsolatedAsyncioTestCase):
    def test_openai_provider_advertises_500k_context(self):
        provider = OpenAIProvider(Mock())
        self.assertEqual(provider.max_context_tokens, 500000)

    def test_max_context_tokens_setting_allows_500k(self):
        default_val, min_val, max_val = SETTINGS_SPEC["max_context_tokens"]
        self.assertGreaterEqual(max_val, 500000)
        self.assertEqual(min_val, 5000)
        self.assertEqual(default_val, 20000)  # unchanged for clai/sclai

    async def test_glm_image_budget_uses_provider_limit(self):
        copilot = Copilot.__new__(Copilot)
        copilot.glm_provider = OpenAIProvider(Mock())
        copilot._collect_recent_images = AsyncMock(return_value=[
            {"url": "data:image/png;base64,AAA", "sender": "a",
             "filename": "a.png", "tokens": 300000},
        ])
        author = SimpleNamespace(id=3, display_name="Alice", roles=[])
        ctx = SimpleNamespace(
            guild=SimpleNamespace(id=1), author=author,
            channel=SimpleNamespace(id=2),
        )
        settings = {key: spec[0] for key, spec in SETTINGS_SPEC.items()}
        settings["image_lookback"] = 10
        debug_parts = []
        # ~200k tokens of ask+system; under the 500k provider cap the
        # 300k-token image must be dropped only by the remainder budget,
        # and under the old 100k fallback cap it would always drop.
        content, system_prompt, image_tokens = await copilot._build_glm_user_content(
            ctx, "x" * 800000, "sys", settings, debug_parts, show_debug=True)
        self.assertEqual(image_tokens, 0)
        self.assertIn("imgs_dropped=1(context_limit)", debug_parts)

    async def test_glm_image_kept_when_within_500k(self):
        copilot = Copilot.__new__(Copilot)
        copilot.glm_provider = OpenAIProvider(Mock())
        copilot._collect_recent_images = AsyncMock(return_value=[
            {"url": "data:image/png;base64,AAA", "sender": "a",
             "filename": "a.png", "tokens": 200000},
        ])
        author = SimpleNamespace(id=3, display_name="Alice", roles=[])
        ctx = SimpleNamespace(
            guild=SimpleNamespace(id=1), author=author,
            channel=SimpleNamespace(id=2),
        )
        settings = {key: spec[0] for key, spec in SETTINGS_SPEC.items()}
        settings["image_lookback"] = 10
        debug_parts = []
        # ask ~10k tokens + small system prompt; 500k - ~12k leaves room
        # for a 200k-token image (the old 100k fallback cap would drop it).
        content, system_prompt, image_tokens = await copilot._build_glm_user_content(
            ctx, "x" * 40000, "sys", settings, debug_parts, show_debug=True)
        self.assertEqual(image_tokens, 200000)
        self.assertIn("imgs=1(~200000tok)", debug_parts)
        self.assertNotIn("imgs_dropped", " ".join(debug_parts))


if __name__ == "__main__":
    unittest.main()