"""
Fokussierte Regressionstests für die Auth-Härtung im Working Tree.

Abgedeckte Verträge (nach Entfernung der Telegram-Web-Logins und der Mini-App):
- Alle entfernten Mini-App- und Telegram-Login-Routen (`/miniapp`, `/webapp`,
  `/app`, `/api/miniapp/*`, `/api/auth/telegram/*`) antworten mit 404 – nicht
  mit Redirect oder OAuth-/OTP-Logik, auch nicht bei aktiver Zugriffssperre.
- Der lokale Passwort-Login inklusive deprecated ENV-Fallback funktioniert
  weiter; delegierte Sessions behalten Cookie-Max-Age und Token-TTL von
  DELEGATED_SESSION_TTL_SECONDS (3600).
- Session-Erstellung und -Verifikation (Signatur, Epoch) funktionieren weiter.
- Rightmost XFF nur bei TRUST_PROXY_HEADERS.
- Auth-Ratelimits sind fail_closed (Bus-Ausfall blockiert).
- Security-Header: alle Seiten (auch 404-Antworten entfernter Pfade) mit
  X-Frame-Options DENY / frame-ancestors 'none' / frame-src 'none'; keine
  Telegram-Quellen mehr in der CSP; HSTS ohne includeSubDomains.
- init_db() deaktiviert Username-only-Legacy-Zeilen weiterhin fail-closed.
"""

try:  # Testumgebung (isolierte DB/Secrets) vor App-Imports setzen
    from . import _bootstrap  # noqa: F401
except ImportError:  # pragma: no cover
    import _bootstrap  # noqa: F401

import itertools
import unittest
import uuid
from datetime import datetime
from unittest import mock
from unittest.mock import patch

import httpx
from starlette.requests import Request

from app import _extract_client_ip, _request_is_https, app
from shared.auth_store import AdminAuthManager, admin_auth_manager
from shared.config import config
from shared.database import get_telegram_user_by_identifier, init_db, upsert_telegram_user_permission
from shared.db._base import get_db

_IP_COUNTER = itertools.count(1)


def _next_client_ip() -> str:
    """Eindeutige Test-IP pro Test (TEST-NET-3, für Dokumentation reserviert)."""
    return f"203.0.113.{next(_IP_COUNTER) % 250 + 1}"


def _make_request(
    headers: dict,
    client: tuple = ("10.9.9.9", 1234),
    scheme: str = "http",
) -> Request:
    raw_headers = [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in headers.items()]
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "scheme": scheme,
        "path": "/",
        "raw_path": b"/",
        "query_string": b"",
        "headers": raw_headers,
        "client": client,
        "server": ("testserver", 80),
    }
    return Request(scope)


RETIRED_PAGE_PATHS = ("/miniapp", "/webapp", "/app")
RETIRED_API_PATHS = (
    "/api/miniapp/data",
    "/api/miniapp/battles/1",
    "/api/miniapp/auth",
    "/api/miniapp/auth/status",
    "/api/miniapp/radar",
    "/api/miniapp/auth/request_otp",
    "/api/miniapp/auth/verify_otp",
    "/api/miniapp/auth/logout",
    "/api/miniapp/analytics",
    "/api/auth/telegram/request",
    "/api/auth/telegram/poll",
    "/api/auth/telegram/verify",
    "/api/auth/telegram/widget",
    "/api/auth/telegram/widget-callback",
)


class TestRetiredRoutesReturn404(unittest.IsolatedAsyncioTestCase):
    """Alle entfernten Mini-App-/Telegram-Login-Routen antworten mit 404.

    Weder Redirect auf /login noch 401 der Zugriffssperre – auch nicht bei
    aktivem ACCESS_GATE=whitelist oder mit gültiger Session.
    """

    async def asyncSetUp(self):
        self.transport = httpx.ASGITransport(app=app, client=(_next_client_ip(), 12345))
        self.client = httpx.AsyncClient(transport=self.transport, base_url="http://testserver")

    async def asyncTearDown(self):
        await self.client.aclose()

    async def _assert_404_without_redirect(self, path: str) -> None:
        for method in ("GET", "POST"):
            with self.subTest(path=path, method=method):
                res = await self.client.request(method, path, follow_redirects=False)
                self.assertEqual(res.status_code, 404, f"{method} {path} -> {res.status_code}")
                self.assertNotIn("location", {k.lower() for k in res.headers})

    async def test_retired_page_paths_return_404(self):
        for path in RETIRED_PAGE_PATHS:
            await self._assert_404_without_redirect(path)

    async def test_retired_api_paths_return_404(self):
        for path in RETIRED_API_PATHS:
            await self._assert_404_without_redirect(path)

    async def test_retired_paths_return_404_even_when_access_gate_is_active(self):
        with patch.object(config, "access_gate", "whitelist"):
            for path in RETIRED_PAGE_PATHS + RETIRED_API_PATHS:
                await self._assert_404_without_redirect(path)

    async def test_retired_paths_return_404_with_valid_session(self):
        token = admin_auth_manager.create_session_token(admin_label="retired-test")
        self.client.cookies.set(AdminAuthManager.COOKIE_NAME, token)
        for path in RETIRED_PAGE_PATHS + RETIRED_API_PATHS:
            await self._assert_404_without_redirect(path)

    def test_no_retired_routes_are_registered(self):
        registered = {getattr(route, "path", None) for route in app.routes}
        for path in RETIRED_PAGE_PATHS:
            self.assertNotIn(path, registered)
        for path in registered:
            if not path:
                continue
            self.assertFalse(path.startswith("/api/miniapp"), path)
            self.assertFalse(path.startswith("/api/auth/telegram"), path)

    def test_local_auth_routes_remain_registered(self):
        registered = {getattr(route, "path", None) for route in app.routes}
        for path in ("/login", "/logout", "/api/auth/password", "/api/auth/me", "/api/auth/logout"):
            self.assertIn(path, registered)


class TestLocalPasswordLoginRegression(unittest.IsolatedAsyncioTestCase):
    """Lokaler Passwort-Login und Session-Verifikation funktionieren weiter."""

    async def asyncSetUp(self):
        self.transport = httpx.ASGITransport(app=app, client=(_next_client_ip(), 12345))
        self.client = httpx.AsyncClient(transport=self.transport, base_url="http://testserver")

    async def asyncTearDown(self):
        await self.client.aclose()

    async def test_env_fallback_login_sets_delegated_cookie_with_one_hour_max_age(self):
        # Delegierte Sessions (ENV-Fallback ohne Benutzername) bekommen
        # Cookie-Max-Age und Token-TTL von DELEGATED_SESSION_TTL_SECONDS (3600).
        with patch.object(config, "admin_password", "legacy-password-123"):
            res = await self.client.post(
                "/api/auth/password",
                json={"password": "legacy-password-123"},
            )
        self.assertEqual(res.status_code, 200, res.text)
        body = res.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["auth_provider"], "delegated")
        set_cookie = res.headers.get("set-cookie", "")
        self.assertIn(AdminAuthManager.COOKIE_NAME, set_cookie)
        self.assertIn(f"Max-Age={AdminAuthManager.DELEGATED_SESSION_TTL_SECONDS}", set_cookie)

        token = res.cookies[AdminAuthManager.COOKIE_NAME]
        payload = admin_auth_manager.verify_session_token(token)
        self.assertIsNotNone(payload)
        self.assertEqual(
            payload["exp"] - payload["iat"],
            AdminAuthManager.DELEGATED_SESSION_TTL_SECONDS,
        )

    async def test_env_fallback_rejects_wrong_password(self):
        with patch.object(config, "admin_password", "legacy-password-123"):
            res = await self.client.post(
                "/api/auth/password",
                json={"password": "falsch"},
            )
        self.assertEqual(res.status_code, 401)
        self.assertNotIn(AdminAuthManager.COOKIE_NAME, res.cookies)

    def test_session_token_roundtrip_and_tamper_proof(self):
        token = admin_auth_manager.create_session_token(admin_label="regression")
        payload = admin_auth_manager.verify_session_token(token)
        self.assertIsNotNone(payload)
        self.assertEqual(payload["sub"], "regression")

        body, sig = token.rsplit(".", 1)
        flipped = ("1" if sig[0] == "0" else "0") + sig[1:]
        self.assertIsNone(admin_auth_manager.verify_session_token(f"{body}.{flipped}"))
        self.assertIsNone(admin_auth_manager.verify_session_token("invalid_token_12345"))
        self.assertIsNone(admin_auth_manager.verify_session_token(""))


class TestProxyHeaderHandling(unittest.TestCase):
    """Rightmost XFF nur bei TRUST_PROXY_HEADERS; Spoofing der Kette bringt nichts."""

    def test_rightmost_xff_is_used_when_trusted(self):
        req = _make_request({"X-Forwarded-For": "203.0.113.10, 198.51.100.20, 192.0.2.30"})
        with patch.object(config, "trust_proxy_headers", True):
            self.assertEqual(_extract_client_ip(req), "192.0.2.30")

    def test_xff_spoofing_attempt_uses_rightmost_entry(self):
        # Der Client fälscht die Kette; der Proxy hängt die echte IP rechts an.
        req = _make_request({"X-Forwarded-For": "6.6.6.6, 192.0.2.99"})
        with patch.object(config, "trust_proxy_headers", True):
            self.assertEqual(_extract_client_ip(req), "192.0.2.99")

    def test_xff_ignored_when_untrusted(self):
        req = _make_request({"X-Forwarded-For": "203.0.113.10"})
        with patch.object(config, "trust_proxy_headers", False):
            self.assertEqual(_extract_client_ip(req), "10.9.9.9")

    def test_x_real_ip_only_when_trusted(self):
        req = _make_request({"X-Real-IP": "192.0.2.55"})
        with patch.object(config, "trust_proxy_headers", True):
            self.assertEqual(_extract_client_ip(req), "192.0.2.55")
        with patch.object(config, "trust_proxy_headers", False):
            self.assertEqual(_extract_client_ip(req), "10.9.9.9")

    def test_forwarded_proto_rightmost_and_gated_by_trust(self):
        req = _make_request({"X-Forwarded-Proto": "http, https"})
        with patch.object(config, "trust_proxy_headers", True):
            self.assertTrue(_request_is_https(req))
        with patch.object(config, "trust_proxy_headers", False):
            self.assertFalse(_request_is_https(req))

        req2 = _make_request({"X-Forwarded-Proto": "https, http"})
        with patch.object(config, "trust_proxy_headers", True):
            self.assertFalse(_request_is_https(req2))

        # Direkte HTTPS-Verbindung gilt auch ohne Proxy-Vertrauen.
        req3 = _make_request({}, scheme="https")
        with patch.object(config, "trust_proxy_headers", False):
            self.assertTrue(_request_is_https(req3))


class TestAuthRateLimitFailClosed(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.transport = httpx.ASGITransport(app=app, client=(_next_client_ip(), 12345))
        self.client = httpx.AsyncClient(transport=self.transport, base_url="http://testserver")

    async def asyncTearDown(self):
        await self.client.aclose()

    async def test_password_endpoint_fails_closed_when_bus_is_down(self):
        # Bus-Ausfall darf den Brute-Force-Schutz nicht aushebeln: 429 statt Durchlassen.
        with mock.patch("shared.ratelimit.get_bus", side_effect=RuntimeError("bus down")):
            res = await self.client.post("/api/auth/password", json={"password": "irrelevant"})
        self.assertEqual(res.status_code, 429)
        self.assertIn("retry-after", {k.lower() for k in res.headers})


class TestSecurityHeaders(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.transport = httpx.ASGITransport(app=app, client=(_next_client_ip(), 12345))
        self.client = httpx.AsyncClient(transport=self.transport, base_url="http://testserver")

    async def asyncTearDown(self):
        await self.client.aclose()

    async def test_normal_pages_deny_framing_without_telegram_sources(self):
        res = await self.client.get("/")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.headers.get("x-frame-options"), "DENY")
        csp = res.headers.get("content-security-policy", "")
        self.assertIn("frame-ancestors 'none'", csp)
        self.assertIn("frame-src 'none'", csp)
        # Keine Telegram-Quellen mehr (OAuth-Widget/Mini-App sind entfernt).
        self.assertNotIn("telegram.org", csp)
        self.assertNotIn("oauth.telegram.org", csp)
        self.assertEqual(res.headers.get("x-content-type-options"), "nosniff")

    async def test_retired_miniapp_path_returns_404_with_deny_framing(self):
        # Auch die 404-Antwort entfernter Pfade trägt die harten Security-Header.
        res = await self.client.get("/miniapp")
        self.assertEqual(res.status_code, 404)
        self.assertEqual(res.headers.get("x-frame-options"), "DENY")
        csp = res.headers.get("content-security-policy", "")
        self.assertIn("frame-ancestors 'none'", csp)
        self.assertNotIn("telegram.org", csp)

    async def test_hsts_without_include_subdomains(self):
        with patch.object(config, "trust_proxy_headers", True):
            res = await self.client.get("/", headers={"X-Forwarded-Proto": "https"})
        self.assertEqual(res.status_code, 200)
        hsts = res.headers.get("strict-transport-security", "")
        self.assertEqual(hsts, "max-age=31536000")
        self.assertNotIn("includeSubDomains", hsts)

        # Ohne HTTPS kein HSTS.
        res = await self.client.get("/")
        self.assertNotIn("strict-transport-security", {k.lower() for k in res.headers})

    async def test_auth_responses_are_not_cached(self):
        res = await self.client.get("/api/auth/me")
        self.assertEqual(res.status_code, 200)
        self.assertIn("no-store", res.headers.get("cache-control", ""))


class TestLegacyUsernameMigration(unittest.TestCase):
    """init_db() deaktiviert Username-only-Legacy-Zeilen fail-closed.

    Usernamen sind bei Telegram recyclebar und dürfen niemanden autorisieren:
    Legacy-Zeilen ohne numerische telegram_id werden auf is_allowed=0/viewer
    gesetzt; Env-Usernamen werden nur noch mit Warning ignoriert.
    """

    def _insert_legacy_row(self, username: str) -> None:
        now = datetime.now().isoformat(timespec="seconds")
        with get_db() as conn:
            conn.execute(
                "INSERT INTO telegram_users "
                "(telegram_id, username, first_name, role, is_allowed, note, created_at, last_seen_at) "
                "VALUES (NULL, ?, '', 'admin', 1, 'legacy migration test', ?, ?)",
                (username, now, now),
            )

    def _delete_where(self, column: str, value) -> None:
        with get_db() as conn:
            conn.execute(f"DELETE FROM telegram_users WHERE {column} = ?", (value,))

    def _get_by_username(self, username: str):
        with get_db() as conn:
            return conn.execute(
                "SELECT telegram_id, role, is_allowed FROM telegram_users WHERE username = ?",
                (username,),
            ).fetchone()

    def test_init_db_deactivates_username_only_rows_fail_closed(self):
        username = f"legacy_{uuid.uuid4().hex[:12]}"
        self._insert_legacy_row(username)
        try:
            row = self._get_by_username(username)
            self.assertEqual(int(row["is_allowed"]), 1)
            self.assertEqual(row["role"], "admin")

            init_db(force=True)

            row = self._get_by_username(username)
            self.assertIsNone(row["telegram_id"])
            self.assertEqual(int(row["is_allowed"]), 0)
            self.assertEqual(row["role"], "viewer")
        finally:
            self._delete_where("username", username)

    def test_init_db_keeps_numeric_id_users_untouched(self):
        tg_id = int(uuid.uuid4().int % 9_000_000_000 + 1_000_000_000)
        upsert_telegram_user_permission(
            identifier=str(tg_id), is_allowed=1, role="admin", note="migration test"
        )
        try:
            init_db(force=True)
            row = get_telegram_user_by_identifier(str(tg_id))
            self.assertIsNotNone(row)
            self.assertEqual(int(row["is_allowed"]), 1)
            self.assertEqual(row["role"], "admin")
        finally:
            self._delete_where("telegram_id", tg_id)

    def test_env_usernames_are_ignored_with_warning(self):
        username = f"ghost_{uuid.uuid4().hex[:12]}"
        with patch.object(config, "telegram_allowed_users_raw", f"@{username}"):
            self.assertIn(username, config.env_allowed_telegram_usernames)
            with self.assertLogs("toktracker.schema", level="WARNING") as logs:
                init_db(force=True)

        self.assertTrue(any("Usernamen" in line for line in logs.output), logs.output)
        # Keine Provisionierung über den Env-Usernamen.
        self.assertIsNone(self._get_by_username(username))


if __name__ == "__main__":
    unittest.main()
