"""
Tests für die API-Key-Verwaltung (/api/api-keys) und die Merge-Semantik.
"""

try:  # Testumgebung (isolierte DB/Secrets) vor App-Imports setzen
    from . import _bootstrap  # noqa: F401
except ImportError:  # pragma: no cover
    import _bootstrap  # noqa: F401

import unittest

import httpx

from app import app
from shared.auth_store import AdminAuthManager, admin_auth_manager
from shared.database import get_settings, update_settings


class TestApiKeysApi(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._previous_managed = str(get_settings().get("api_keys") or "")
        self._previous_single = str(get_settings().get("api_key") or "")
        update_settings({"api_keys": "", "api_key": ""})

        self.transport = httpx.ASGITransport(app=app)
        self.client = httpx.AsyncClient(transport=self.transport, base_url="http://testserver")
        self.admin_headers = {
            "X-Admin-Session": admin_auth_manager.create_session_token(admin_label="apikeys_admin")
        }

    async def asyncTearDown(self):
        update_settings(
            {"api_keys": self._previous_managed, "api_key": self._previous_single}
        )
        await self.client.aclose()

    async def _create(self, name: str) -> str:
        res = await self.client.post(
            "/api/v1/api-keys", headers=self.admin_headers, json={"name": name}
        )
        self.assertEqual(res.status_code, 200, res.text)
        return str(res.json()["secret"])

    async def test_create_list_and_use_with_merge(self):
        secret = await self._create("monitor-test")

        res = await self.client.get("/api/v1/api-keys", headers=self.admin_headers)
        self.assertEqual(res.status_code, 200)
        data = res.json()
        managed_names = {entry["name"] for entry in data["managed"]}
        self.assertIn("monitor-test", managed_names)
        self.assertTrue(any(entry["name"] == "configured" for entry in data["env"]))
        self.assertGreaterEqual(int(data["effective_count"]), 2)
        masked = next(entry["masked"] for entry in data["managed"] if entry["name"] == "monitor-test")
        self.assertNotEqual(masked, secret)

        # Der neue DB-Key funktioniert, obwohl ein Env-Key existiert.
        res = await self.client.get("/api/overview", headers={"X-API-Key": secret})
        self.assertEqual(res.status_code, 200)

        # Der Env-Key bleibt weiterhin gültig.
        res = await self.client.get(
            "/api/overview", headers={"X-API-Key": "test-api-key"}
        )
        self.assertEqual(res.status_code, 200)

    async def test_rotate_and_delete(self):
        old_secret = await self._create("rotate-test")

        res = await self.client.put(
            "/api/v1/api-keys/rotate-test", headers=self.admin_headers
        )
        self.assertEqual(res.status_code, 200)
        new_secret = res.json()["secret"]
        self.assertNotEqual(old_secret, new_secret)

        res = await self.client.get("/api/overview", headers={"X-API-Key": old_secret})
        self.assertEqual(res.status_code, 401)
        res = await self.client.get("/api/overview", headers={"X-API-Key": new_secret})
        self.assertEqual(res.status_code, 200)

        res = await self.client.delete(
            "/api/v1/api-keys/rotate-test", headers=self.admin_headers
        )
        self.assertEqual(res.status_code, 200)
        res = await self.client.get("/api/overview", headers={"X-API-Key": new_secret})
        self.assertEqual(res.status_code, 401)

    async def test_validation_and_conflicts(self):
        await self._create("duplicate-test")

        res = await self.client.post(
            "/api/v1/api-keys", headers=self.admin_headers, json={"name": "duplicate-test"}
        )
        self.assertEqual(res.status_code, 409)

        res = await self.client.post(
            "/api/v1/api-keys", headers=self.admin_headers, json={"name": "bad name!"}
        )
        self.assertEqual(res.status_code, 400)

        res = await self.client.post(
            "/api/v1/api-keys", headers=self.admin_headers, json={"name": "configured"}
        )
        self.assertEqual(res.status_code, 409)

    async def test_env_keys_are_read_only(self):
        res = await self.client.put(
            "/api/v1/api-keys/configured", headers=self.admin_headers
        )
        self.assertEqual(res.status_code, 400)
        res = await self.client.delete(
            "/api/v1/api-keys/configured", headers=self.admin_headers
        )
        self.assertEqual(res.status_code, 400)

    async def test_permissions(self):
        res = await self.client.get("/api/v1/api-keys")
        self.assertEqual(res.status_code, 401)

        moderator = {
            "X-Admin-Session": admin_auth_manager.create_session_token(
                role="moderator", is_allowed=True
            )
        }
        res = await self.client.get("/api/v1/api-keys", headers=moderator)
        self.assertEqual(res.status_code, 403)

    async def test_access_page_contains_api_key_section(self):
        token = admin_auth_manager.create_session_token(admin_label="access_admin")
        res = await self.client.get(
            "/access", cookies={AdminAuthManager.COOKIE_NAME: token}
        )
        self.assertEqual(res.status_code, 200)
        self.assertIn("API-Keys", res.text)
        self.assertIn("apiKeysBody", res.text)


if __name__ == "__main__":
    unittest.main()
