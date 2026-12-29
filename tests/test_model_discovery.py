"""Model discovery + catalog: python -m unittest discover -s tests -p test_model_discovery.py."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from modules.copilot import Copilot, _format_models_reply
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

    async def test_catalog_hidden_after_endpoint_change(self):
        # A catalog captured from gateway A must not be shown once the
        # provider is re-pointed at gateway B (e.g. B unreachable, refresh
        # fails): the stale entries belong to A, not to the URL on display.
        provider = OpenAIProvider(Mock())
        provider._get_gateway_json = AsyncMock(
            return_value={"data": [{"id": "m", "context_length": 50000}]})
        await provider.refresh_context_limits(force=True)
        provider.base_url = "https://other-gateway.test/v1"
        provider._get_gateway_json = AsyncMock(return_value=None)
        await provider.refresh_context_limits(force=True)
        self.assertEqual(provider.model_catalog(), [])

    async def test_catalog_kept_when_same_endpoint_refresh_fails(self):
        # Same endpoint, transient failure: the cached catalog stays usable.
        provider = OpenAIProvider(Mock())
        provider._get_gateway_json = AsyncMock(
            return_value={"data": [{"id": "m", "context_length": 50000}]})
        await provider.refresh_context_limits(force=True)
        provider._get_gateway_json = AsyncMock(return_value=None)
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

    def test_huge_catalog_is_truncated(self):
        # A gateway serving a giant list must not blow past Discord's
        # message-length limit: the reply is capped with a remainder count.
        entries = [{"id": f"m{i}"} for i in range(50)]
        out = _format_models_reply("https://x/v1", entries, {})
        self.assertIn("and 15 more", out)
        self.assertNotIn("m35\n", out + "\n")  # listing stops at the cap
        self.assertLessEqual(len(out.split("\n")), 37)


class ModelsCommandTests(unittest.IsolatedAsyncioTestCase):
    """The !models command callback: ACL gate and catalog reply."""

    def setUp(self):
        self.cog = Copilot.__new__(Copilot)
        self.cog.ai_cache = SimpleNamespace(
            acl_check=AsyncMock(return_value=True),
            get_setting=AsyncMock(side_effect=lambda g, c, key: {
                "glm_base_url": "https://gw.test/v1",
                "glm_api_key": "k"}.get(key)))
        self.ctx = SimpleNamespace(
            guild=SimpleNamespace(id=1),
            channel=SimpleNamespace(id=2),
            author=SimpleNamespace(id=3),
            bot=SimpleNamespace(is_owner=AsyncMock(return_value=True)),
            reply=AsyncMock())

    async def test_denied_user_gets_acl_message_and_no_discovery(self):
        self.cog.ai_cache.acl_check = AsyncMock(return_value=False)
        self.cog.glm_provider = Mock()
        with patch("modules.copilot._check_bot_admin",
                   AsyncMock(return_value=False)):
            await Copilot.models.callback(self.cog, self.ctx)
        self.assertIn("🔒", self.ctx.reply.await_args.args[0])
        self.cog.glm_provider.refresh_context_limits.assert_not_called()

    async def test_allowed_user_replies_with_catalog(self):
        provider = OpenAIProvider(Mock())
        provider._get_gateway_json = AsyncMock(return_value={"data": [
            {"id": "qwen4", "name": "Qwen4", "context_length": 1048576}]})
        self.cog.glm_provider = provider
        with patch("modules.copilot._check_bot_admin",
                   AsyncMock(return_value=True)):
            await Copilot.models.callback(self.cog, self.ctx)
        reply = self.ctx.reply.await_args.args[0]
        self.assertIn("qwen4", reply)
        self.assertIn(f"{1048576 - CONTEXT_OVERHEAD_TOKENS:,}", reply)


if __name__ == "__main__":
    unittest.main()
