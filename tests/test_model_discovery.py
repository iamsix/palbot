"""Model discovery + catalog: python -m unittest discover -s tests -p test_model_discovery.py."""

import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord

from modules.copilot import Copilot, _format_models_reply
from modules.llm_providers import OpenAIProvider
from modules.llm_providers.openai import (CONTEXT_CACHE_TTL_S,
                                          CONTEXT_OVERHEAD_TOKENS,
                                          _coerce_int,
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

    def test_string_context_fields_are_coerced(self):
        # Gateways may advertise context sizes as JSON strings.
        caps = _context_caps_from_models([
            {"id": "a", "context_length": "1048576"},
            {"id": "b", "max_prompt_tokens": "1000"},
            {"id": "c", "max_model_len": "9000"},
        ])
        self.assertEqual(caps, {"a": 1048576 - CONTEXT_OVERHEAD_TOKENS,
                                "b": 1000,
                                "c": 9000 - CONTEXT_OVERHEAD_TOKENS})

    def test_non_numeric_context_fields_are_skipped(self):
        caps = _context_caps_from_models([
            {"id": "a", "context_length": "many"},
            {"id": "b", "context_length": True},
            {"id": "c", "context_length": "262144", "max_prompt_tokens": "junk"},
        ])
        self.assertEqual(caps, {"c": 262144 - CONTEXT_OVERHEAD_TOKENS})

    def test_overflow_context_fields_are_skipped(self):
        # JSON 1e999 parses to float("inf"); int(inf) raises OverflowError.
        # Such entries must be skipped, and _coerce_int must reject inf/nan
        # while still accepting plain ints and numeric strings.
        caps = _context_caps_from_models([
            {"id": "a", "context_length": float("inf")},
            {"id": "b", "context_length": float("nan")},
            {"id": "c", "context_length": "1e999"},
            {"id": "d", "context_length": "262144"},
        ])
        self.assertEqual(caps, {"d": 262144 - CONTEXT_OVERHEAD_TOKENS})
        self.assertIsNone(_coerce_int(float("inf")))
        self.assertIsNone(_coerce_int(float("-inf")))
        self.assertIsNone(_coerce_int(float("nan")))
        self.assertEqual(_coerce_int(42), 42)
        self.assertEqual(_coerce_int("42"), 42)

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

    async def test_successful_empty_response_replaces_catalog(self):
        # A gateway that removed all its models must stop advertising the
        # old list; only a FAILED request keeps the stale cache.
        provider = OpenAIProvider(Mock())
        provider._get_gateway_json = AsyncMock(side_effect=[
            {"data": [{"id": "old"}]},
            {},             # /props fallback for the first refresh
            {"data": []},   # successful but empty
            {},             # /props fallback for the empty refresh
        ])
        await provider.refresh_context_limits(force=True)
        self.assertEqual([e["id"] for e in provider.model_catalog()], ["old"])
        await provider.refresh_context_limits(force=True)
        self.assertEqual(provider.model_catalog(), [])

    async def test_caps_from_another_endpoint_are_hidden(self):
        # Caps discovered from gateway A must not be reported once the
        # provider is re-pointed at gateway B (nor served from the TTL fast
        # path), mirroring the catalog's endpoint binding.
        provider = OpenAIProvider(Mock())
        provider._get_gateway_json = AsyncMock(return_value={
            "data": [{"id": "m", "context_length": 100000}]})
        await provider.refresh_context_limits(force=True)
        self.assertIsNotNone(provider.context_limit_for("m"))
        provider.base_url = "https://other-gateway.test/v1"
        self.assertIsNone(provider.context_limit_for("m"))
        self.assertEqual(provider.context_caps(), {})
        # The TTL fast path must not resurrect A's caps for B either.
        provider._get_gateway_json = AsyncMock(side_effect=[{"data": []}, {}])
        await provider.refresh_context_limits(force=False)
        self.assertEqual(provider.context_caps(), {})

    async def test_malformed_models_json_keeps_stale_catalog(self):
        # A gateway returning a JSON array or string (buggy or hostile)
        # must not crash discovery or wipe the cached catalog.
        provider = OpenAIProvider(Mock())
        provider._model_catalog = [{"id": "old"}]
        provider._model_catalog_url = provider.base_url
        provider._get_gateway_json = AsyncMock(side_effect=[[], {}])
        await provider.refresh_context_limits(force=True)
        self.assertEqual(provider.model_catalog(), [{"id": "old"}])
        provider._get_gateway_json = AsyncMock(side_effect=["junk", {}])
        await provider.refresh_context_limits(force=True)
        self.assertEqual(provider.model_catalog(), [{"id": "old"}])

    async def test_successful_empty_refresh_clears_caps(self):
        # Both endpoints answering successfully with nothing advertised
        # means the previous caps are stale, not merely unrefreshed.
        provider = OpenAIProvider(Mock())
        provider._get_gateway_json = AsyncMock(side_effect=[
            {"data": [{"id": "m", "context_length": 100000}]},
            {},
            {"data": []},
            {},
        ])
        await provider.refresh_context_limits(force=True)
        self.assertIsNotNone(provider.context_limit_for("m"))
        await provider.refresh_context_limits(force=True)
        self.assertIsNone(provider.context_limit_for("m"))
        self.assertEqual(provider.context_caps(), {})

    async def test_caps_less_endpoint_negative_result_is_cached(self):
        # Both endpoints answering with no caps is a result worth caching:
        # a non-forced refresh inside the TTL must not re-probe them.
        provider = OpenAIProvider(Mock())
        provider._get_gateway_json = AsyncMock(side_effect=[
            {"data": []}, {},
        ])
        await provider.refresh_context_limits(force=True)
        await provider.refresh_context_limits(force=False)
        self.assertEqual(provider._get_gateway_json.await_count, 2)
        self.assertEqual(provider.context_caps(), {})

    async def test_failed_probe_is_not_negatively_cached(self):
        # A failed /models probe (None) is transient: the next non-forced
        # refresh must re-probe instead of serving a cached negative.
        provider = OpenAIProvider(Mock())
        provider._get_gateway_json = AsyncMock(side_effect=[
            None, None,  # both probes fail
            {"data": [{"id": "m", "context_length": 100000}]},
        ])
        await provider.refresh_context_limits(force=True)
        self.assertEqual(provider.context_caps(), {})
        await provider.refresh_context_limits(force=False)
        self.assertEqual(provider._get_gateway_json.await_count, 3)
        self.assertIsNotNone(provider.context_limit_for("m"))

    async def test_failed_props_probe_is_not_negatively_cached(self):
        # /models answering empty but /props failing is also transient:
        # only both endpoints answering successfully earns a negative cache.
        provider = OpenAIProvider(Mock())
        provider._get_gateway_json = AsyncMock(side_effect=[
            {"data": []}, None,  # /props fails
            {"data": []}, {},    # both answer, no caps
        ])
        await provider.refresh_context_limits(force=True)
        await provider.refresh_context_limits(force=False)
        self.assertEqual(provider._get_gateway_json.await_count, 4)
        # The second (successful, caps-less) refresh is negatively cached.
        await provider.refresh_context_limits(force=False)
        self.assertEqual(provider._get_gateway_json.await_count, 4)

    async def test_negative_cache_expires_after_ttl(self):
        provider = OpenAIProvider(Mock())
        provider._get_gateway_json = AsyncMock(side_effect=[
            {"data": []}, {},
            {"data": []}, {},
        ])
        await provider.refresh_context_limits(force=True)
        await provider.refresh_context_limits(force=False)
        self.assertEqual(provider._get_gateway_json.await_count, 2)
        provider._context_fetched_at = (time.monotonic()
                                        - CONTEXT_CACHE_TTL_S - 1)
        await provider.refresh_context_limits(force=False)
        self.assertEqual(provider._get_gateway_json.await_count, 4)

    async def test_force_reprobes_inside_ttl(self):
        provider = OpenAIProvider(Mock())
        provider._get_gateway_json = AsyncMock(side_effect=[
            {"data": []}, {},
            {"data": [{"id": "m", "context_length": 100000}]},
        ])
        await provider.refresh_context_limits(force=True)
        self.assertEqual(provider.context_caps(), {})
        await provider.refresh_context_limits(force=True)
        self.assertEqual(provider._get_gateway_json.await_count, 3)
        self.assertIsNotNone(provider.context_limit_for("m"))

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

    def test_reply_is_bounded_by_characters_not_just_entries(self):
        # The entry cap alone is not enough: one very long model name can
        # push the reply past Discord's 2000-char limit on its own.
        entries = [{"id": f"model-{i}", "name": "x" * 300} for i in range(50)]
        out = _format_models_reply("https://x/v1", entries, {})
        self.assertLessEqual(len(out), 2000)
        self.assertIn("more", out)

    def test_pathological_single_line_is_hard_truncated(self):
        # Even a single over-long line (huge base_url) must not overflow.
        out = _format_models_reply("u" * 3000, [{"id": "m"}], {})
        self.assertLessEqual(len(out), 2000)


class ModelsCommandTests(unittest.IsolatedAsyncioTestCase):
    """The !models command callback: ACL gate, request-local discovery, and a
    mentions-off reply that never reconfigures the shared chat provider."""

    def setUp(self):
        self.cog = Copilot.__new__(Copilot)
        self.cog.bot = Mock()
        self.cog.ai_cache = SimpleNamespace(
            acl_check=AsyncMock(return_value=True),
            get_setting=AsyncMock(side_effect=lambda g, c, key: {
                "glm_base_url": "https://gw.test/v1",
                "glm_api_key": "k"}.get(key)))
        # Sentinel shared provider: discovery must not touch it.
        self.cog.glm_provider = SimpleNamespace(base_url=None, api_key=None)
        self.ctx = SimpleNamespace(
            guild=SimpleNamespace(id=1),
            channel=SimpleNamespace(id=2),
            author=SimpleNamespace(id=3),
            bot=SimpleNamespace(is_owner=AsyncMock(return_value=True)),
            reply=AsyncMock())

    async def test_denied_user_gets_acl_message_and_no_discovery(self):
        self.cog.ai_cache.acl_check = AsyncMock(return_value=False)
        with patch("modules.copilot._check_bot_admin",
                   AsyncMock(return_value=False)), \
             patch("modules.copilot.OpenAIProvider") as provider_cls:
            await Copilot.models.callback(self.cog, self.ctx)
        self.assertIn("🔒", self.ctx.reply.await_args.args[0])
        provider_cls.assert_not_called()

    async def test_allowed_user_uses_request_local_provider(self):
        provider = OpenAIProvider(Mock())
        provider._get_gateway_json = AsyncMock(return_value={"data": [
            {"id": "qwen4", "name": "Qwen4", "context_length": 1048576}]})
        with patch("modules.copilot._check_bot_admin",
                   AsyncMock(return_value=True)), \
             patch("modules.copilot.OpenAIProvider",
                   return_value=provider) as provider_cls:
            await Copilot.models.callback(self.cog, self.ctx)
        # A fresh, request-local provider was built from the configured endpoint.
        provider_cls.assert_called_once()
        self.assertEqual(provider_cls.call_args.kwargs["base_url"],
                         "https://gw.test/v1")
        # The shared chat provider was NOT reconfigured by discovery.
        self.assertIsNone(self.cog.glm_provider.base_url)
        self.assertIsNone(self.cog.glm_provider.api_key)
        reply = self.ctx.reply.await_args.args[0]
        self.assertIn("qwen4", reply)
        self.assertIn(f"{1048576 - CONTEXT_OVERHEAD_TOKENS:,}", reply)

    async def test_reply_disables_mentions(self):
        # Catalog fields come from an arbitrary endpoint, so a name like
        # @everyone must not ping anyone: the reply disables mentions.
        provider = OpenAIProvider(Mock())
        provider._get_gateway_json = AsyncMock(return_value={"data": [
            {"id": "m1", "name": "@everyone"}]})
        with patch("modules.copilot._check_bot_admin",
                   AsyncMock(return_value=True)), \
             patch("modules.copilot.OpenAIProvider", return_value=provider):
            await Copilot.models.callback(self.cog, self.ctx)
        am = self.ctx.reply.await_args.kwargs["allowed_mentions"]
        self.assertIsInstance(am, discord.AllowedMentions)
        self.assertFalse(am.everyone or am.users or am.roles or am.replied_user)


if __name__ == "__main__":
    unittest.main()
