"""Regressionstests für optionale API-Key-Scopes und Hash-Matching."""

try:
    from . import _bootstrap  # noqa: F401
except ImportError:  # pragma: no cover
    import _bootstrap  # noqa: F401

import hashlib
import unittest

from shared.api_keys import (
    ApiKeyEntry,
    match_api_key,
    match_api_key_entry,
    normalize_api_key_scopes,
)
from shared.permissions import session_permissions


class TestApiKeyScopeValidation(unittest.TestCase):
    def test_none_preserves_legacy_full_access(self):
        self.assertIsNone(normalize_api_key_scopes(None))

    def test_valid_scopes_are_sorted_and_deduplicated(self):
        self.assertEqual(
            normalize_api_key_scopes(["analytics.view", "public.view", "analytics.view"]),
            ("analytics.view", "public.view"),
        )

    def test_empty_unknown_and_bot_scopes_are_rejected(self):
        for scopes in ([], ["unknown.capability"], ["bot.public.view"]):
            with self.subTest(scopes=scopes), self.assertRaises(ValueError):
                normalize_api_key_scopes(scopes)


class TestApiKeyScopeMatching(unittest.TestCase):
    def test_legacy_plaintext_entry_has_no_scope_override(self):
        matched = match_api_key_entry("secret", [ApiKeyEntry("legacy", "secret")])
        self.assertIsNotNone(matched)
        self.assertEqual(matched.name, "legacy")
        self.assertIsNone(matched.scopes)

    def test_hash_entry_returns_exact_scopes(self):
        secret = "high-entropy-test-secret"
        digest = hashlib.sha256(secret.encode("utf-8")).hexdigest()
        entry = ApiKeyEntry(
            name="monitor",
            scopes=("analytics.view", "public.view"),
            source="managed",
            secret_hash=digest,
            secret_hint="…ret",
        )
        matched = match_api_key_entry(secret, [entry])
        self.assertIsNotNone(matched)
        self.assertEqual(matched.scopes, ("analytics.view", "public.view"))
        self.assertEqual(matched.source, "managed")
        self.assertIsNone(match_api_key_entry("wrong", [entry]))

    def test_disabled_hash_entry_is_ignored(self):
        secret = "disabled-secret"
        entry = ApiKeyEntry(
            "disabled",
            secret_hash=hashlib.sha256(secret.encode("utf-8")).hexdigest(),
            enabled=False,
        )
        self.assertIsNone(match_api_key(secret, [entry]))

    def test_mixed_entries_still_find_legacy_and_hash_keys(self):
        hashed_secret = "hashed"
        entries = [
            ApiKeyEntry("legacy", "plain"),
            ApiKeyEntry(
                "scoped",
                scopes=("public.view",),
                secret_hash=hashlib.sha256(hashed_secret.encode("utf-8")).hexdigest(),
            ),
        ]
        self.assertEqual(match_api_key("plain", entries), "legacy")
        self.assertEqual(match_api_key(hashed_secret, entries), "scoped")


class TestSessionPermissionOverride(unittest.TestCase):
    def test_api_key_override_is_exact_and_filters_unknown_values(self):
        payload = {
            "auth_type": "api_key",
            "role": "viewer",
            "is_allowed": True,
            "permissions_override": ["public.view", "unknown.capability"],
        }
        self.assertEqual(session_permissions(payload), frozenset({"public.view"}))

    def test_session_cannot_inject_override(self):
        payload = {
            "auth_type": "session",
            "role": "viewer",
            "is_allowed": True,
            "permissions_override": ["settings.manage"],
        }
        self.assertNotIn("settings.manage", session_permissions(payload))

    def test_blocked_api_key_has_no_permissions(self):
        payload = {
            "auth_type": "api_key",
            "is_allowed": False,
            "permissions_override": ["public.view"],
        }
        self.assertEqual(session_permissions(payload), frozenset())


if __name__ == "__main__":
    unittest.main()
