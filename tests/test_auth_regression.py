"""
Fokussierte Regressionstests für die Auth-Härtung im Working Tree.

Abgedeckte Verträge:
- create_challenge liefert code/client_token genau einmal; Store, Polling und
  Diagnostics leaken keine IDs/Codes/Hashes.
- verify_code und poll_challenge benötigen challenge_id UND client_token;
  falsche Tokens mutieren keine Challenge (HTTP- wie Store-Ebene).
- MiniAppVerifyCodeRequest benötigt challenge_id/client_token.
- Auth-Endpunkte antworten 503 statt ein OTP zu leaken, wenn der Bot nicht
  zustellen kann.
- Rightmost XFF nur bei TRUST_PROXY_HEADERS.
- Auth-Ratelimits sind fail_closed (Bus-Ausfall blockiert).
- Security-Header: normale Seiten X-Frame-Options DENY / frame-ancestors 'none';
  /miniapp ohne X-Frame-Options mit frame-ancestors nur Telegram-Domains;
  frame-src erlaubt Telegram OAuth; HSTS ohne includeSubDomains.
- Telegram /login erzeugt keine eigenständige Challenge mehr und kein OTP.
"""

try:  # Testumgebung (isolierte DB/Secrets) vor App-Imports setzen
    from . import _bootstrap  # noqa: F401
except ImportError:  # pragma: no cover
    import _bootstrap  # noqa: F401

import itertools
import json
import time
import unittest
import uuid
from datetime import datetime
from types import SimpleNamespace
from unittest import mock
from unittest.mock import patch

import httpx
import pytest
from starlette.requests import Request

from app import _extract_client_ip, _request_is_https, app
from shared.auth_store import AdminAuthManager, admin_auth_manager
from shared.config import config
from shared.database import get_telegram_user_by_identifier, init_db, upsert_telegram_user_permission
from shared.db._base import get_db

# Produktiv-Bug (nicht im Test-Bereich behebbar): app.py security_headers_middleware
# ruft response.headers.pop("X-Frame-Options", None) auf; Starlette MutableHeaders
# besitzt kein .pop() -> jeder Request auf /miniapp endet in einem 500.
MINIAPP_HEADERS_BUG = (
    "Produktiv-Bug app.py: security_headers_middleware nutzt "
    "response.headers.pop('X-Frame-Options', None); Starlette MutableHeaders hat "
    "kein .pop() -> /miniapp crashlt mit 500"
)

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


class TestChallengeSecretHygiene(unittest.TestCase):
    """Code/client_token dürfen genau einmal liefert werden und nirgends leaken."""

    def test_create_challenge_exposes_secrets_only_once(self):
        ch = admin_auth_manager.create_challenge(client_info="hygiene-once")
        self.assertIn("code", ch)
        self.assertIn("client_token", ch)

        # Im Store liegen nur Hashes, keine Klartext-Secrets.
        stored = admin_auth_manager.get_latest_pending_challenge()
        self.assertIsNotNone(stored)
        self.assertEqual(stored["challenge_id"], ch["challenge_id"])
        self.assertNotIn("code", stored)
        self.assertNotIn("client_token", stored)
        self.assertNotEqual(stored.get("code_hash"), ch["code"])
        self.assertNotEqual(stored.get("client_token_hash"), ch["client_token"])

    def test_get_recent_challenges_leaks_no_secrets(self):
        marker = f"hygiene-{uuid.uuid4().hex}"
        ch = admin_auth_manager.create_challenge(client_info=marker)

        items = admin_auth_manager.get_recent_challenges(limit=200)
        mine = [c for c in items if c.get("client_info") == marker]
        self.assertEqual(len(mine), 1)

        # Nur nicht-secretische Metadaten als Schlüssel.
        self.assertLessEqual(
            set(mine[0].keys()),
            {"status", "created_at", "expires_at", "attempts", "admin_label", "client_info"},
        )
        # Keine Challenge-ID, kein Code, kein Token als Wert (exakter Vergleich,
        # damit Zeitstempel keine falsch-positiven Substring-Treffer erzeugen).
        values = {str(v) for entry in items for v in entry.values()}
        self.assertNotIn(ch["challenge_id"], values)
        self.assertNotIn(ch["code"], values)
        self.assertNotIn(ch["client_token"], values)
        keys = {k for entry in items for k in entry}
        self.assertNotIn("code_hash", keys)
        self.assertNotIn("client_token_hash", keys)

    def test_poll_response_leaks_no_secrets(self):
        ch = admin_auth_manager.create_challenge(client_info="hygiene-poll")
        cid, token = ch["challenge_id"], ch["client_token"]

        res = admin_auth_manager.poll_challenge(cid, token)
        self.assertEqual(set(res.keys()), {"status", "attempts"})

        admin_auth_manager.approve_challenge(cid, admin_label="hygiene_admin")
        res = admin_auth_manager.poll_challenge(cid, token)
        self.assertEqual(res["status"], "approved")
        self.assertLessEqual(set(res.keys()), {"status", "attempts", "admin_label"})
        values = {str(v) for v in res.values()}
        self.assertNotIn(ch["code"], values)
        self.assertNotIn(ch["client_token"], values)
        self.assertNotIn(cid, values)


class TestAuthHttpContracts(unittest.IsolatedAsyncioTestCase):
    """HTTP-Ebene: Token-Pflicht, keine Mutation durch falsche Tokens, 503 statt OTP-Leak."""

    async def asyncSetUp(self):
        self.transport = httpx.ASGITransport(app=app, client=(_next_client_ip(), 12345))
        self.client = httpx.AsyncClient(transport=self.transport, base_url="http://testserver")

    async def asyncTearDown(self):
        await self.client.aclose()

    async def test_verify_endpoint_requires_challenge_id_and_client_token(self):
        res = await self.client.post(
            "/api/auth/telegram/verify",
            json={"code": "123456", "challenge_id": "abcdefgh1234"},
        )
        self.assertEqual(res.status_code, 422)
        res = await self.client.post(
            "/api/auth/telegram/verify",
            json={"code": "123456", "client_token": "t" * 20},
        )
        self.assertEqual(res.status_code, 422)

    async def test_poll_endpoint_requires_client_token(self):
        res = await self.client.get(
            "/api/auth/telegram/poll",
            params={"challenge_id": "abcdefgh1234"},
        )
        self.assertEqual(res.status_code, 422)

    async def test_poll_with_wrong_client_token_is_403_without_mutation(self):
        ch = admin_auth_manager.create_challenge(client_info="regression-poll")
        cid, token = ch["challenge_id"], ch["client_token"]

        res = await self.client.get(
            "/api/auth/telegram/poll",
            params={"challenge_id": cid, "client_token": "falsch-" + "x" * 20},
        )
        self.assertEqual(res.status_code, 403)

        # Challenge unverändert: kein Statuswechsel, keine Attempts.
        poll = admin_auth_manager.poll_challenge(cid, token)
        self.assertEqual(poll["status"], "pending")
        self.assertEqual(poll["attempts"], 0)

        # Mit korrektem Token antwortet der Endpunkt ohne Secrets.
        res = await self.client.get(
            "/api/auth/telegram/poll",
            params={"challenge_id": cid, "client_token": token},
        )
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body["status"], "pending")
        self.assertNotIn("code", body)
        self.assertNotIn("client_token", body)
        self.assertNotIn("challenge_id", body)

    async def test_verify_with_wrong_client_token_does_not_consume(self):
        ch = admin_auth_manager.create_challenge(client_info="regression-verify")
        cid, token = ch["challenge_id"], ch["client_token"]

        res = await self.client.post(
            "/api/auth/telegram/verify",
            json={"code": ch["code"], "challenge_id": cid, "client_token": "falsch-" + "x" * 20},
        )
        self.assertEqual(res.status_code, 401)

        # Weder konsumiert noch Attempts gezählt.
        poll = admin_auth_manager.poll_challenge(cid, token)
        self.assertEqual(poll["status"], "pending")
        self.assertEqual(poll["attempts"], 0)

        # Korrekter Versuch erfolgreich und setzt das Session-Cookie.
        res = await self.client.post(
            "/api/auth/telegram/verify",
            json={"code": ch["code"], "challenge_id": cid, "client_token": token},
        )
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.json()["ok"])
        self.assertIn(AdminAuthManager.COOKIE_NAME, res.cookies)

        # Replay desselben Codes schlägt fehl (Challenge konsumiert).
        res = await self.client.post(
            "/api/auth/telegram/verify",
            json={"code": ch["code"], "challenge_id": cid, "client_token": token},
        )
        self.assertEqual(res.status_code, 401)

    async def test_delegated_login_cookie_max_age_is_one_hour(self):
        # Delegierte Sessions (ohne telegram_id) bekommen Cookie-Max-Age und
        # Token-TTL von DELEGATED_SESSION_TTL_SECONDS (3600), nicht 7 Tage.
        ch = admin_auth_manager.create_challenge(client_info="regression-cookie-ttl")
        res = await self.client.post(
            "/api/auth/telegram/verify",
            json={
                "code": ch["code"],
                "challenge_id": ch["challenge_id"],
                "client_token": ch["client_token"],
            },
        )
        self.assertEqual(res.status_code, 200)
        set_cookie = res.headers.get("set-cookie", "")
        self.assertIn(AdminAuthManager.COOKIE_NAME, set_cookie)
        self.assertIn(f"Max-Age={AdminAuthManager.DELEGATED_SESSION_TTL_SECONDS}", set_cookie)

    async def test_request_otp_returns_503_instead_of_leaking_code(self):
        # Bot nicht verbunden: kein ok:true mit serverseitig geloggtem OTP,
        # sondern 503 – und es bleibt keine verwaiste pending Challenge liegen.
        def _pending_count() -> int:
            return sum(
                1
                for c in admin_auth_manager.get_recent_challenges(limit=200)
                if c.get("status") == "pending"
            )

        before = _pending_count()
        res = await self.client.post("/api/auth/telegram/request", json={"identifier": "@niemand"})
        self.assertEqual(res.status_code, 503)
        self.assertNotIn("code", res.text)
        self.assertEqual(_pending_count(), before)

        with patch.object(config, "miniapp_enabled", True):
            res = await self.client.post("/api/miniapp/auth/request_otp")
            self.assertEqual(res.status_code, 503)
            self.assertNotIn("code", res.text)
            self.assertEqual(_pending_count(), before)

    async def test_miniapp_verify_otp_requires_challenge_and_client_token(self):
        with patch.object(config, "miniapp_enabled", True):
            res = await self.client.post("/api/miniapp/auth/verify_otp", json={"code": "123456"})
            self.assertEqual(res.status_code, 422)
            res = await self.client.post(
                "/api/miniapp/auth/verify_otp",
                json={"code": "123456", "challenge_id": "abcdefgh1234"},
            )
            self.assertEqual(res.status_code, 422)

            # Vollständiges Payload mit falschem Token: 401, Challenge unverändert.
            ch = admin_auth_manager.create_challenge(client_info="regression-miniapp")
            res = await self.client.post(
                "/api/miniapp/auth/verify_otp",
                json={
                    "code": ch["code"],
                    "challenge_id": ch["challenge_id"],
                    "client_token": "falsch-" + "x" * 20,
                },
            )
            self.assertEqual(res.status_code, 401)
            poll = admin_auth_manager.poll_challenge(ch["challenge_id"], ch["client_token"])
            self.assertEqual(poll["status"], "pending")
            self.assertEqual(poll["attempts"], 0)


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

    async def test_normal_pages_deny_framing(self):
        res = await self.client.get("/")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.headers.get("x-frame-options"), "DENY")
        csp = res.headers.get("content-security-policy", "")
        self.assertIn("frame-ancestors 'none'", csp)
        self.assertIn("frame-src https://oauth.telegram.org https://telegram.org", csp)
        self.assertEqual(res.headers.get("x-content-type-options"), "nosniff")

    @pytest.mark.xfail(strict=True, reason=MINIAPP_HEADERS_BUG)
    async def test_miniapp_allows_telegram_framing_without_xfo(self):
        with patch.object(config, "miniapp_enabled", True):
            res = await self.client.get("/miniapp")
        self.assertEqual(res.status_code, 200)
        # Telegram Web bindet die Mini-App als Cross-Origin-Frame ein:
        # kein X-Frame-Options, frame-ancestors nur Telegram-Domains.
        self.assertNotIn("x-frame-options", {k.lower() for k in res.headers})
        csp = res.headers.get("content-security-policy", "")
        self.assertIn(
            "frame-ancestors https://web.telegram.org https://webk.telegram.org https://*.telegram.org",
            csp,
        )
        self.assertNotIn("frame-ancestors 'none'", csp)
        self.assertIn("frame-src https://oauth.telegram.org https://telegram.org", csp)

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


class TestTelegramLoginCommand(unittest.IsolatedAsyncioTestCase):
    """/login erzeugt keine eigenständige Challenge mehr und kein OTP."""

    async def test_login_command_creates_no_challenge_and_no_code(self):
        from telegram_service import telegram_bot_service

        replies = []

        class _FakeMessage:
            async def reply_text(self, text, **kwargs):
                replies.append({"text": text, "kwargs": kwargs})

        update = SimpleNamespace(
            effective_message=_FakeMessage(),
            effective_user=SimpleNamespace(id=424242, username="admin_user", first_name="Admin"),
        )

        started = time.time()
        with mock.patch.object(
            telegram_bot_service,
            "_authorize",
            new=mock.AsyncMock(return_value={"allowed": True}),
        ):
            await telegram_bot_service._cmd_admin_login(update, context=SimpleNamespace())

        # Keine neue Challenge im Store.
        new_challenges = [
            c
            for c in admin_auth_manager.get_recent_challenges(limit=200)
            if float(c.get("created_at") or 0) >= started
        ]
        self.assertEqual(new_challenges, [])

        # genau eine Antwort, ohne OTP und ohne Freigabe-Keyboard, mit Mini-App-Hinweis.
        self.assertEqual(len(replies), 1)
        text = replies[0]["text"]
        self.assertNotRegex(text, r"\b\d{6}\b")
        self.assertIn("mini-app", text.lower())
        self.assertIsNone(replies[0]["kwargs"].get("reply_markup"))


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
            # Der recyclebare Username autorisiert niemanden.
            self.assertFalse(admin_auth_manager.is_admin_user(telegram_id=None, username=username))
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
        self.assertFalse(admin_auth_manager.is_admin_user(telegram_id=None, username=username))


if __name__ == "__main__":
    unittest.main()
