"""
Tests für den Betrieb unter einem URL-Unterpfad (z.B. https://host/track).

Der Reverse-Proxy setzt ``X-Forwarded-Prefix``; die App entfernt den Präfix
vor dem Routing und erzeugt Links/Redirects wieder mit Präfix.
"""

try:  # Testumgebung (isolierte DB/Secrets) vor App-Imports setzen
    from . import _bootstrap  # noqa: F401
except ImportError:  # pragma: no cover
    import _bootstrap  # noqa: F401

import unittest
import urllib.parse
from unittest.mock import patch

import httpx

from app import app
from shared.auth_store import AdminAuthManager, admin_auth_manager
from shared.config import config


class TestBasePathDeployment(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.transport = httpx.ASGITransport(app=app)
        self.client = httpx.AsyncClient(transport=self.transport, base_url="http://testserver")
        self.base_path_patch = patch.object(config, "app_base_path", "/track")
        self.base_path_patch.start()
        self.telegram_username_patch = patch.object(config, "telegram_bot_username", "test_bot")
        self.telegram_username_patch.start()
        self.telegram_token_patch = patch.object(config, "telegram_bot_token", "test-token")
        self.telegram_token_patch.start()

    async def asyncTearDown(self):
        self.telegram_token_patch.stop()
        self.telegram_username_patch.stop()
        self.base_path_patch.stop()
        await self.client.aclose()

    def prefixed(self, path: str) -> str:
        return {"X-Forwarded-Prefix": "/track"} if path else {}

    async def test_health_works_with_and_without_prefix(self):
        # Der Proxy darf den Präfix bereits entfernt haben oder ihn durchreichen.
        for path in ("/api/health", "/track/api/health"):
            with self.subTest(path=path):
                res = await self.client.get(path, headers=self.prefixed(path))
                self.assertEqual(res.status_code, 200)

    async def test_static_assets_work_under_prefix(self):
        for path in ("/track/static/style.css", "/track/static/dashboard.js"):
            with self.subTest(path=path):
                res = await self.client.get(path, headers=self.prefixed(path))
                self.assertEqual(res.status_code, 200)
                self.assertGreater(len(res.content), 0)

    async def test_landing_page_gets_base_tag_and_relative_assets(self):
        res = await self.client.get("/track/", headers=self.prefixed("/track/"))
        self.assertEqual(res.status_code, 200)
        self.assertIn('<base href="/track/"', res.text)
        self.assertIn('href="static/landing.css', res.text)
        self.assertNotIn('href="/static/', res.text)

    async def test_root_deployment_keeps_root_base(self):
        res = await self.client.get("/")
        self.assertEqual(res.status_code, 200)
        self.assertIn('<base href="/"', res.text)
        self.assertIn('href="static/', res.text)

    async def test_login_page_uses_prefixed_base_and_relative_assets(self):
        res = await self.client.get("/track/login", headers=self.prefixed("/track/login"))
        self.assertEqual(res.status_code, 200)
        self.assertIn('<base href="/track/"', res.text)
        self.assertIn('href="static/style.css', res.text)
        self.assertIn('src="static/common.js', res.text)
        self.assertIn('withNext("api/auth/password"', res.text)
        self.assertNotIn('fetch("/api/', res.text)

    async def test_login_page_keeps_next_redirect_target(self):
        res = await self.client.get(
            "/track/login?next=/chat-intelligence",
            headers=self.prefixed("/track/login"),
        )
        self.assertEqual(res.status_code, 200)
        self.assertIn('var LOGIN_NEXT = "/chat-intelligence"', res.text)
        # Telegram-Web-Logins (OAuth-Widget/OTP) sind entfernt: keine
        # Widget-Markup-Reste mehr auf der Login-Seite.
        self.assertNotIn("data-telegram-login", res.text)
        self.assertNotIn("data-onauth", res.text)
        self.assertNotIn("telegram-widget.js", res.text)
        self.assertNotIn("data-auth-url", res.text)

    async def test_authenticated_login_redirects_to_next_with_prefix(self):
        token = admin_auth_manager.create_session_token(admin_label="base_path_admin")
        self.client.cookies.set(AdminAuthManager.COOKIE_NAME, token)
        res = await self.client.get(
            "/track/login?next=/chat-intelligence",
            headers=self.prefixed("/track/login"),
            follow_redirects=False,
        )
        self.assertEqual(res.status_code, 302)
        self.assertEqual(res.headers["location"], "/track/chat-intelligence")

    async def test_authenticated_login_does_not_double_prefix_next(self):
        token = admin_auth_manager.create_session_token(admin_label="base_path_admin")
        self.client.cookies.set(AdminAuthManager.COOKIE_NAME, token)
        res = await self.client.get(
            "/track/login?next=/track/chat-intelligence",
            headers=self.prefixed("/track/login"),
            follow_redirects=False,
        )
        self.assertEqual(res.status_code, 302)
        self.assertEqual(res.headers["location"], "/track/chat-intelligence")

    async def test_authenticated_login_rejects_external_next(self):
        token = admin_auth_manager.create_session_token(admin_label="base_path_admin")
        self.client.cookies.set(AdminAuthManager.COOKIE_NAME, token)
        for target in ("https://evil.example/", "//evil.example/x", "/\\evil.example"):
            with self.subTest(target=target):
                res = await self.client.get(
                    f"/track/login?next={urllib.parse.quote(target, safe='')}",
                    headers=self.prefixed("/track/login"),
                    follow_redirects=False,
                )
                self.assertEqual(res.status_code, 302)
                self.assertEqual(res.headers["location"], "/track/admin")

    async def test_gated_page_redirect_contains_next_target(self):
        self._gate_patch = patch.object(config, "access_gate", "whitelist")
        self._gate_patch.start()
        try:
            res = await self.client.get(
                "/track/chat-intelligence",
                headers=self.prefixed("/track/chat-intelligence"),
                follow_redirects=False,
            )
        finally:
            self._gate_patch.stop()
        self.assertEqual(res.status_code, 302)
        location = res.headers["location"]
        self.assertTrue(location.startswith("/track/login?"), location)
        self.assertIn("next=%2Fchat-intelligence", location)

    async def test_redirects_are_prefixed(self):
        res = await self.client.get("/track/admin", headers=self.prefixed("/track/admin"), follow_redirects=False)
        self.assertEqual(res.status_code, 302)
        location = res.headers["location"]
        self.assertTrue(location.startswith("/track/login"), location)
        self.assertIn("next=%2Fadmin", location)

    async def test_untrusted_prefix_is_ignored(self):
        res = await self.client.get("/", headers={"X-Forwarded-Prefix": "/evil"})
        self.assertEqual(res.status_code, 200)
        self.assertIn('<base href="/"', res.text)
        self.assertNotIn('<base href="/evil/"', res.text)

    async def test_retired_miniapp_paths_404_under_prefix(self):
        # Entfernte Mini-App-/Telegram-Login-Pfade liefern 404 – auch unter
        # einem URL-Prefix und unabhängig von einer Session.
        for path in (
            "/track/miniapp",
            "/track/webapp",
            "/track/app",
            "/track/api/miniapp/auth/status",
            "/track/api/miniapp/data",
            "/track/api/auth/telegram/poll",
            "/track/api/auth/telegram/verify",
        ):
            with self.subTest(path=path):
                res = await self.client.get(path, headers=self.prefixed(path), follow_redirects=False)
                self.assertEqual(res.status_code, 404)
                self.assertNotIn("location", {k.lower() for k in res.headers})


if __name__ == "__main__":
    unittest.main()
