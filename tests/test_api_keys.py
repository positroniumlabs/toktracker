"""
Tests für Multi-API-Keys: Parser, Matching und Config-Integration.
"""

try:  # Testumgebung (isolierte DB/Secrets) vor App-Imports setzen
    from . import _bootstrap  # noqa: F401
except ImportError:  # pragma: no cover
    import _bootstrap  # noqa: F401

import unittest

from shared.api_keys import ApiKeyEntry, match_api_key, parse_api_key_entries
from shared.config import AppConfig


class TestParseApiKeyEntries(unittest.TestCase):
    def test_legacy_single_key_keeps_configured_name(self):
        self.assertEqual(parse_api_key_entries("abc"), [ApiKeyEntry("configured", "abc")])

    def test_named_list(self):
        self.assertEqual(
            parse_api_key_entries("bot:k1, monitor:k2"),
            [ApiKeyEntry("bot", "k1"), ApiKeyEntry("monitor", "k2")],
        )

    def test_unnamed_list_gets_indexed_names(self):
        self.assertEqual(
            parse_api_key_entries("k1,k2"),
            [ApiKeyEntry("key-1", "k1"), ApiKeyEntry("key-2", "k2")],
        )

    def test_empty_entries_are_skipped(self):
        self.assertEqual(parse_api_key_entries(" , k1, , "), [ApiKeyEntry("configured", "k1")])

    def test_missing_secret_is_skipped(self):
        self.assertEqual(
            parse_api_key_entries("bot:,monitor:k2"),
            [ApiKeyEntry("monitor", "k2")],
        )

    def test_invalid_name_is_sanitized(self):
        entries = parse_api_key_entries("bäd key:secret")
        self.assertEqual(entries[0].name, "b-d-key")
        self.assertEqual(entries[0].secret, "secret")

    def test_name_is_truncated(self):
        entries = parse_api_key_entries(("x" * 60) + ":secret")
        self.assertEqual(len(entries[0].name), 32)

    def test_secret_with_colon_keeps_remainder(self):
        entries = parse_api_key_entries("bot:sec:ret")
        self.assertEqual(entries[0].secret, "sec:ret")

    def test_empty_raw(self):
        self.assertEqual(parse_api_key_entries(""), [])
        self.assertEqual(parse_api_key_entries("   "), [])


class TestMatchApiKey(unittest.TestCase):
    entries = (ApiKeyEntry("first", "aaa"), ApiKeyEntry("second", "bbb"))

    def test_matches_any_entry(self):
        self.assertEqual(match_api_key("aaa", self.entries), "first")
        self.assertEqual(match_api_key("bbb", self.entries), "second")

    def test_unknown_key(self):
        self.assertIsNone(match_api_key("ccc", self.entries))

    def test_empty_key(self):
        self.assertIsNone(match_api_key("", self.entries))
        self.assertIsNone(match_api_key("   ", self.entries))
        self.assertIsNone(match_api_key(None, self.entries))  # type: ignore[arg-type]

    def test_duplicate_secret_returns_first_name(self):
        entries = (ApiKeyEntry("first", "dup"), ApiKeyEntry("second", "dup"))
        self.assertEqual(match_api_key("dup", entries), "first")


class TestConfigApiKeyEntries(unittest.TestCase):
    def test_legacy_env_key(self):
        cfg = AppConfig(session_secret="s" * 40, api_key="legacy", api_keys_raw="")
        self.assertEqual(cfg.api_key_entries, [ApiKeyEntry("configured", "legacy")])
        self.assertEqual(cfg.primary_api_key, "legacy")
        self.assertTrue(cfg.has_api_key)

    def test_list_has_priority_but_legacy_key_remains_active(self):
        cfg = AppConfig(session_secret="s" * 40, api_key="legacy", api_keys_raw="bot:b1,monitor:b2")
        self.assertEqual(
            [entry.name for entry in cfg.api_key_entries],
            ["bot", "monitor", "configured"],
        )
        self.assertEqual(cfg.primary_api_key, "b1")

    def test_identical_list_and_legacy_secret_is_not_duplicated(self):
        cfg = AppConfig(session_secret="s" * 40, api_key="same", api_keys_raw="bot:same")
        self.assertEqual(cfg.api_key_entries, [ApiKeyEntry("bot", "same")])

    def test_session_secret_is_never_derived_from_credentials(self):
        from_legacy = AppConfig(session_secret="", telegram_bot_token="123:abc", api_key="primary")
        from_list = AppConfig(
            session_secret="",
            telegram_bot_token="123:abc",
            api_key="",
            api_keys_raw="bot:primary",
        )
        self.assertEqual(from_legacy.session_secret_source, "ephemeral")
        self.assertEqual(from_list.session_secret_source, "ephemeral")
        self.assertNotEqual(from_legacy.session_secret, from_list.session_secret)
        self.assertNotIn("primary", from_legacy.session_secret)

    def test_public_summary_reports_key_count(self):
        cfg = AppConfig(session_secret="s" * 40, api_key="", api_keys_raw="a:k1,b:k2")
        summary = cfg.public_summary()
        self.assertEqual(summary["api_key_count"], 2)
        self.assertIn("api_only", summary)


class TestApiOnlyConfig(unittest.TestCase):
    def test_flag_is_configurable(self):
        self.assertFalse(AppConfig(api_only=False).api_only)
        self.assertTrue(AppConfig(api_only=True).api_only)


if __name__ == "__main__":
    unittest.main()
