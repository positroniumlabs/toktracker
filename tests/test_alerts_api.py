"""
Tests für die Streamer-Live-Alert-API (/api/alerts).
"""

try:  # Testumgebung (isolierte DB/Secrets) vor App-Imports setzen
    from . import _bootstrap  # noqa: F401
except ImportError:  # pragma: no cover
    import _bootstrap  # noqa: F401

import unittest

import httpx

from app import app
from shared.auth_store import admin_auth_manager
from shared.database import remove_streamer_alert, upsert_streamer


class TestAlertsApi(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.streamer = upsert_streamer(
            "alert_api_streamer",
            display_name="Alert API Test",
            avatar_url="https://example.invalid/avatar.jpg",
        )
        self.streamer_id = int(self.streamer["id"])
        self.chat_id = -1009111000001
        remove_streamer_alert(self.streamer_id, self.chat_id)

        self.transport = httpx.ASGITransport(app=app)
        self.client = httpx.AsyncClient(transport=self.transport, base_url="http://testserver")
        self.admin_headers = {
            "X-Admin-Session": admin_auth_manager.create_session_token(admin_label="alerts_admin")
        }
        self.moderator_headers = {
            "X-Admin-Session": admin_auth_manager.create_session_token(role="moderator", is_allowed=True)
        }

    async def asyncTearDown(self):
        remove_streamer_alert(self.streamer_id, self.chat_id)
        await self.client.aclose()

    async def test_create_list_delete_roundtrip(self):
        res = await self.client.post(
            "/api/alerts",
            headers=self.admin_headers,
            json={"streamer_id": self.streamer_id, "chat_id": self.chat_id, "chat_title": "API Test"},
        )
        self.assertEqual(res.status_code, 200)
        alert = res.json()["alert"]
        self.assertEqual(int(alert["streamer_id"]), self.streamer_id)
        self.assertEqual(int(alert["chat_id"]), self.chat_id)
        self.assertEqual(int(alert["enabled"]), 1)

        res = await self.client.get(
            "/api/alerts", headers=self.admin_headers, params={"streamer_id": self.streamer_id}
        )
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body["count"], 1)
        self.assertEqual(int(body["alerts"][0]["chat_id"]), self.chat_id)

        # v1-Alias
        res = await self.client.get(
            "/api/v1/alerts", headers=self.admin_headers, params={"chat_id": self.chat_id}
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["count"], 1)

        # Erneutes Anlegen aktualisiert statt zu duplizieren.
        res = await self.client.post(
            "/api/alerts",
            headers=self.admin_headers,
            json={"streamer_id": self.streamer_id, "chat_id": self.chat_id, "chat_title": "API Test 2"},
        )
        self.assertEqual(res.status_code, 200)
        res = await self.client.get(
            "/api/alerts", headers=self.admin_headers, params={"streamer_id": self.streamer_id}
        )
        self.assertEqual(res.json()["count"], 1)
        self.assertEqual(res.json()["alerts"][0]["chat_title"], "API Test 2")

        res = await self.client.delete(
            "/api/alerts",
            headers=self.admin_headers,
            params={"streamer_id": self.streamer_id, "chat_id": self.chat_id},
        )
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.json()["removed"])

        # Idempotent: zweites Löschen findet nichts mehr.
        res = await self.client.delete(
            "/api/alerts",
            headers=self.admin_headers,
            params={"streamer_id": self.streamer_id, "chat_id": self.chat_id},
        )
        self.assertEqual(res.status_code, 200)
        self.assertFalse(res.json()["removed"])

    async def test_username_resolution(self):
        res = await self.client.post(
            "/api/alerts",
            headers=self.admin_headers,
            json={"username": "@alert_api_streamer", "chat_id": self.chat_id},
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(int(res.json()["alert"]["streamer_id"]), self.streamer_id)

    async def test_permissions(self):
        res = await self.client.get("/api/alerts")
        self.assertEqual(res.status_code, 401)

        # Chat-IDs und Abo-Ziele sind streamer-Verwaltungsdaten: Der Moderator
        # hat analytics.view, aber weder Lese- noch Schreibzugriff darauf.
        res = await self.client.get("/api/alerts", headers=self.moderator_headers)
        self.assertEqual(res.status_code, 403)

        res = await self.client.post(
            "/api/alerts",
            headers=self.moderator_headers,
            json={"streamer_id": self.streamer_id, "chat_id": self.chat_id},
        )
        self.assertEqual(res.status_code, 403)

    async def test_invalid_requests(self):
        res = await self.client.post(
            "/api/alerts",
            headers=self.admin_headers,
            json={"username": "does_not_exist_xyz", "chat_id": self.chat_id},
        )
        self.assertEqual(res.status_code, 404)

        res = await self.client.post(
            "/api/alerts",
            headers=self.admin_headers,
            json={"chat_id": self.chat_id},
        )
        self.assertEqual(res.status_code, 400)


if __name__ == "__main__":
    unittest.main()
