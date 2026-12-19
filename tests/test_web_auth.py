"""Tests für lokale Web-Konten und den kombinierten Login."""

try:  # Testumgebung (isolierte DB/Secrets) vor App-Imports setzen
    from . import _bootstrap  # noqa: F401
except ImportError:  # pragma: no cover
    import _bootstrap  # noqa: F401

import unittest
import uuid
from unittest.mock import patch

import httpx
from argon2 import PasswordHasher, Type

from app import app
from shared.api_deps import verify_session_token
from shared.auth_store import AdminAuthManager, admin_auth_manager
from shared.config import config
from shared.db import get_db
from shared.db import web_users as web_user_store
from shared.db.web_users import (
    authenticate_web_user,
    create_web_user,
    delete_web_user,
    get_web_user_by_username,
    update_web_user,
)

PASSWORD = "correct-horse-123"


def _username(prefix: str = "web") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def _fast_hasher() -> PasswordHasher:
    return PasswordHasher(time_cost=1, memory_cost=1024, parallelism=1, type=Type.ID)


def _create_user(role: str = "admin", is_allowed: int = 1, prefix: str = "web"):
    username = _username(prefix)
    user = create_web_user(
        username=username,
        password=PASSWORD,
        role=role,
        is_allowed=is_allowed,
        display_name="Test User",
    )
    return username, user


class TestWebUserStore(unittest.TestCase):
    def setUp(self):
        self.hash_patch = patch.object(web_user_store, "PASSWORD_HASHER", _fast_hasher())
        self.hash_patch.start()
        web_user_store._dummy_password_hash.cache_clear()

    def tearDown(self):
        web_user_store._dummy_password_hash.cache_clear()
        self.hash_patch.stop()

    def test_argon2_hash_and_case_insensitive_authentication(self):
        username, user = _create_user()

        with get_db() as conn:
            row = conn.execute(
                "SELECT password_hash FROM web_users WHERE id = ?",
                (user["id"],),
            ).fetchone()
        encoded_hash = str(row["password_hash"])
        self.assertTrue(encoded_hash.startswith("$argon2id$"))
        self.assertNotEqual(encoded_hash, PASSWORD)
        self.assertNotIn("password_hash", user)
        self.assertNotIn("password_hash", get_web_user_by_username(username))

        authenticated = authenticate_web_user(username.upper(), PASSWORD)
        self.assertIsNotNone(authenticated)
        self.assertEqual(int(authenticated["id"]), int(user["id"]))
        self.assertIsNone(authenticate_web_user(username, "wrong-password"))
        self.assertIsNone(authenticate_web_user(_username("missing"), PASSWORD))

    def test_password_policy_and_duplicate_username(self):
        username, _user = _create_user()
        with self.assertRaises(ValueError):
            create_web_user(username=_username("short"), password="short")
        with self.assertRaises(ValueError):
            create_web_user(username=username.upper(), password=PASSWORD)

        _other_username, other_user = _create_user(prefix="other")
        with self.assertRaises(ValueError):
            update_web_user(int(other_user["id"]), username=username)

    def test_local_session_revocation_is_per_user(self):
        _username_a, user_a = _create_user(prefix="revoka")
        _username_b, user_b = _create_user(prefix="revokb")
        token_a = admin_auth_manager.create_session_token(
            admin_label="a", role="admin", web_user_id=int(user_a["id"])
        )
        token_b = admin_auth_manager.create_session_token(
            admin_label="b", role="admin", web_user_id=int(user_b["id"])
        )

        payload_a = admin_auth_manager.verify_session_token(token_a)
        self.assertEqual(payload_a["auth_provider"], "local")
        with self.assertRaises(ValueError):
            admin_auth_manager.create_session_token(web_user_id=0)
        with self.assertRaises(ValueError):
            admin_auth_manager.create_session_token(telegram_id="invalid", web_user_id=int(user_a["id"]))
        self.assertEqual(payload_a["web_user_id"], int(user_a["id"]))
        self.assertNotIn("telegram_id", payload_a)
        self.assertEqual(
            payload_a["exp"] - payload_a["iat"],
            admin_auth_manager.session_ttl_seconds(),
        )

        update_web_user(int(user_a["id"]), role="viewer")
        self.assertIsNone(admin_auth_manager.verify_session_token(token_a))
        self.assertIsNotNone(admin_auth_manager.verify_session_token(token_b))

        fresh_a = admin_auth_manager.create_session_token(
            admin_label="a", role="admin", web_user_id=int(user_a["id"])
        )
        enriched = verify_session_token(fresh_a)
        self.assertEqual(enriched["role"], "viewer")

        update_web_user(int(user_a["id"]), password="new-password-456")
        self.assertIsNone(admin_auth_manager.verify_session_token(fresh_a))

        self.assertTrue(delete_web_user(int(user_b["id"])))
        self.assertIsNone(admin_auth_manager.verify_session_token(token_b))


class TestWebLoginEndpoint(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.hash_patch = patch.object(web_user_store, "PASSWORD_HASHER", _fast_hasher())
        self.hash_patch.start()
        web_user_store._dummy_password_hash.cache_clear()
        client_ip = f"198.51.100.{uuid.uuid4().int % 200 + 1}"
        self.transport = httpx.ASGITransport(app=app, client=(client_ip, 12345))
        self.client = httpx.AsyncClient(transport=self.transport, base_url="http://testserver")

    async def asyncTearDown(self):
        await self.client.aclose()
        web_user_store._dummy_password_hash.cache_clear()
        self.hash_patch.stop()

    async def test_local_login_sets_cookie_and_identity(self):
        username, user = _create_user()
        res = await self.client.post(
            "/api/auth/password",
            json={"username": username, "password": PASSWORD},
        )
        self.assertEqual(res.status_code, 200, res.text)
        body = res.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["auth_provider"], "local")
        self.assertEqual(body["role"], "admin")
        self.assertIn(AdminAuthManager.COOKIE_NAME, res.cookies)

        token = res.cookies[AdminAuthManager.COOKIE_NAME]
        payload = admin_auth_manager.verify_session_token(token)
        self.assertEqual(payload["web_user_id"], int(user["id"]))
        self.assertNotIn("telegram_id", payload)

        me = await self.client.get("/api/auth/me")
        self.assertEqual(me.status_code, 200)
        self.assertTrue(me.json()["authenticated"])
        self.assertEqual(me.json()["auth_provider"], "local")
        self.assertEqual(me.json()["role"], "admin")
        self.assertEqual(me.json()["admin_label"], username)

    async def test_wrong_credentials_have_same_generic_error(self):
        username, _user = _create_user()
        wrong = await self.client.post(
            "/api/auth/password",
            json={"username": username, "password": "wrong-password"},
        )
        unknown = await self.client.post(
            "/api/auth/password",
            json={"username": _username("missing"), "password": PASSWORD},
        )
        self.assertEqual(wrong.status_code, 401)
        self.assertEqual(unknown.status_code, 401)
        self.assertEqual(wrong.json()["detail"], unknown.json()["detail"])
        self.assertNotIn(AdminAuthManager.COOKIE_NAME, wrong.cookies)

    async def test_blocked_local_user_gets_403(self):
        username, _user = _create_user(is_allowed=0)
        res = await self.client.post(
            "/api/auth/password",
            json={"username": username, "password": PASSWORD},
        )
        self.assertEqual(res.status_code, 403)
        self.assertNotIn(AdminAuthManager.COOKIE_NAME, res.cookies)

    async def test_local_account_block_is_enforced_at_access_gate(self):
        username, user = _create_user()
        with patch.object(config, "access_gate", "whitelist"):
            login = await self.client.post(
                "/api/auth/password",
                json={"username": username, "password": PASSWORD},
            )
            self.assertEqual(login.status_code, 200, login.text)
            allowed = await self.client.get("/api/overview")
            self.assertEqual(allowed.status_code, 200, allowed.text)

            update_web_user(int(user["id"]), is_allowed=-1)
            blocked = await self.client.get("/api/overview")
            self.assertEqual(blocked.status_code, 401, blocked.text)

    async def test_legacy_env_password_fallback_keeps_delegated_ttl(self):
        with patch.object(config, "admin_password", "legacy-password-123"):
            res = await self.client.post(
                "/api/auth/password",
                json={"password": "legacy-password-123"},
            )
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.json()["auth_provider"], "delegated")
        token = res.cookies[AdminAuthManager.COOKIE_NAME]
        payload = admin_auth_manager.verify_session_token(token)
        self.assertNotIn("web_user_id", payload)
        self.assertEqual(
            payload["exp"] - payload["iat"],
            admin_auth_manager.DELEGATED_SESSION_TTL_SECONDS,
        )

    async def test_login_page_has_no_telegram_widget_and_keeps_local_login(self):
        # Telegram-OAuth-/OTP-Web-Login wurde vollständig entfernt; die Seite
        # darf das Widget unabhängig von der Bot-Konfiguration nie mehr
        # ausliefern, der lokale Passwort-Login bleibt erhalten.
        with patch.object(config, "telegram_bot_username", ""), patch.object(config, "telegram_bot_token", ""):
            res = await self.client.get("/login")
        self.assertEqual(res.status_code, 200)
        self.assertIn('id="formLocalLogin"', res.text)
        self.assertNotIn("data-telegram-login", res.text)
        self.assertNotIn("telegram-widget.js", res.text)
        self.assertNotIn("onTelegramAuth", res.text)

        with patch.object(config, "telegram_bot_username", "real_bot"), patch.object(config, "telegram_bot_token", "token"):
            res = await self.client.get("/login")
        self.assertEqual(res.status_code, 200)
        self.assertIn('id="formLocalLogin"', res.text)
        self.assertNotIn("data-telegram-login", res.text)
        self.assertNotIn('data-onauth="onTelegramAuth(user)"', res.text)

    async def test_legacy_password_form_remains_available_during_migration(self):
        with patch.object(config, "admin_password", "legacy-password-123"):
            res = await self.client.get("/login")
        self.assertEqual(res.status_code, 200)
        self.assertIn('id="formLegacyPassword"', res.text)
        self.assertIn('id="inputLegacyPassword"', res.text)
        self.assertIn('id="formLocalLogin"', res.text)


if __name__ == "__main__":
    unittest.main()
