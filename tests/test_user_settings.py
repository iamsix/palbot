"""Per-user settings overrides (issue #295):
python -m unittest discover -s tests -p test_user_settings.py."""

import os
import tempfile
import unittest

from modules.ai_cache import AICache, USER_OVERRIDABLE_SETTINGS


class UserSettingsOverrideTests(unittest.IsolatedAsyncioTestCase):
    async def test_set_and_get_user_setting(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = AICache(os.path.join(tmp, "logs"))
            self.assertIn("context", USER_OVERRIDABLE_SETTINGS)
            ok, err = await cache.set_user_setting(1, 42, "context", "off")
            self.assertTrue(ok)
            self.assertIsNone(err)
            self.assertEqual(await cache.get_user_setting(1, 42, "context"), "off")
            await cache.close()

    async def test_user_setting_is_per_user(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = AICache(os.path.join(tmp, "logs"))
            await cache.set_user_setting(1, 42, "context", "off")
            # A different user has no override.
            self.assertIsNone(await cache.get_user_setting(1, 43, "context"))
            await cache.close()

    async def test_non_overridable_key_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = AICache(os.path.join(tmp, "logs"))
            ok, err = await cache.set_user_setting(1, 42, "raw_hours", 12)
            self.assertFalse(ok)
            self.assertIn("not user-overridable", err)
            await cache.close()

    async def test_unknown_key_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = AICache(os.path.join(tmp, "logs"))
            ok, err = await cache.set_user_setting(1, 42, "nope", "x")
            self.assertFalse(ok)
            self.assertIn("Unknown setting", err)
            await cache.close()

    async def test_effective_settings_layers_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = AICache(os.path.join(tmp, "logs"))
            # Channel default context is on; user opts out.
            await cache.set_user_setting(1, 42, "context", "off")
            eff = await cache.get_effective_settings(1, 11, 42)
            self.assertEqual(eff["context"], "off")
            # Other users in the same channel still see the channel setting.
            other = await cache.get_effective_settings(1, 11, 43)
            self.assertEqual(other["context"], "on")
            await cache.close()

    async def test_effective_settings_without_override_matches_channel(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = AICache(os.path.join(tmp, "logs"))
            await cache.set_setting(1, 11, "context", "off")
            eff = await cache.get_effective_settings(1, 11, 42)
            self.assertEqual(eff["context"], "off")
            await cache.close()

    async def test_clear_user_setting_falls_back_to_channel(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = AICache(os.path.join(tmp, "logs"))
            await cache.set_setting(1, 11, "context", "on")
            await cache.set_user_setting(1, 42, "context", "off")
            self.assertEqual(
                (await cache.get_effective_settings(1, 11, 42))["context"], "off")
            await cache.clear_user_setting(1, 42, "context")
            self.assertIsNone(await cache.get_user_setting(1, 42, "context"))
            self.assertEqual(
                (await cache.get_effective_settings(1, 11, 42))["context"], "on")
            await cache.close()

    async def test_user_setting_is_per_guild(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = AICache(os.path.join(tmp, "logs"))
            await cache.set_user_setting(1, 42, "context", "off")
            # The same user in a different guild has no override.
            self.assertIsNone(await cache.get_user_setting(2, 42, "context"))
            await cache.close()

    async def test_set_user_setting_stores_valid_value(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = AICache(os.path.join(tmp, "logs"))
            # context is a string setting with no bounds; a normal value stores.
            ok, err = await cache.set_user_setting(1, 42, "context", "on")
            self.assertTrue(ok)
            self.assertIsNone(err)
            await cache.close()

    async def test_show_reasoning_is_user_overridable(self):
        # glm_show_reasoning joined the whitelist so the /aiconfig user panel
        # can expose it; confirm the cache accepts and layers it.
        with tempfile.TemporaryDirectory() as tmp:
            cache = AICache(os.path.join(tmp, "logs"))
            self.assertIn("glm_show_reasoning", USER_OVERRIDABLE_SETTINGS)
            ok, err = await cache.set_user_setting(1, 42, "glm_show_reasoning", "on")
            self.assertTrue(ok)
            self.assertIsNone(err)
            eff = await cache.get_effective_settings(1, 11, 42)
            self.assertEqual(eff["glm_show_reasoning"], "on")
            # A user without the override keeps the channel/default value.
            other = await cache.get_effective_settings(1, 11, 43)
            self.assertEqual(other["glm_show_reasoning"], "off")
            await cache.close()


if __name__ == "__main__":
    unittest.main()