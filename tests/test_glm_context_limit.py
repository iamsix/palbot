"""GLM dynamic context caps: python -m unittest discover -s tests -p test_glm_context_limit.py."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from modules.ai_cache import SETTINGS_SPEC
from modules.copilot import Copilot
from modules.llm_providers import OpenAIProvider
from modules.llm_providers.openai import (CONTEXT_OVERHEAD_TOKENS,
                                          _caps_from_props_payload,
                                          _context_caps_from_models)


class GLMContextLimitTests(unittest.IsolatedAsyncioTestCase):
    def test_no_hardcoded_context_cap(self):
        provider = OpenAIProvider(Mock())
        # Nothing discovered yet: no cap, and the setting is the fallback.
        self.assertIsNone(provider.context_limit_for("anything"))
        self.assertEqual(provider.resolve_context_limit("m", {}), 20000)

    def test_caps_parsed_from_gateway_payload(self):
        caps = _context_caps_from_models([
            {"id": "qwen4", "max_prompt_tokens": 100000,
             "max_model_len": 100000},
            {"id": "other", "max_model_len": 50000},
            {"id": "junk"},
        ])
        self.assertEqual(caps, {"qwen4": 100000,
                               "other": 50000 - CONTEXT_OVERHEAD_TOKENS})

    def test_props_caps_parsed_llama_and_qengine(self):
        # llama.cpp advertises only default_generation_settings.n_ctx
        llama = _caps_from_props_payload(
            {"model_alias": "llama",
             "default_generation_settings": {"n_ctx": 50000}})
        self.assertEqual(llama, {"llama": 50000 - CONTEXT_OVERHEAD_TOKENS})
        # qengine repeats the /v1/models limit fields at the top level
        qe = _caps_from_props_payload(
            {"model_alias": "qwen4", "max_prompt_tokens": 100000,
             "default_generation_settings": {"n_ctx": 100000}})
        self.assertEqual(qe, {"qwen4": 100000})
        self.assertEqual(_caps_from_props_payload({}), {})

    def test_props_caps_string_fields_are_coerced(self):
        # Gateways may advertise /props limits as JSON strings, just like
        # /v1/models; overflow/inf values must be rejected, not crash.
        self.assertEqual(
            _caps_from_props_payload({"model_alias": "m",
                                      "max_prompt_tokens": "100000"}),
            {"m": 100000})
        # Top-level max_model_len is used as-is (only n_ctx, below, gets
        # the overhead reserve).
        self.assertEqual(
            _caps_from_props_payload({"model_alias": "m",
                                      "max_model_len": "90000"}),
            {"m": 90000})
        self.assertEqual(
            _caps_from_props_payload(
                {"model_alias": "llama",
                 "default_generation_settings": {"n_ctx": "50000"}}),
            {"llama": 50000 - CONTEXT_OVERHEAD_TOKENS})
        self.assertEqual(
            _caps_from_props_payload({"model_alias": "m",
                                      "max_prompt_tokens": float("inf"),
                                      "max_model_len": "junk"}),
            {})
        self.assertEqual(
            _caps_from_props_payload({"model_alias": "m",
                                      "max_prompt_tokens": True}),
            {})

    async def test_props_fallback_when_models_silent(self):
        provider = OpenAIProvider(Mock())
        provider._get_gateway_json = AsyncMock(side_effect=[
            {"data": []},  # /v1/models advertises nothing
            {"model_alias": "llama",
             "default_generation_settings": {"n_ctx": 50000}},
        ])
        await provider.refresh_context_limits(force=True)
        self.assertEqual(provider.context_limit_for("llama"),
                         50000 - CONTEXT_OVERHEAD_TOKENS)

    def test_single_model_gateway_falls_back_by_alias(self):
        provider = OpenAIProvider(Mock())
        provider._context_limits = {"qwen4": 100000}
        provider._context_limits_url = provider.base_url
        self.assertEqual(provider.context_limit_for("qwen4"), 100000)
        self.assertEqual(provider.context_limit_for("alias"), 100000)
        provider._context_limits = {"a": 1, "b": 2}
        self.assertIsNone(provider.context_limit_for("c"))

    def test_max_context_tokens_setting_allows_500k(self):
        default_val, min_val, max_val = SETTINGS_SPEC["max_context_tokens"]
        self.assertGreaterEqual(max_val, 500000)
        self.assertEqual(min_val, 5000)
        self.assertEqual(default_val, 20000)  # unchanged for clai/sclai

    def _copilot_with_cap(self, cap):
        copilot = Copilot.__new__(Copilot)
        provider = OpenAIProvider(Mock())
        provider._context_limits = {"glm": cap}
        provider._context_limits_url = provider.base_url
        provider.refresh_context_limits = AsyncMock()
        copilot.glm_provider = provider
        return copilot

    def _ctx(self):
        author = SimpleNamespace(id=3, display_name="Alice", roles=[])
        return SimpleNamespace(
            guild=SimpleNamespace(id=1), author=author,
            channel=SimpleNamespace(id=2),
        )

    async def test_glm_image_budget_uses_dynamic_cap(self):
        copilot = self._copilot_with_cap(500000)
        copilot._collect_recent_images = AsyncMock(return_value=[
            {"url": "data:image/png;base64,AAA", "sender": "a",
             "filename": "a.png", "tokens": 300000},
        ])
        settings = {key: spec[0] for key, spec in SETTINGS_SPEC.items()}
        settings["image_lookback"] = 10
        settings["glm_model"] = "glm"
        debug_parts = []
        # ~200k tokens of ask+system; under the 500k gateway cap the
        # 300k-token image must be dropped only by the remainder budget,
        # and under a 100k fallback cap it would always drop.
        content, system_prompt, image_tokens = await copilot._build_glm_user_content(
            self._ctx(), "x" * 800000, "sys", settings, debug_parts, show_debug=True)
        self.assertEqual(image_tokens, 0)
        self.assertIn("imgs_dropped=1(context_limit)", debug_parts)

    async def test_glm_image_kept_when_within_dynamic_cap(self):
        copilot = self._copilot_with_cap(500000)
        copilot._collect_recent_images = AsyncMock(return_value=[
            {"url": "data:image/png;base64,AAA", "sender": "a",
             "filename": "a.png", "tokens": 200000},
        ])
        settings = {key: spec[0] for key, spec in SETTINGS_SPEC.items()}
        settings["image_lookback"] = 10
        settings["glm_model"] = "glm"
        debug_parts = []
        # ask ~10k tokens + small system prompt; 500k - ~12k leaves room
        # for a 200k-token image (a 100k fallback cap would drop it).
        content, system_prompt, image_tokens = await copilot._build_glm_user_content(
            self._ctx(), "x" * 40000, "sys", settings, debug_parts, show_debug=True)
        self.assertEqual(image_tokens, 200000)
        self.assertIn("imgs=1(~200000tok)", debug_parts)
        self.assertNotIn("imgs_dropped", " ".join(debug_parts))

    async def test_setting_fallback_when_gateway_silent(self):
        # No discovered caps: the per-channel setting decides the budget.
        copilot = Copilot.__new__(Copilot)
        provider = OpenAIProvider(Mock())
        provider.refresh_context_limits = AsyncMock()
        copilot.glm_provider = provider
        copilot._collect_recent_images = AsyncMock(return_value=[
            {"url": "data:image/png;base64,AAA", "sender": "a",
             "filename": "a.png", "tokens": 200000},
        ])
        settings = {key: spec[0] for key, spec in SETTINGS_SPEC.items()}
        settings["image_lookback"] = 10
        settings["glm_model"] = "glm"
        settings["max_context_tokens"] = 500000
        debug_parts = []
        content, system_prompt, image_tokens = await copilot._build_glm_user_content(
            self._ctx(), "x" * 40000, "sys", settings, debug_parts, show_debug=True)
        self.assertEqual(image_tokens, 200000)


if __name__ == "__main__":
    unittest.main()