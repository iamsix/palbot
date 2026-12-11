"""GLM pricing settings: python -m unittest discover -s tests -p test_glm_pricing_settings.py."""

import tempfile
import unittest

from modules.ai_cache import (
    AICache, GLM_DEFAULT_PRICING, SETTINGS_SPEC, calculate_cost,
    glm_pricing_from_settings)
from modules.llm_providers.base import calculate_cost as provider_calculate_cost


class GlmPricingSettingsTests(unittest.TestCase):
    def test_spec_has_float_pricing_settings(self):
        for key in ("glm_price_input", "glm_price_output", "glm_price_cache"):
            self.assertIn(key, SETTINGS_SPEC)
            default, _, _ = SETTINGS_SPEC[key]
            self.assertIsInstance(default, float)
        self.assertEqual(
            tuple(SETTINGS_SPEC[f"glm_price_{s}"][0]
                  for s in ("input", "output", "cache")),
            GLM_DEFAULT_PRICING)

    def test_pricing_defaults_when_unset(self):
        self.assertEqual(glm_pricing_from_settings({}), GLM_DEFAULT_PRICING)

    def test_pricing_reflects_configured_settings(self):
        settings = {"glm_price_input": 1.5, "glm_price_output": 2.0,
                    "glm_price_cache": 0.1}
        self.assertEqual(glm_pricing_from_settings(settings), (1.5, 2.0, 0.1))

    def test_invalid_pricing_values_fall_back(self):
        settings = {"glm_price_input": "abc", "glm_price_output": None}
        self.assertEqual(glm_pricing_from_settings(settings), GLM_DEFAULT_PRICING)

    def test_calculate_cost_pricing_override(self):
        # Configured GLM rates apply even when the model name has no "glm"
        self.assertEqual(
            calculate_cost("qwen4-flash", 1_000_000, 1_000_000, 0,
                           pricing=(0.5, 3.0, 0.0)),
            3.5)
        # Without an override, unknown models still use DEFAULT_PRICING
        self.assertEqual(calculate_cost("qwen4-flash", 1_000_000, 0), 10.0)

    def test_provider_calculate_cost_pricing_override(self):
        self.assertEqual(
            provider_calculate_cost("qwen4-flash", 1_000_000, 0, 0,
                                   pricing=(0.5, 3.0, 0.0)),
            0.5)
        self.assertEqual(provider_calculate_cost("qwen4-flash", 1_000_000, 0), 10.0)


class GlmPricingSettingsStoreTests(unittest.IsolatedAsyncioTestCase):
    async def test_float_setting_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cache = AICache(logdir=tmpdir)
            ok, err = await cache.set_setting(1, None, "glm_price_input", "0.75")
            self.assertTrue(ok, err)
            value = await cache.get_setting(1, None, "glm_price_input")
            self.assertEqual(value, 0.75)
            self.assertIsInstance(value, float)
            # Integer settings keep integer coercion
            ok, err = await cache.set_setting(1, None, "glm_max_output_tokens", "2500")
            self.assertTrue(ok, err)
            self.assertEqual(
                await cache.get_setting(1, None, "glm_max_output_tokens"), 2500)
            # Non-numeric is rejected for float settings
            ok, _err = await cache.set_setting(1, None, "glm_price_input", "abc")
            self.assertFalse(ok)
            await cache.close()

    async def test_log_usage_uses_pricing_override(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cache = AICache(logdir=tmpdir)
            await cache.log_usage(1, 2, "glm", 1_000_000, 0, "qwen4-flash",
                                  pricing=(0.5, 3.0, 0.0))
            db = await cache.get_db()
            cursor = await db.execute("SELECT cost_usd FROM usage_log")
            row = await cursor.fetchone()
            self.assertAlmostEqual(row["cost_usd"], 0.5)
            await cache.close()


if __name__ == "__main__":
    unittest.main()