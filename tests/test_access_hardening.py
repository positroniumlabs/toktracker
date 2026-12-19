"""
Regressionstests für die Access-Härtung (Audit P0/P1).

1. ``check_telegram_user_access`` autorisiert ausschließlich über die
   immutable telegram_id: kein automatisches Erben/Mergen von Rechten über
   den (recyclebaren) Telegram-Usernamen, kein automatisches Anhängen von
   Username-only-Legacy-Zeilen an eine neue ID, kein Env-Admin per @username.
2. ``POST /api/telegram/users`` und ``DELETE /api/telegram/users/{id}``
   erzwingen dieselben Self-Edit-, Rollenhierarchie- und Admin-Ziel-Guards
   wie der Permissions-PUT (u.a. gegen Self-Escalation delegierter Nutzer).
"""

try:  # Testumgebung (isolierte DB/Secrets) vor App-Imports setzen
    from . import _bootstrap  # noqa: F401
except ImportError:  # pragma: no cover
    import _bootstrap  # noqa: F401

import unittest
from unittest.mock import patch

import httpx

from app import app
from shared.auth_store import admin_auth_manager
from shared.config import config
from shared.db.users import (
    check_telegram_user_access,
    get_telegram_user_by_id,
    list_telegram_users,
    replace_telegram_user_permissions,
    upsert_telegram_user_permission,
)
from shared.permissions import (
    PERM_USERS_MANAGE,
    ROLE_ADMIN,
    ROLE_MODERATOR,
    ROLE_USER,
)


def _find_by_telegram_id(telegram_id: int):
    for user in list_telegram_users():
        if user.get("telegram_id") is not None and int(user["telegram_id"]) == telegram_id:
            return user
    return None


class TestTelegramIdOnlyAuthorization(unittest.TestCase):
    """Fix 1: Autorisierung nur über die immutable telegram_id."""

    def test_recycled_username_does_not_inherit_legacy_row(self):
        # Legacy-Zeile ohne telegram_id (früher explizit per @username provisioniert)
        legacy = upsert_telegram_user_permission(
            "@ahc_recycled_victim",
            is_allowed=1,
            role=ROLE_ADMIN,
            first_name="Legacy Admin",
        )
        self.assertFalse(legacy.get("telegram_id"))

        # Angreifer mit neuer telegram_id und recyceltem Username
        access = check_telegram_user_access(
            telegram_id=66100001,
            username="ahc_recycled_victim",
            first_name="Angreifer",
        )

        self.assertFalse(access["allowed"])
        self.assertFalse(access["is_admin"])
        self.assertNotEqual(access["role"], ROLE_ADMIN)

        # Legacy-Zeile bleibt unverändert und ungekoppelt
        legacy_after = get_telegram_user_by_id(int(legacy["id"]))
        self.assertFalse(legacy_after.get("telegram_id"))
        self.assertEqual(legacy_after["role"], ROLE_ADMIN)
        self.assertEqual(int(legacy_after["is_allowed"]), 1)

        # Für die neue ID wurde stattdessen eine wartende Anfrage angelegt
        new_row = _find_by_telegram_id(66100001)
        self.assertIsNotNone(new_row)
        self.assertNotEqual(int(new_row["id"]), int(legacy["id"]))
        self.assertEqual(int(new_row["is_allowed"]), 0)

    def test_username_merge_is_not_performed(self):
        row_a = upsert_telegram_user_permission(
            "66100002",
            is_allowed=1,
            role=ROLE_USER,
            username_override="ahc_merge_alice",
        )
        row_b = upsert_telegram_user_permission(
            "@ahc_merge_bob",
            is_allowed=1,
            role=ROLE_ADMIN,
        )

        # Gleicher Username wie Zeile B, aber immutable ID gehört zu Zeile A
        access = check_telegram_user_access(
            telegram_id=66100002,
            username="ahc_merge_bob",
            first_name="Alice",
        )

        # Keine Rechte-Vererbung über den Username
        self.assertTrue(access["allowed"])
        self.assertEqual(access["role"], ROLE_USER)
        self.assertFalse(access["is_admin"])

        # Zeile B wurde weder gelöscht noch gemergt
        row_b_after = get_telegram_user_by_id(int(row_b["id"]))
        self.assertIsNotNone(row_b_after)
        self.assertEqual(row_b_after["role"], ROLE_ADMIN)
        self.assertFalse(row_b_after.get("telegram_id"))

        # Zeile A behält ihre eigene Rolle
        row_a_after = get_telegram_user_by_id(int(row_a["id"]))
        self.assertEqual(row_a_after["role"], ROLE_USER)
        self.assertEqual(int(row_a_after["is_allowed"]), 1)

    def test_env_username_does_not_grant_admin(self):
        with patch.object(config, "telegram_allowed_users_raw", "@ahc_env_admin"):
            access = check_telegram_user_access(
                telegram_id=66100003,
                username="ahc_env_admin",
                first_name="Env Admin",
            )
        self.assertFalse(access["allowed"])
        self.assertFalse(access["is_admin"])
        self.assertNotEqual(access["role"], ROLE_ADMIN)

    def test_env_telegram_id_without_provisioning_stays_pending(self):
        # Der Access-Check provisioniert Env-Admins nicht mehr selbst (S-10).
        # Initiale Admin-Rechte kommen ausschließlich aus init_db()/Break-Glass.
        with patch.object(config, "telegram_allowed_users_raw", "66100004"):
            access = check_telegram_user_access(
                telegram_id=66100004,
                username="ahc_env_id_admin",
                first_name="Env ID Admin",
            )
        self.assertFalse(access["allowed"])
        self.assertFalse(access["is_admin"])
        self.assertNotEqual(access["role"], ROLE_ADMIN)
        self.assertEqual(int(access["user"]["is_allowed"]), 0)


class TestUserManagementApiGuards(unittest.IsolatedAsyncioTestCase):
    """Fix 2: Self-Edit-, Rollenhierarchie- und Admin-Ziel-Guards für POST/DELETE."""

    async def asyncSetUp(self):
        self.transport = httpx.ASGITransport(app=app)
        self.client = httpx.AsyncClient(transport=self.transport, base_url="http://testserver")

    async def asyncTearDown(self):
        await self.client.aclose()

    def _create_user(self, telegram_id: int, role: str = ROLE_USER, grants=()) -> dict:
        user = upsert_telegram_user_permission(
            str(telegram_id),
            is_allowed=1,
            role=role,
            first_name=f"Access Hardening {telegram_id}",
            username_override=f"ahc_api_{telegram_id}",
        )
        if grants:
            replace_telegram_user_permissions(
                int(user["id"]), grants=list(grants), created_by="test"
            )
        return user

    def _headers(self, user: dict) -> dict:
        token = admin_auth_manager.create_session_token(
            admin_label=f"@{user['username']}",
            role=user.get("role") or ROLE_USER,
            is_allowed=True,
            telegram_id=int(user["telegram_id"]),
        )
        return {"X-Admin-Session": token}

    async def test_delegated_user_cannot_escalate_own_role_via_post(self):
        actor = self._create_user(66200001, role=ROLE_MODERATOR, grants=[PERM_USERS_MANAGE])
        res = await self.client.post(
            "/api/telegram/users",
            headers=self._headers(actor),
            json={"identifier": "66200001", "role": "admin", "is_allowed": 1},
        )
        self.assertEqual(res.status_code, 403, res.text)
        row = get_telegram_user_by_id(int(actor["id"]))
        self.assertEqual(row["role"], ROLE_MODERATOR)
        self.assertEqual(int(row["is_allowed"]), 1)

    async def test_delegated_user_cannot_change_own_status_via_post(self):
        actor = self._create_user(66200002, role=ROLE_MODERATOR, grants=[PERM_USERS_MANAGE])
        res = await self.client.post(
            "/api/telegram/users",
            headers=self._headers(actor),
            json={"identifier": "66200002", "role": "moderator", "is_allowed": -1},
        )
        self.assertEqual(res.status_code, 403, res.text)
        row = get_telegram_user_by_id(int(actor["id"]))
        self.assertEqual(int(row["is_allowed"]), 1)

    async def test_delegated_user_cannot_delete_self(self):
        actor = self._create_user(66200003, role=ROLE_MODERATOR, grants=[PERM_USERS_MANAGE])
        res = await self.client.delete(
            f"/api/telegram/users/{actor['id']}", headers=self._headers(actor)
        )
        self.assertEqual(res.status_code, 403, res.text)
        self.assertIsNotNone(get_telegram_user_by_id(int(actor["id"])))

    async def test_delegated_user_cannot_modify_admin_via_post(self):
        admin = self._create_user(66200004, role=ROLE_ADMIN)
        actor = self._create_user(66200005, role=ROLE_MODERATOR, grants=[PERM_USERS_MANAGE])
        res = await self.client.post(
            "/api/telegram/users",
            headers=self._headers(actor),
            json={"identifier": "66200004", "role": "user", "is_allowed": 1},
        )
        self.assertEqual(res.status_code, 403, res.text)
        row = get_telegram_user_by_id(int(admin["id"]))
        self.assertEqual(row["role"], ROLE_ADMIN)

    async def test_delegated_user_cannot_delete_admin(self):
        admin = self._create_user(66200006, role=ROLE_ADMIN)
        actor = self._create_user(66200007, role=ROLE_MODERATOR, grants=[PERM_USERS_MANAGE])
        res = await self.client.delete(
            f"/api/telegram/users/{admin['id']}", headers=self._headers(actor)
        )
        self.assertEqual(res.status_code, 403, res.text)
        self.assertIsNotNone(get_telegram_user_by_id(int(admin["id"])))

    async def test_delegated_user_cannot_grant_admin_role(self):
        actor = self._create_user(66200008, role=ROLE_MODERATOR, grants=[PERM_USERS_MANAGE])
        res = await self.client.post(
            "/api/telegram/users",
            headers=self._headers(actor),
            json={"identifier": "66200009", "role": "admin", "is_allowed": 1},
        )
        self.assertEqual(res.status_code, 403, res.text)
        self.assertIsNone(_find_by_telegram_id(66200009))

    async def test_actor_cannot_manage_higher_role(self):
        target = self._create_user(66200010, role=ROLE_MODERATOR)
        actor = self._create_user(66200011, role=ROLE_USER, grants=[PERM_USERS_MANAGE])
        headers = self._headers(actor)

        res = await self.client.post(
            "/api/telegram/users",
            headers=headers,
            json={"identifier": "66200010", "role": "user", "is_allowed": 1},
        )
        self.assertEqual(res.status_code, 403, res.text)

        res = await self.client.delete(
            f"/api/telegram/users/{target['id']}", headers=headers
        )
        self.assertEqual(res.status_code, 403, res.text)
        self.assertIsNotNone(get_telegram_user_by_id(int(target["id"])))

    async def test_actor_cannot_grant_higher_role_than_own(self):
        actor = self._create_user(66200012, role=ROLE_USER, grants=[PERM_USERS_MANAGE])
        res = await self.client.post(
            "/api/telegram/users",
            headers=self._headers(actor),
            json={"identifier": "66200013", "role": "moderator", "is_allowed": 1},
        )
        self.assertEqual(res.status_code, 403, res.text)
        self.assertIsNone(_find_by_telegram_id(66200013))

    async def test_admin_cannot_change_own_role_or_delete_self(self):
        admin = self._create_user(66200014, role=ROLE_ADMIN)
        headers = self._headers(admin)

        res = await self.client.post(
            "/api/telegram/users",
            headers=headers,
            json={"identifier": "66200014", "role": "user", "is_allowed": 1},
        )
        self.assertEqual(res.status_code, 403, res.text)

        res = await self.client.delete(
            f"/api/telegram/users/{admin['id']}", headers=headers
        )
        self.assertEqual(res.status_code, 403, res.text)

        row = get_telegram_user_by_id(int(admin["id"]))
        self.assertEqual(row["role"], ROLE_ADMIN)

    async def test_admin_can_manage_regular_users(self):
        admin = self._create_user(66200015, role=ROLE_ADMIN)
        headers = self._headers(admin)

        res = await self.client.post(
            "/api/telegram/users",
            headers=headers,
            json={"identifier": "66200016", "role": "moderator", "is_allowed": 1},
        )
        self.assertEqual(res.status_code, 200, res.text)
        created = res.json()["user"]

        res = await self.client.post(
            "/api/telegram/users",
            headers=headers,
            json={"identifier": "66200016", "role": "user", "is_allowed": 1},
        )
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.json()["user"]["role"], ROLE_USER)

        res = await self.client.delete(
            f"/api/telegram/users/{created['id']}", headers=headers
        )
        self.assertEqual(res.status_code, 200, res.text)
        self.assertIsNone(get_telegram_user_by_id(int(created["id"])))

    async def test_admin_can_manage_other_admin(self):
        admin_a = self._create_user(66200017, role=ROLE_ADMIN)
        admin_b = self._create_user(66200018, role=ROLE_ADMIN)
        res = await self.client.post(
            "/api/telegram/users",
            headers=self._headers(admin_a),
            json={"identifier": "66200018", "role": "moderator", "is_allowed": 1},
        )
        self.assertEqual(res.status_code, 200, res.text)
        row = get_telegram_user_by_id(int(admin_b["id"]))
        self.assertEqual(row["role"], ROLE_MODERATOR)

    async def test_admin_can_provision_by_username_explicitly(self):
        # Explizite administrative Provisionierung per @username bleibt erlaubt,
        # wird aber nicht mehr automatisch an eine neue telegram_id gehängt.
        admin = self._create_user(66200019, role=ROLE_ADMIN)
        res = await self.client.post(
            "/api/telegram/users",
            headers=self._headers(admin),
            json={"identifier": "@ahc_provisioned", "role": "user", "is_allowed": 1},
        )
        self.assertEqual(res.status_code, 200, res.text)
        self.assertFalse(res.json()["user"].get("telegram_id"))

    async def test_api_key_can_manage_users(self):
        res = await self.client.post(
            "/api/telegram/users",
            headers={"X-API-Key": "test-api-key"},
            json={"identifier": "66200020", "role": "user", "is_allowed": 1},
        )
        self.assertEqual(res.status_code, 200, res.text)

        created = res.json()["user"]
        res = await self.client.delete(
            f"/api/telegram/users/{created['id']}",
            headers={"X-API-Key": "test-api-key"},
        )
        self.assertEqual(res.status_code, 200, res.text)

    async def test_users_manage_permission_is_required(self):
        plain = self._create_user(66200021, role=ROLE_USER)
        headers = self._headers(plain)

        res = await self.client.post(
            "/api/telegram/users",
            headers=headers,
            json={"identifier": "66200022", "role": "user", "is_allowed": 1},
        )
        self.assertEqual(res.status_code, 403, res.text)

        res = await self.client.delete("/api/telegram/users/1", headers=headers)
        self.assertEqual(res.status_code, 403, res.text)


if __name__ == "__main__":
    unittest.main()
