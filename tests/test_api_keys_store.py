"""
Scoped API-Key-Speicher (DB-Schicht): Tabelle api_keys + shared/db/api_keys.py.

Geprüft werden CRUD/list/get_by_hash/set_scopes/rotate/delete, die
Hash-only-Speicherung (niemals Klartext-Secret), die Scope-Normalisierung
('' = Legacy-Vollzugriff) und typisierte Konflikte.
"""

try:  # Testumgebung (isolierte DB/Secrets) vor App-Imports setzen
    from . import _bootstrap  # noqa: F401
except ImportError:  # pragma: no cover
    import _bootstrap  # noqa: F401

import unittest

from shared.db._base import get_db
from shared.db.api_keys import (
    create_api_key,
    delete_api_key,
    get_api_key,
    get_api_key_by_hash,
    hash_api_key_secret,
    list_api_keys,
    normalize_scopes,
    rotate_api_key,
    set_api_key_enabled,
    set_api_key_scopes,
    touch_api_key_last_used,
)
from shared.db.errors import ApiKeyConflictError


class TestScopeNormalization(unittest.TestCase):
    def test_empty_means_legacy_full(self):
        self.assertEqual(normalize_scopes(""), "")
        self.assertEqual(normalize_scopes(None), "")
        self.assertEqual(normalize_scopes([]), "")

    def test_list_is_sorted_deduplicated(self):
        self.assertEqual(
            normalize_scopes("analytics.view, export.download,analytics.view"),
            "analytics.view,export.download",
        )
        self.assertEqual(
            normalize_scopes(["b.scope", "a.scope"]), "a.scope,b.scope"
        )


class TestApiKeyStore(unittest.TestCase):
    def setUp(self):
        with get_db() as conn:
            conn.execute("DELETE FROM api_keys WHERE name LIKE 'testkey_%'")

    def tearDown(self):
        with get_db() as conn:
            conn.execute("DELETE FROM api_keys WHERE name LIKE 'testkey_%'")

    def test_hash_is_sha256_hex_64(self):
        digest = hash_api_key_secret("s3cret")
        self.assertEqual(len(digest), 64)
        self.assertEqual(digest, hash_api_key_secret("s3cret"))
        self.assertNotEqual(digest, hash_api_key_secret("anderes"))

    def test_create_stores_only_hash_and_hint(self):
        row = create_api_key(
            "testkey_create", "super-secret-value", scopes="analytics.view", created_by="tester"
        )
        self.assertEqual(row["name"], "testkey_create")
        self.assertNotIn("secret_hash", row)  # Listen-/CRUD-Sicht ohne Hash
        self.assertNotIn("super-secret-value", str(row))
        self.assertEqual(row["scopes"], "analytics.view")
        self.assertEqual(int(row["enabled"]), 1)
        self.assertTrue(str(row["secret_hint"]).endswith("alue"))

        with get_db() as conn:
            raw = conn.execute(
                "SELECT secret_hash, secret_hint FROM api_keys WHERE name = 'testkey_create'"
            ).fetchone()
        self.assertEqual(str(raw["secret_hash"]), hash_api_key_secret("super-secret-value"))
        self.assertNotIn("super-secret-value", str(raw["secret_hash"]))

    def test_get_by_hash_finds_enabled_key_with_scopes(self):
        create_api_key("testkey_hash", "hash-secret", scopes="a,b")
        found = get_api_key_by_hash(hash_api_key_secret("hash-secret"))
        self.assertIsNotNone(found)
        self.assertEqual(found["name"], "testkey_hash")
        self.assertEqual(found["scopes"], "a,b")
        self.assertEqual(int(found["enabled"]), 1)
        self.assertIsNone(get_api_key_by_hash(hash_api_key_secret("falsch")))

    def test_duplicate_name_raises_typed_conflict(self):
        create_api_key("testkey_dup", "secret-one")
        with self.assertRaises(ApiKeyConflictError):
            create_api_key("testkey_dup", "secret-two")

    def test_duplicate_secret_raises_typed_conflict(self):
        create_api_key("testkey_dupsec_a", "same-secret")
        with self.assertRaises(ApiKeyConflictError):
            create_api_key("testkey_dupsec_b", "same-secret")

    def test_set_scopes_and_enabled(self):
        row = create_api_key("testkey_scopes", "scope-secret")
        key_id = int(row["id"])
        self.assertTrue(set_api_key_scopes(key_id, "x.y, z.w"))
        self.assertEqual(get_api_key(key_id)["scopes"], "x.y,z.w")
        # '' = Legacy-Vollzugriff
        self.assertTrue(set_api_key_scopes(key_id, ""))
        self.assertEqual(get_api_key(key_id)["scopes"], "")

        self.assertTrue(set_api_key_enabled(key_id, False))
        self.assertEqual(int(get_api_key(key_id)["enabled"]), 0)
        self.assertTrue(set_api_key_enabled(key_id, True))
        self.assertEqual(int(get_api_key(key_id)["enabled"]), 1)

    def test_rotate_changes_hash_and_keeps_meta(self):
        row = create_api_key("testkey_rotate", "old-secret", scopes="analytics.view")
        key_id = int(row["id"])
        rotated = rotate_api_key(key_id, "new-secret")
        self.assertIsNotNone(rotated)
        self.assertEqual(rotated["name"], "testkey_rotate")
        self.assertEqual(rotated["scopes"], "analytics.view")
        self.assertIsNone(get_api_key_by_hash(hash_api_key_secret("old-secret")))
        found = get_api_key_by_hash(hash_api_key_secret("new-secret"))
        self.assertIsNotNone(found)
        self.assertEqual(int(found["id"]), key_id)

    def test_rotate_unknown_id_returns_none(self):
        self.assertIsNone(rotate_api_key(99999999, "whatever"))

    def test_list_and_delete(self):
        create_api_key("testkey_list_a", "list-secret-a")
        create_api_key("testkey_list_b", "list-secret-b")
        names = {r["name"] for r in list_api_keys()}
        self.assertIn("testkey_list_a", names)
        self.assertIn("testkey_list_b", names)
        # Liste enthält keine Hashes.
        for entry in list_api_keys():
            self.assertNotIn("secret_hash", entry)

        row = get_api_key_by_hash(hash_api_key_secret("list-secret-a"))
        self.assertTrue(delete_api_key(int(row["id"])))
        self.assertIsNone(get_api_key_by_hash(hash_api_key_secret("list-secret-a")))
        self.assertFalse(delete_api_key(int(row["id"])))

    def test_touch_last_used(self):
        row = create_api_key("testkey_touch", "touch-secret")
        key_id = int(row["id"])
        self.assertIsNone(get_api_key(key_id)["last_used_at"])
        touch_api_key_last_used(key_id)
        self.assertIsNotNone(get_api_key(key_id)["last_used_at"])

    def test_validation_errors(self):
        with self.assertRaises(ValueError):
            create_api_key("", "secret")
        with self.assertRaises(ValueError):
            create_api_key("testkey_empty", "")


if __name__ == "__main__":
    unittest.main()
