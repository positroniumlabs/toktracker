"""HTTP-Regressionstests für die tatsächliche Durchsetzung von API-Key-Scopes."""

try:
    from . import _bootstrap  # noqa: F401
except ImportError:  # pragma: no cover
    import _bootstrap  # noqa: F401

import unittest
import uuid
from unittest.mock import patch

import httpx

from app import app
from shared.auth_store import admin_auth_manager
from shared.config import config
from shared.database import get_settings, update_settings
from shared.db.api_keys import delete_api_key, list_api_keys

_UNSET = object()


class TestApiKeyScopeEnforcement(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._previous_legacy = str(get_settings().get("api_keys") or "")
        self._previous_legacy_single = str(get_settings().get("api_key") or "")
        update_settings({"api_keys": "", "api_key": ""})
        self.transport = httpx.ASGITransport(app=app)
        self.client = httpx.AsyncClient(transport=self.transport, base_url="http://testserver")
        self.admin_headers = {
            "X-Admin-Session": admin_auth_manager.create_session_token(
                admin_label="scope_enforcement_admin"
            )
        }

    async def asyncTearDown(self):
        for row in list_api_keys(include_disabled=True):
            if str(row.get("name") or "").startswith("scopeit_"):
                delete_api_key(int(row["id"]))
        update_settings(
            {
                "api_keys": self._previous_legacy,
                "api_key": self._previous_legacy_single,
            }
        )
        await self.client.aclose()

    def _name(self, label: str) -> str:
        return f"scopeit_{label}_{uuid.uuid4().hex[:8]}"

    async def _create(self, name: str, scopes=_UNSET, headers=None, expected=200):
        payload = {"name": name}
        if scopes is not _UNSET:
            payload["scopes"] = scopes
        response = await self.client.post(
            "/api/v1/api-keys",
            headers=headers or self.admin_headers,
            json=payload,
        )
        self.assertEqual(response.status_code, expected, response.text)
        return response

    async def test_scoped_key_enforces_allow_deny_and_auth_me(self):
        name = self._name("read")
        created = await self._create(name, ["analytics.view", "public.view"])
        secret = created.json()["secret"]
        headers = {"X-API-Key": secret}

        allowed = await self.client.get("/api/overview", headers=headers)
        self.assertEqual(allowed.status_code, 200, allowed.text)
        denied = await self.client.get("/api/settings", headers=headers)
        self.assertEqual(denied.status_code, 403, denied.text)

        me = await self.client.get("/api/auth/me", headers=headers)
        self.assertEqual(me.status_code, 200, me.text)
        body = me.json()
        self.assertFalse(body["is_admin"])
        self.assertEqual(body["role"], "viewer")
        self.assertEqual(body["api_key_name"], name)
        self.assertEqual(body["api_key_scopes"], ["analytics.view", "public.view"])
        self.assertEqual(body["permissions"], ["analytics.view", "public.view"])

    async def test_scope_update_and_rotation_preserve_enforcement(self):
        name = self._name("rotate")
        secret = (await self._create(name, ["public.view"])).json()["secret"]
        headers = {"X-API-Key": secret}
        self.assertEqual((await self.client.get("/api/overview", headers=headers)).status_code, 403)

        updated = await self.client.put(
            f"/api/v1/api-keys/{name}/scopes",
            headers=self.admin_headers,
            json={"scopes": ["system.view"]},
        )
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertEqual((await self.client.get("/api/overview", headers=headers)).status_code, 403)
        self.assertEqual((await self.client.get("/api/system/status", headers=headers)).status_code, 200)

        rotated = await self.client.put(f"/api/v1/api-keys/{name}", headers=self.admin_headers)
        self.assertEqual(rotated.status_code, 200, rotated.text)
        self.assertEqual(rotated.json()["scopes"], ["system.view"])
        new_secret = rotated.json()["secret"]
        self.assertEqual((await self.client.get("/api/system/status", headers=headers)).status_code, 401)
        new_headers = {"X-API-Key": new_secret}
        self.assertEqual((await self.client.get("/api/system/status", headers=new_headers)).status_code, 200)
        self.assertEqual((await self.client.get("/api/overview", headers=new_headers)).status_code, 403)

        deleted = await self.client.delete(f"/api/v1/api-keys/{name}", headers=self.admin_headers)
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertEqual((await self.client.get("/api/system/status", headers=new_headers)).status_code, 401)

    async def test_scope_validation_rejects_empty_unknown_and_bot_capabilities(self):
        for index, scopes in enumerate(([], ["unknown.capability"], ["bot.public.view"])):
            with self.subTest(scopes=scopes):
                await self._create(self._name(f"invalid{index}"), scopes, expected=400)

    async def test_scoped_manager_cannot_mint_full_critical_or_rotate_full_key(self):
        manager_name = self._name("manager")
        manager_secret = (
            await self._create(manager_name, ["api_keys.manage", "public.view"])
        ).json()["secret"]
        manager_headers = {"X-API-Key": manager_secret}

        await self._create(self._name("childread"), ["public.view"], headers=manager_headers)
        await self._create(self._name("full"), headers=manager_headers, expected=403)
        await self._create(
            self._name("critical"),
            ["settings.manage"],
            headers=manager_headers,
            expected=403,
        )

        full_name = self._name("fulltarget")
        await self._create(full_name)
        rotated = await self.client.put(
            f"/api/v1/api-keys/{full_name}", headers=manager_headers
        )
        self.assertEqual(rotated.status_code, 403, rotated.text)
        deleted = await self.client.delete(
            f"/api/v1/api-keys/{full_name}", headers=manager_headers
        )
        self.assertEqual(deleted.status_code, 403, deleted.text)

    async def test_legacy_settings_key_can_be_scoped_and_restored(self):
        name = self._name("legacy")
        secret = f"legacy-{uuid.uuid4().hex}"
        update_settings({"api_keys": f"{name}:{secret}"})
        headers = {"X-API-Key": secret}

        scoped = await self.client.put(
            f"/api/v1/api-keys/{name}/scopes",
            headers=self.admin_headers,
            json={"scopes": ["public.view"]},
        )
        self.assertEqual(scoped.status_code, 200, scoped.text)
        self.assertEqual((await self.client.get("/api/overview", headers=headers)).status_code, 403)

        restored = await self.client.put(
            f"/api/v1/api-keys/{name}/scopes",
            headers=self.admin_headers,
            json={"scopes": None},
        )
        self.assertEqual(restored.status_code, 200, restored.text)
        self.assertEqual((await self.client.get("/api/overview", headers=headers)).status_code, 200)

    async def test_single_legacy_key_remains_valid_alongside_list(self):
        list_name = self._name("combined")
        list_secret = f"list-{uuid.uuid4().hex}"
        single_secret = f"single-{uuid.uuid4().hex}"
        update_settings(
            {
                "api_keys": f"{list_name}:{list_secret}",
                "api_key": single_secret,
            }
        )

        for secret in (list_secret, single_secret):
            with self.subTest(secret=secret[:8]):
                response = await self.client.get(
                    "/api/overview", headers={"X-API-Key": secret}
                )
                self.assertEqual(response.status_code, 200, response.text)

    async def test_single_legacy_key_can_be_scoped_and_restored(self):
        single_secret = f"single-{uuid.uuid4().hex}"
        update_settings({"api_key": single_secret})
        try:
            # Der DB-Einzelkey heißt "configured". Eine gleichnamige Env-Quelle
            # ist bewusst read-only und wird fuer diesen Migrationstest isoliert.
            with (
                patch.object(config, "api_key", ""),
                patch.object(config, "api_keys_raw", ""),
            ):
                scoped = await self.client.put(
                    "/api/v1/api-keys/configured/scopes",
                    headers=self.admin_headers,
                    json={"scopes": ["public.view"]},
                )
                self.assertEqual(scoped.status_code, 200, scoped.text)
                self.assertEqual(str(get_settings().get("api_key") or ""), "")
                denied = await self.client.get(
                    "/api/overview", headers={"X-API-Key": single_secret}
                )
                self.assertEqual(denied.status_code, 403, denied.text)

                restored = await self.client.put(
                    "/api/v1/api-keys/configured/scopes",
                    headers=self.admin_headers,
                    json={"scopes": None},
                )
                self.assertEqual(restored.status_code, 200, restored.text)
                allowed = await self.client.get(
                    "/api/overview", headers={"X-API-Key": single_secret}
                )
                self.assertEqual(allowed.status_code, 200, allowed.text)
        finally:
            for row in list_api_keys(include_disabled=True):
                if row.get("name") == "configured":
                    delete_api_key(int(row["id"]))

    async def test_unscoped_new_key_remains_legacy_admin(self):
        name = self._name("fullcompat")
        secret = (await self._create(name)).json()["secret"]
        headers = {"X-API-Key": secret}
        me = await self.client.get("/api/auth/me", headers=headers)
        self.assertTrue(me.json()["is_admin"])
        self.assertEqual(me.json()["role"], "admin")
        self.assertIsNone(me.json()["api_key_scopes"])
        self.assertEqual((await self.client.get("/api/settings", headers=headers)).status_code, 200)


if __name__ == "__main__":
    unittest.main()
