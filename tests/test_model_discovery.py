"""Model discovery + catalog: python -m unittest discover -s tests -p test_model_discovery.py."""

import unittest
from unittest.mock import AsyncMock, Mock

from modules.copilot import _format_models_reply
from modules.llm_providers import OpenAIProvider
from modules.llm_providers.openai import (CONTEXT_OVERHEAD_TOKENS,
                                          _context_caps_from_models)


class ContextLengthDiscoveryTests(unittest.TestCase):
    def test_context_length_field_is_parsed(self):
        # The qengine-api-gateway advertises context_length, not max_model_len.
        caps = _context_caps_from_models([
            {"id": "qwen4", "context_length": 1048576},
        ])
        self.assertEqual(caps, {"qwen4": 1048576 - CONTEXT_OVERHEAD_TOKENS})

    def test_max_prompt_tokens_wins_over_context_length(self):
        caps = _context_caps_from_models([
            {"id": "m", "max_prompt_tokens": 1000, "context_length": 5000},
        ])
        self.assertEqual(caps, {"m": 1000})

    def test_max_model_len_wins_over_context_length(self):
        caps = _context_caps_from_models([
            {"id": "m", "max_model_len": 9000, "context_length": 5000},
        ])
        self.assertEqual(caps, {"m": 9000 - CONTEXT_OVERHEAD_TOKENS})


class ModelCatalogTests(unittest.IsolatedAsyncioTestCase):
    async def test_catalog_cached_from_gateway(self):
        provider = OpenAIProvider(Mock())
        entries = [{"id": "qwen4", "name": "Qwen4", "context_length": 1048576,
                    "availability": "available",
                    "architecture": {"input_modalities": ["text", "image"]}}]
        provider._get_gateway_json = AsyncMock(return_value={"data": entries})
        await provider.refresh_context_limits(force=True)
        self.assertEqual(provider.model_catalog(), entries)
        self.assertEqual(provider.context_caps(),
                         {"qwen4": 1048576 - CONTEXT_OVERHEAD_TOKENS})

    async def test_catalog_ignores_non_dict_entries(self):
        provider = OpenAIProvider(Mock())
        provider._get_gateway_json = AsyncMock(
            return_value={"data": ["junk", {"id": "m", "context_length": 50000}]})
        await provider.refresh_context_limits(force=True)
        self.assertEqual(provider.model_catalog(),
                         [{"id": "m", "context_length": 50000}])

    def test_repr_does_not_crash(self):
        # Regression: __repr__ used to reference a nonexistent attribute.
        provider = OpenAIProvider(Mock())
        self.assertIn("OpenAIProvider", repr(provider))


class FormatModelsReplyTests(unittest.TestCase):
    def test_empty_catalog_message(self):
        out = _format_models_reply("https://x/v1", [], {})
        self.assertIn("No model catalog", out)
        self.assertIn("https://x/v1", out)

    def test_lists_metadata(self):
        entries = [{"id": "m1", "name": "Model One", "context_length": 262144,
                    "availability": "available",
                    "architecture": {"input_modalities": ["text", "image"]}}]
        out = _format_models_reply("https://x/v1", entries, {"m1": 258048})
        self.assertIn("m1", out)
        self.assertIn("Model One", out)
        self.assertIn("258,048", out)
        self.assertIn("available", out)
        self.assertIn("text+image", out)

    def test_entry_without_metadata_still_listed(self):
        out = _format_models_reply("https://x/v1", [{"id": "bare"}], {})
        self.assertIn("bare", out)
        self.assertNotIn("context", out.split("\n")[1])


if __name__ == "__main__":
    unittest.main()
