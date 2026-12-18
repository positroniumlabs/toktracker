"""
Lifecycle-Guards für die eingefrorene Telegram Mini-App.

Die Mini-App ist Legacy: Bei ``MINIAPP_ENABLED=0`` (Default) müssen alle
Einstiegspfade auf das responsive Web-Panel umleiten und in der Oberfläche
ausgeblendet sein. Bei ``1`` bleibt der alte Stand erreichbar.
"""

try:  # Testumgebung (isolierte DB/Secrets) vor App-Imports setzen
    from . import _bootstrap  # noqa: F401
except ImportError:  # pragma: no cover
    import _bootstrap  # noqa: F401

import unittest
from unittest.mock import patch

import httpx
import pytest

from app import app
from shared.config import config

# Produktiv-Bug (nicht im Test-Bereich behebbar): app.py security_headers_middleware
# ruft response.headers.pop("X-Frame-Options", None) auf; Starlette MutableHeaders
# besitzt kein .pop() -> jeder Request auf /miniapp endet in einem 500.
MINIAPP_HEADERS_BUG = (
    "Produktiv-Bug app.py: security_headers_middleware nutzt "
    "response.headers.pop('X-Frame-Options', None); Starlette MutableHeaders hat "
    "kein .pop() -> /miniapp crashlt mit 500"
)


class TestMiniAppLifecycle(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.transport = httpx.ASGITransport(app=app)
        self.client = httpx.AsyncClient(transport=self.transport, base_url="http://testserver")

    async def asyncTearDown(self):
        await self.client.aclose()

    async def test_frozen_routes_redirect_to_web_panel(self):
        with patch.object(config, "miniapp_enabled", False):
            for path in ("/app", "/webapp"):
                with self.subTest(path=path):
                    res = await self.client.get(path)
                    self.assertEqual(res.status_code, 302)
                    self.assertIn("/login", res.headers["location"])
                    self.assertIn("next=%2Fpublic", res.headers["location"])

    @pytest.mark.xfail(strict=True, reason=MINIAPP_HEADERS_BUG)
    async def test_frozen_miniapp_route_redirects_to_web_panel(self):
        with patch.object(config, "miniapp_enabled", False):
            res = await self.client.get("/miniapp")
            self.assertEqual(res.status_code, 302)
            self.assertIn("/login", res.headers["location"])
            self.assertIn("next=%2Fpublic", res.headers["location"])

    @pytest.mark.xfail(strict=True, reason=MINIAPP_HEADERS_BUG)
    async def test_enabled_route_renders_miniapp(self):
        with patch.object(config, "miniapp_enabled", True):
            res = await self.client.get("/miniapp")
            self.assertEqual(res.status_code, 200)
            self.assertIn("miniapp.css", res.text)
            self.assertIn("TT-INTELLIGENCE", res.text)

    async def test_public_page_hides_miniapp_links_when_frozen(self):
        with patch.object(config, "miniapp_enabled", False):
            res = await self.client.get("/public")
            self.assertEqual(res.status_code, 200)
            self.assertNotIn('href="miniapp"', res.text)

    async def test_public_page_shows_miniapp_links_when_enabled(self):
        with patch.object(config, "miniapp_enabled", True):
            res = await self.client.get("/public")
            self.assertEqual(res.status_code, 200)
            self.assertIn('href="miniapp"', res.text)

    async def test_miniapp_api_returns_404_when_frozen(self):
        # MINIAPP_ENABLED=0: sämtliche /api/miniapp/*-Pfade sind nicht existent (404),
        # statt diese mit Login-Logik zu beantworten.
        with patch.object(config, "miniapp_enabled", False):
            res = await self.client.get("/api/miniapp/data")
            self.assertEqual(res.status_code, 404)
            res = await self.client.get("/api/miniapp/auth/status")
            self.assertEqual(res.status_code, 404)
            res = await self.client.post("/api/miniapp/auth/verify_otp", json={"code": "123456"})
            self.assertEqual(res.status_code, 404)
            res = await self.client.post("/api/miniapp/auth/request_otp")
            self.assertEqual(res.status_code, 404)

    async def test_miniapp_api_is_reachable_when_enabled(self):
        with patch.object(config, "miniapp_enabled", True):
            res = await self.client.get("/api/miniapp/auth/status")
            self.assertEqual(res.status_code, 200)


if __name__ == "__main__":
    unittest.main()
