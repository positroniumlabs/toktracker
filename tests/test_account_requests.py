"""Tests für lokale Kontoanträge, Telegram-Verknüpfung und Einmal-Setup."""

try:  # Testumgebung (isolierte DB/Secrets) vor App-Imports setzen
    from . import _bootstrap  # noqa: F401
except ImportError:  # pragma: no cover
    import _bootstrap  # noqa: F401

import unittest
import uuid
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

import httpx
from argon2 import PasswordHasher, Type

import telegram_service as telegram_module
from app import app
from routers import account_requests as account_router
from shared.auth_store import AdminAuthManager
from shared.config import config
from shared.db import get_db
from shared.db import web_users as web_user_store
from shared.db.account_requests import (
    activate_account_setup,
    approve_account_request,
    create_account_request,
    get_account_request,
    get_account_setup_context,
    issue_account_setup_token,
    mark_account_notification,
    reject_account_request,
    verify_telegram_identity,
)
from shared.db.web_users import authenticate_web_user, get_web_user_by_username

PASSWORD = "correct-horse-123"


def _username(prefix: str = "account") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def _telegram_username() -> str:
    return f"user{uuid.uuid4().hex[:12]}"


def _telegram_id() -> int:
    return 100000 + (uuid.uuid4().int % 1000000000)


def _fast_hasher() -> PasswordHasher:
    return PasswordHasher(time_cost=1, memory_cost=1024, parallelism=1, type=Type.ID)


def _token_from_start_url(url: str) -> str:
    start = parse_qs(urlsplit(url).query)["start"][0]
    assert start.startswith("account_")
    return start[len("account_"):]


def _token_from_setup_url(url: str) -> str:
    return parse_qs(urlsplit(url).query)["token"][0]


class TestAccountRequestStore(unittest.TestCase):
    def setUp(self):
        self.hash_patch = patch.object(web_user_store, "PASSWORD_HASHER", _fast_hasher())
        self.hash_patch.start()
        web_user_store._dummy_password_hash.cache_clear()

    def tearDown(self):
        web_user_store._dummy_password_hash.cache_clear()
        self.hash_patch.stop()

    def _create(self, prefix: str = "account"):
        username = _username(prefix)
        created = create_account_request(username, _telegram_username(), "Bitte freigeben")
        return username, created, int(created["request"]["id"])

    def test_full_flow_activates_only_after_one_time_password_setup(self):
        username, created, request_id = self._create()
        telegram_token = created["telegram_token"]
        telegram_id = _telegram_id()

        self.assertEqual(created["request"]["status"], "awaiting_telegram")
        self.assertIsNone(get_web_user_by_username(username))
        with get_db() as conn:
            row = conn.execute(
                "SELECT telegram_token_hash FROM account_requests WHERE id = ?",
                (request_id,),
            ).fetchone()
        self.assertNotEqual(row["telegram_token_hash"], telegram_token)
        self.assertEqual(len(row["telegram_token_hash"]), 64)

        verified = verify_telegram_identity(
            telegram_token,
            telegram_id,
            "verified_user",
            telegram_id,
            "Test Person",
            True,
        )
        self.assertEqual(verified["status"], "pending")
        self.assertEqual(int(verified["telegram_id"]), telegram_id)
        self.assertEqual(int(verified["telegram_chat_id"]), telegram_id)
        self.assertEqual(int(verified["identity_mismatch"]), 1)
        with get_db() as conn:
            telegram_row = conn.execute(
                "SELECT id FROM telegram_users WHERE telegram_id = ?",
                (telegram_id,),
            ).fetchone()
        self.assertIsNone(telegram_row)

        approved = approve_account_request(request_id, "user", "admin-test")
        setup_token = approved["setup_token"]
        self.assertEqual(approved["request"]["status"], "approved")
        self.assertEqual(approved["request"]["notification_status"], "pending")
        self.assertIsNone(get_web_user_by_username(username))
        self.assertEqual(get_account_setup_context(setup_token)["username"], username)

        activated = activate_account_setup(setup_token, PASSWORD)
        self.assertEqual(activated["request"]["status"], "completed")
        self.assertEqual(int(activated["user"]["is_allowed"]), 1)
        self.assertNotIn("password_hash", activated["user"])
        self.assertNotIn("setup_token_hash", activated["request"])
        self.assertIsNotNone(authenticate_web_user(username, PASSWORD))
        with self.assertRaises(ValueError):
            activate_account_setup(setup_token, PASSWORD)
        with get_db() as conn:
            row = conn.execute(
                "SELECT password_hash FROM web_users WHERE id = ?",
                (activated["user"]["id"],),
            ).fetchone()
        self.assertTrue(row["password_hash"].startswith("$argon2id$"))
        self.assertNotEqual(row["password_hash"], PASSWORD)

    def test_retry_invalidates_old_token_and_reject_creates_no_account(self):
        username, created, request_id = self._create("retry")
        telegram_id = _telegram_id()
        verify_telegram_identity(
            created["telegram_token"], telegram_id, _telegram_username(), telegram_id, "", True
        )
        first = approve_account_request(request_id, "viewer", "admin-test")
        second = issue_account_setup_token(request_id)

        with self.assertRaises(ValueError):
            get_account_setup_context(first["setup_token"])
        self.assertFalse(
            mark_account_notification(
                request_id,
                first["setup_token_hash"],
                False,
                "stale attempt",
            )
        )
        self.assertTrue(
            mark_account_notification(
                request_id,
                second["setup_token_hash"],
                False,
                "bot unavailable",
            )
        )
        self.assertEqual(get_account_request(request_id)["notification_status"], "failed")

        reject_account_request(request_id, "admin-test")
        with self.assertRaises(ValueError):
            get_account_setup_context(second["setup_token"])
        self.assertIsNone(get_web_user_by_username(username))

        # Die aktive Username-Bindung wird bei Ablehnung wieder freigegeben.
        replacement = create_account_request(username, _telegram_username())
        self.assertEqual(replacement["request"]["status"], "awaiting_telegram")

    def test_private_chat_is_required_and_expiry_is_enforced(self):
        username, created, request_id = self._create("expiry")
        telegram_id = _telegram_id()
        with self.assertRaises(ValueError):
            verify_telegram_identity(
                created["telegram_token"], telegram_id, _telegram_username(), telegram_id, "", False
            )
        self.assertEqual(get_account_request(request_id)["status"], "awaiting_telegram")

        verify_telegram_identity(
            created["telegram_token"], telegram_id, _telegram_username(), telegram_id, "", True
        )
        approved = approve_account_request(request_id, "user", "admin-test")
        with get_db() as conn:
            conn.execute(
                "UPDATE account_requests SET setup_token_expires_at = ? WHERE id = ?",
                (datetime.now() - timedelta(seconds=5), request_id),
            )
        with self.assertRaises(ValueError):
            get_account_setup_context(approved["setup_token"])
        with self.assertRaises(ValueError):
            activate_account_setup(approved["setup_token"], PASSWORD)
        self.assertIsNone(get_web_user_by_username(username))


class TestAccountRequestApi(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.hash_patch = patch.object(web_user_store, "PASSWORD_HASHER", _fast_hasher())
        self.hash_patch.start()
        web_user_store._dummy_password_hash.cache_clear()
        self.config_patches = [
            patch.object(config, "telegram_bot_username", "test_bot"),
            patch.object(config, "telegram_bot_token", "test-token"),
            patch.object(config, "app_public_url", "https://tracker.example/track"),
            patch.object(config, "access_gate", "whitelist"),
        ]
        for config_patch in self.config_patches:
            config_patch.start()
        self.bot_patch = patch.object(
            account_router.telegram_bot_service,
            "send_account_setup_message",
            new=AsyncMock(return_value={"ok": True}),
        )
        self.bot_mock = self.bot_patch.start()
        client_ip = f"198.51.100.{uuid.uuid4().int % 200 + 1}"
        self.transport = httpx.ASGITransport(app=app, client=(client_ip, 12345))
        self.client = httpx.AsyncClient(transport=self.transport, base_url="http://testserver")
        self.admin_headers = {"X-API-Key": "test-api-key"}

    async def asyncTearDown(self):
        await self.client.aclose()
        self.bot_patch.stop()
        for config_patch in reversed(self.config_patches):
            config_patch.stop()
        web_user_store._dummy_password_hash.cache_clear()
        self.hash_patch.stop()

    async def _create_via_api(self, prefix: str = "api"):
        username = _username(prefix)
        telegram_username = _telegram_username()
        res = await self.client.post(
            "/api/account-requests",
            json={
                "username": username,
                "telegram_username": telegram_username,
                "message": "Testantrag",
            },
        )
        self.assertEqual(res.status_code, 200, res.text)
        return username, telegram_username, res.json()

    async def test_public_flow_has_no_login_before_setup_and_no_token_leak(self):
        page = await self.client.get("/account/request")
        self.assertEqual(page.status_code, 200)
        self.assertIn('id="formAccountRequest"', page.text)
        self.assertNotIn('type="password"', page.text)

        username, telegram_username, created = await self._create_via_api()
        self.assertNotIn(AdminAuthManager.COOKIE_NAME, self.client.cookies)
        telegram_token = _token_from_start_url(created["telegram_url"])
        request_id = int(created["request"]["id"])

        early_login = await self.client.post(
            "/api/auth/password",
            json={"username": username, "password": PASSWORD},
        )
        self.assertEqual(early_login.status_code, 401)

        telegram_id = _telegram_id()
        verify_telegram_identity(
            telegram_token, telegram_id, telegram_username, telegram_id, "API Test", True
        )
        unauthorized_list = await self.client.get("/api/account-requests")
        self.assertEqual(unauthorized_list.status_code, 401)
        listing = await self.client.get("/api/account-requests", headers=self.admin_headers)
        self.assertEqual(listing.status_code, 200, listing.text)
        listed = next(
            row for row in listing.json()["requests"] if int(row["id"]) == request_id
        )
        self.assertEqual(listed["status"], "pending")

        approved = await self.client.post(
            f"/api/account-requests/{request_id}/approve",
            headers=self.admin_headers,
            json={"role": "user"},
        )
        self.assertEqual(approved.status_code, 200, approved.text)
        self.bot_mock.assert_awaited_once()
        setup_url = self.bot_mock.await_args.kwargs["setup_url"]
        setup_token = _token_from_setup_url(setup_url)
        self.assertNotIn(setup_token, approved.text)
        self.assertTrue(approved.json()["notification"]["sent"])
        self.assertIsNone(get_web_user_by_username(username))

        before_setup = await self.client.post(
            "/api/auth/password",
            json={"username": username, "password": PASSWORD},
        )
        self.assertEqual(before_setup.status_code, 401)

        setup_page = await self.client.get(f"/account/setup?token={setup_token}")
        self.assertEqual(setup_page.status_code, 200)
        self.assertEqual(setup_page.headers.get("referrer-policy"), "no-referrer")
        self.assertIn('id="formAccountSetup"', setup_page.text)
        setup = await self.client.post(
            "/api/account/setup",
            json={
                "token": setup_token,
                "password": PASSWORD,
                "password_confirm": PASSWORD,
            },
        )
        self.assertEqual(setup.status_code, 200, setup.text)
        self.assertNotIn(AdminAuthManager.COOKIE_NAME, setup.cookies)
        self.assertIsNotNone(get_web_user_by_username(username))

        reused = await self.client.post(
            "/api/account/setup",
            json={
                "token": setup_token,
                "password": PASSWORD,
                "password_confirm": PASSWORD,
            },
        )
        self.assertEqual(reused.status_code, 400)
        login = await self.client.post(
            "/api/auth/password",
            json={"username": username, "password": PASSWORD},
        )
        self.assertEqual(login.status_code, 200, login.text)
        self.assertIn(AdminAuthManager.COOKIE_NAME, login.cookies)

    async def test_account_request_page_supports_base_path(self):
        with patch.object(config, "app_base_path", "/track"):
            res = await self.client.get(
                "/track/account/request",
                headers={"X-Forwarded-Prefix": "/track"},
            )
        self.assertEqual(res.status_code, 200, res.text)
        self.assertIn('<base href="/track/"', res.text)
        self.assertIn('href="static/account.css', res.text)
        self.assertNotIn('href="/track/track/', res.text)

    async def test_failed_notification_is_visible_and_retry_uses_new_token(self):
        username, telegram_username, created = await self._create_via_api("notify")
        request_id = int(created["request"]["id"])
        telegram_id = _telegram_id()
        verify_telegram_identity(
            _token_from_start_url(created["telegram_url"]),
            telegram_id,
            telegram_username,
            telegram_id,
            "",
            True,
        )
        self.bot_mock.return_value = {"ok": False, "error": "bot offline"}
        approved = await self.client.post(
            f"/api/account-requests/{request_id}/approve",
            headers=self.admin_headers,
            json={"role": "user"},
        )
        self.assertEqual(approved.status_code, 200, approved.text)
        self.assertFalse(approved.json()["notification"]["sent"])
        self.assertEqual(approved.json()["notification"]["status"], "failed")
        first_url = self.bot_mock.await_args.kwargs["setup_url"]
        first_token = _token_from_setup_url(first_url)
        self.assertNotIn(first_token, approved.text)

        self.bot_mock.return_value = {"ok": True}
        retry = await self.client.post(
            f"/api/account-requests/{request_id}/notify",
            headers=self.admin_headers,
        )
        self.assertEqual(retry.status_code, 200, retry.text)
        self.assertTrue(retry.json()["notification"]["sent"])
        second_url = self.bot_mock.await_args.kwargs["setup_url"]
        second_token = _token_from_setup_url(second_url)
        self.assertNotEqual(first_token, second_token)
        with self.assertRaises(ValueError):
            get_account_setup_context(first_token)
        self.assertEqual(get_account_setup_context(second_token)["username"], username)
        self.assertIsNone(get_web_user_by_username(username))


class TestAccountRequestBotDeepLink(unittest.IsolatedAsyncioTestCase):
    async def test_start_deep_link_bypasses_generic_authorize_without_whitelist_row(self):
        if not hasattr(telegram_module, "ChatType"):
            self.skipTest("python-telegram-bot ist in dieser Umgebung nicht installiert")
        created = create_account_request(_username("bot"), _telegram_username())
        request_id = int(created["request"]["id"])
        telegram_id = _telegram_id()
        token = created["telegram_token"]
        message = SimpleNamespace(
            text=f"/start account_{token}",
            reply_text=AsyncMock(),
        )
        update = SimpleNamespace(
            effective_message=message,
            effective_chat=SimpleNamespace(type=telegram_module.ChatType.PRIVATE, id=telegram_id),
            effective_user=SimpleNamespace(
                id=telegram_id,
                username=_telegram_username(),
                first_name="Bot Test",
            ),
        )
        context = SimpleNamespace(args=[f"account_{token}"])
        with patch.object(
            telegram_module.telegram_bot_service,
            "_authorize",
            new=AsyncMock(),
        ) as authorize:
            await telegram_module.telegram_bot_service._cmd_help(update, context)
        authorize.assert_not_awaited()
        self.assertEqual(get_account_request(request_id)["status"], "pending")
        with get_db() as conn:
            row = conn.execute(
                "SELECT id FROM telegram_users WHERE telegram_id = ?",
                (telegram_id,),
            ).fetchone()
        self.assertIsNone(row)


if __name__ == "__main__":
    unittest.main()
